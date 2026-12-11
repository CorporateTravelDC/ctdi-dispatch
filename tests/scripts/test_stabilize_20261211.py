"""2026-12-11 stabilize batch: the status snapshot counts real errors only, the relay gate stops waiting for heavy
jobs that are only waiting on the model, a public-mirror refusal no longer fails a land, and the NOTAM alias delete
gets a partial index. Synthetic units and messages only."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _load(rel, name):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


def test_container_info_on_stderr_is_not_an_error(monkeypatch):
    snap = _load("scripts/agent-status-snapshot.py", "agent_status_snapshot_20261211")
    rows = [
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-ingest-demo.service", "CONTAINER_NAME": "c1",
         "MESSAGE": "2026-12-11 20:52:09,882 ingest.swim_client INFO tbfm: wrote 1 sequence(s)"},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-ingest-demo.service", "CONTAINER_NAME": "c1",
         "MESSAGE": "2026-12-11 20:52:10,001 ingest.swim_client ERROR tbfm: write failed"},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-pg-demo.service", "CONTAINER_NAME": "c2",
         "MESSAGE": "LOG:  duration: 775.8 ms  execute _pg3_1: DELETE FROM demo"},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-pg-demo.service", "CONTAINER_NAME": "c2",
         "MESSAGE": "ERROR:  canceling statement due to statement timeout"},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-host-demo.service", "MESSAGE": "anything at priority 3"},
        {"_SYSTEMD_USER_UNIT": "corporatetraveldc-ingest-demo.service", "CONTAINER_NAME": "c1",
         "MESSAGE": "Traceback (most recent call last):"},
    ]
    monkeypatch.setattr(snap, "_run", lambda *a, **k: "\n".join(json.dumps(r) for r in rows))
    assert snap.journal_error_counts() == {"corporatetraveldc-ingest-demo.service": 2,
                                           "corporatetraveldc-pg-demo.service": 1,
                                           "corporatetraveldc-host-demo.service": 1}


GATE_HARNESS = r'''
set -u
source "$REPO/scripts/lib/relay-gate.sh"
sleep() { :; }
export RELAY_GATE_GUARD_STATE=/nonexistent RELAY_GATE_SAMPLE_S=0
python3() { if [[ "$*" == *relay-hold* ]]; then printf '%s\n' $HELD; else command python3 "$@"; fi; }
systemctl() {
  case "$*" in
    *is-active*corporatetraveldc-queued.service*) echo inactive ;;
    *is-active*) echo active ;;
    *CPUUsageNSec*corporatetraveldc-idle.service*) echo 1000000000 ;;
    *CPUUsageNSec*corporatetraveldc-busy.service*)
      c=$(( $(cat "$CTR" 2>/dev/null || echo 0) + 1 )); echo $c > "$CTR"; echo $(( c * 30000000000 )) ;;
  esac
}
relay_gate t &
pid=$!; ( command sleep 3; kill $pid 2>/dev/null ) & wait $pid; echo "rc=$?"
'''


def _gate(tmp_path, held):
    r = subprocess.run(["bash", "-c", GATE_HARNESS], capture_output=True, text=True, timeout=30,
                       env={"REPO": str(REPO), "HELD": held, "CTR": str(tmp_path / "ctr"), "PATH": "/usr/bin:/bin"})
    return r.stdout


def test_gate_releases_when_the_only_running_job_waits_on_the_model(tmp_path):
    out = _gate(tmp_path, "corporatetraveldc-idle.service")
    assert "rc=0" in out and "not holding for" in out and "idle" in out


def test_gate_still_holds_for_a_busy_job(tmp_path):
    out = _gate(tmp_path, "corporatetraveldc-busy.service corporatetraveldc-idle.service")
    assert "rc=0" not in out and "busy running or due" in out


def test_gate_still_holds_for_a_due_job_that_has_not_started(tmp_path):
    out = _gate(tmp_path, "corporatetraveldc-queued.service")
    assert "rc=0" not in out and "queued running or due" in out


def test_a_public_refusal_after_the_private_push_does_not_fail_the_land():
    text = (REPO / "scripts/lib/guarded-land.sh").read_text()
    assert '_public_push "$name"' in text and "PUBLIC_PENDING" in text
    assert "public.sh || return 1" not in text                # the old fatal line is gone
    assert "install-root-copies.sh --check" in text           # root copies are checked after the fast-forward


def test_notams_event_alias_index_matches_the_delete():
    sql = (REPO / "src/common/pg_schema/0100_notams_event_alias_index.sql").read_text()
    db = (REPO / "src/common/db.py").read_text()
    assert "ON notams (facility) WHERE notam_id LIKE 'Event%'" in sql
    assert "DELETE FROM notams WHERE notam_id LIKE 'Event%' AND facility = ?" in db   # the predicate the index serves
