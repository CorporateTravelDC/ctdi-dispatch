"""2026-12-23 (operator): the stamped box timer registry with its hold guard (scripts/box-timer-registry.py), the
end-of-run reconcile for every scheduled task (scripts/run-reconcile.py + the service.d drop-in) and their shared
alerting (common.reconcile_alert: one per mismatch per day, a resolved notice, push and email, held through the
21:00-22:00 and 05:00-06:00 America/New_York quiet windows). Synthetic units and paths only; no systemd, no network."""
from __future__ import annotations

import importlib.util
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


btr = _load("btr", "scripts/box-timer-registry.py")
rr = _load("rr", "scripts/run-reconcile.py")
ET = ZoneInfo("America/New_York")


def et(y, mo, d, h, mi=0):
    return datetime(y, mo, d, h, mi, tzinfo=ET).timestamp()


def row(unit, act=None, cal="*-*-* 03:00:00", desc="Example job", scope="user"):
    return {"scope": scope, "unit": unit, "activates": act or unit.replace(".timer", ".service"), "calendar": cal,
            "description": desc, "heavy": "", "model": ""}


BASE = [row(f"example-job-{i:02d}.timer") for i in range(20)]


# ── registry ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_registry_sha_is_order_free_and_tracks_content():
    assert btr.sha(BASE) == btr.sha(list(reversed(BASE)))
    moved = [dict(BASE[0], calendar="*-*-* 04:00:00")] + BASE[1:]
    assert btr.sha(moved) != btr.sha(BASE)


def test_registry_diff_counts_added_removed_changed():
    new = BASE[1:] + [row("example-new.timer")]
    new[0] = dict(new[0], description="changed text")
    d = btr.diff(BASE, new)
    assert d == {"added": ["example-new.timer"], "removed": ["example-job-00.timer"], "changed": ["example-job-01.timer"]}


def test_guard_files_a_normal_change_and_holds_implausible_ones():
    assert btr.guard([], BASE, set()) == []                                  # the first version is never held
    assert btr.guard(BASE, BASE[1:], set()) == []                            # one removal of 20 is normal
    assert btr.guard(BASE, BASE[5:], set())                                  # 5 of 20 removed in one run: held
    changed = [dict(r, calendar="weekly") for r in BASE[:6]] + BASE[6:]
    assert btr.guard(BASE, changed, set())                                   # 6 of 20 changed (> max(5, 25%))
    heavy = BASE + [row("example-heavy.timer", act="example-heavy.service")]
    assert btr.guard(heavy, BASE, {"example-heavy.service"})                 # a heavy-job member's timer vanished
    safety = BASE + [row("example-backup-freshness.timer")]
    assert btr.guard(safety, BASE, set())                                    # a safety unit vanished


def test_ledger_rows_form_a_hash_chain():
    d = btr.diff([], BASE)
    r1 = btr.ledger_row(None, BASE, d, 1767225600.0, True, [])
    r2 = btr.ledger_row(r1, BASE[1:], btr.diff(BASE, BASE[1:]), 1767312000.0, True, [])
    assert (r1["seq"], r2["seq"]) == (1, 2)
    assert r2["prev"] == r1["sha256"]
    forged = dict(r1, sha256="0" * 64)
    assert btr.ledger_row(forged, BASE[1:], {"added": [], "removed": [], "changed": []}, 1767312000.0, True,
                          [])["entry_hash"] != r2["entry_hash"]


@pytest.fixture
def reg_env(tmp_path, monkeypatch):
    monkeypatch.setattr(btr, "STATE", tmp_path / "state")
    monkeypatch.setattr(btr, "DROP", tmp_path / "drop")
    monkeypatch.setattr(btr, "heavy_members", lambda: (set(), {}))
    monkeypatch.setenv("RECONCILE_ALERT_STATE", str(tmp_path / "alerts.json"))
    from common import reconcile_alert as ra
    sent = []
    monkeypatch.setattr(ra, "SENDER", lambda n: sent.append(n) or True, raising=False)
    monkeypatch.setattr(ra, "in_quiet_window", lambda now: False)
    return tmp_path, sent


def test_run_files_then_skips_unchanged_then_holds_and_confirm_files(reg_env, monkeypatch):
    tmp, sent = reg_env
    snap = {"rows": BASE}
    monkeypatch.setattr(btr, "snapshot", lambda: snap["rows"])
    assert btr.cmd_run(now=1767225600.0) == 0
    assert (tmp / "drop" / "CURRENT.md").exists()
    ledger = [json.loads(x) for x in (tmp / "state" / "ledger.jsonl").read_text().splitlines()]
    assert ledger[-1]["filed"] and ledger[-1]["seq"] == 1
    assert btr.cmd_run(now=1767229200.0) == 0                                # unchanged: nothing new
    assert len((tmp / "state" / "ledger.jsonl").read_text().splitlines()) == 1
    snap["rows"] = BASE[10:]                                                 # 10 of 20 vanish: held
    before = (tmp / "drop" / "CURRENT.md").read_text()
    assert btr.cmd_run(now=1767232800.0) == 0
    assert (tmp / "drop" / "CURRENT.md").read_text() == before               # nothing filed by the guard
    pend = list((tmp / "state" / "pending").glob("*.json"))
    assert len(pend) == 1 and sent and sent[-1]["kind"] == "timer_registry_held"
    assert btr.cmd_confirm(pend[0].stem, now=1767236400.0) == 0
    cur = (tmp / "drop" / "CURRENT.md").read_text()
    rows = [ln for ln in cur.splitlines() if ln.startswith("|")]
    assert not any("example-job-00" in ln for ln in rows)                    # gone from the table
    assert "example-job-00" in cur                                           # and named in the change line
    assert sent[-1]["kind"] == "run_reconcile_resolved"


def test_run_refuses_an_empty_snapshot(reg_env, monkeypatch):
    monkeypatch.setattr(btr, "snapshot", lambda: [])
    assert btr.cmd_run(now=1767225600.0) == 1


# ── alerts ────────────────────────────────────────────────────────────────────────────────────────────────────
def test_alert_once_a_day_then_resolved(reg_env):
    _, sent = reg_env
    from common import reconcile_alert as ra
    t = et(2026, 1, 15, 12)
    assert ra.alert("example:k", "T", "m", now=t) == "sent"
    assert ra.alert("example:k", "T", "m", now=t + 3600) == "repeat"
    assert ra.alert("example:k", "T", "m", now=t + 25 * 3600) == "sent"     # a new UTC day
    assert ra.resolve("example:k", now=t + 26 * 3600) == "resolved"
    assert ra.resolve("example:k", now=t + 27 * 3600) == "none"
    assert [n["kind"] for n in sent] == ["run_reconcile_mismatch"] * 2 + ["run_reconcile_resolved"]


@pytest.mark.parametrize("day", [(2026, 7, 15), (2026, 1, 15)])        # an EDT date and an EST date
def test_alert_is_held_in_quiet_windows_and_sent_after(tmp_path, monkeypatch, day):
    monkeypatch.setenv("RECONCILE_ALERT_STATE", str(tmp_path / "alerts.json"))
    from common import reconcile_alert as ra
    sent = []
    monkeypatch.setattr(ra, "SENDER", lambda n: sent.append(n) or True, raising=False)
    monkeypatch.setattr(ra, "_QUIET", None)
    for h in (21, 5):
        assert ra.alert(f"example:{h}", "T", "m", now=et(*day, h, 30)) == "held"
    assert sent == []
    assert ra.flush(et(*day, 22, 5)) == 2 and len(sent) == 2


def test_a_failed_send_is_kept_not_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("RECONCILE_ALERT_STATE", str(tmp_path / "alerts.json"))
    from common import reconcile_alert as ra
    monkeypatch.setattr(ra, "in_quiet_window", lambda now: False)
    monkeypatch.setattr(ra, "SENDER", lambda n: False, raising=False)
    assert ra.alert("example:x", "T", "m", now=et(2026, 1, 15, 12)) == "held"
    monkeypatch.setattr(ra, "SENDER", lambda n: True, raising=False)
    assert ra.flush(et(2026, 1, 15, 13)) == 1


# ── end-of-run reconcile ───────────────────────────────────────────────────────────────────────────────────────
def test_lane_cadence_intervals():
    assert rr.lane_interval_days("daily 02:37 (next day)") == 2
    assert rr.lane_interval_days("Wed 13:00") == 8
    assert rr.lane_interval_days("1st and 15th 12:47") == 17
    assert rr.lane_interval_days("3rd 14:27") == 33


TABLE = """| # | Name | Cadence ET | Cadence UTC | Model | State | Files to |
|---|---|---|---|---|---|---|
| 1 | Example weekly sweep | Wed 08:00 | Wed 13:00 | example-model | enabled | vault example-ledger; board research |
| 2 | Example daily brief | daily 06:13 | daily 11:13 | example-model | enabled | vault contributions/example-daily/ |
| 3 | Example paused lane | daily 06:00 | daily 11:00 | example-model | paused | vault example-paused |
"""


def test_cloud_lanes_late_lane_and_lagging_master():
    lanes = rr.parse_lanes(TABLE)
    assert [ln["tasks"] for ln in lanes] == [["example-ledger"], ["example-daily"]]
    now = datetime(2026, 1, 20, 12, tzinfo=ZoneInfo("UTC")).timestamp()
    files = {"example-ledger": ["20260114T130000Z-batch.md"], "example-daily": ["20260115T111300Z-brief.md"]}
    got = dict(rr.lane_mismatches(lanes, files, {"example-master": 3}, now, {"example-ledger": ["example-master"]}))
    assert "cloud:example-daily" in got                                      # 5 days since a daily lane filed
    assert "cloud:example-ledger" not in got                                 # 6 days is inside a weekly cadence
    assert "cloud:example-ledger:example-master" in got                      # but the master it feeds lags


def test_unit_checks_timer_grace_writes_and_feeds():
    decl = {"timer": "example.timer", "depends_on": ["example-dep.timer"], "writes": ["/example/out"],
            "feeds": ["example-master"]}
    ok = {"timers": {"example.timer": (True, None), "example-dep.timer": (False, 600)}, "result": "success",
          "start": 1000.0, "mtimes": {"/example/out": 1010.0}, "lag": {}}
    assert rr.unit_mismatches("example.service", decl, ok) == []            # a 10 min pause is inside the grace
    bad = dict(ok, timers={"example.timer": (False, 4 * 3600), "example-dep.timer": (True, None)},
               mtimes={"/example/out": 900.0}, lag={"example-master": 2})
    keys = [k for k, _ in rr.unit_mismatches("example.service", decl, bad)]
    assert keys == ["example.service:timer:example.timer", "example.service:writes:/example/out",
                    "example.service:feeds:example-master"]
    failed = dict(bad, result="exit-code", timers=ok["timers"], lag={})
    assert rr.unit_mismatches("example.service", decl, failed) == []        # OnFailure already pages a failed run


def test_hook_never_fails_the_unit(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(rr, "reconcile", boom)
    assert rr.main(["hook", "example.service"]) == 0


def test_drop_in_ignores_the_exit_code_and_runs_niced():
    conf = (ROOT / ".config/systemd/user/service.d/90-run-reconcile.conf").read_text()
    line = next(x for x in conf.splitlines() if x.startswith("ExecStopPost="))
    assert line.startswith("ExecStopPost=-") and "nice -n 19" in line and "run-reconcile.py hook %n" in line


def test_new_kinds_are_registered():
    from common import push_policy_registry as reg
    for k in ("run_reconcile_mismatch", "run_reconcile_resolved", "timer_registry_held"):
        assert reg.resolve("platform_ops", k) is not None


# 2026-12-27: Podman's transient per-container healthcheck timers (synthetic all-"a"/"b" ids; no real container).
HC_A = "libpod-healthcheck-" + "a" * 64 + "-1a2b.timer"
HC_B = "libpod-healthcheck-" + "b" * 64 + "-3c4d.timer"


def test_healthcheck_timers_fold_into_one_counted_row():
    rows = BASE + [row(HC_A, desc=""), row(HC_B, desc=""), row("c" * 64 + ".timer", desc="")]
    folded = btr.fold_transient(rows)
    hc = [r for r in folded if r["unit"] == btr.HC_UNIT]
    assert len(folded) == len(BASE) + 1 and len(hc) == 1
    assert hc[0]["calendar"].startswith("3 transient")


def test_a_container_recreate_is_not_held():
    old = btr.fold_transient(BASE + [row(HC_A, desc="")])
    new = btr.fold_transient(BASE + [row(HC_B, desc="")])
    assert btr.diff(old, new) == {"added": [], "removed": [], "changed": []}
    assert btr.guard(old, new, set()) == []


def test_first_run_after_the_fold_is_not_held_by_old_per_container_rows():
    old = BASE + [row(HC_A, desc=""), row(HC_B, desc="")] + [row("libpod-healthcheck-" + c * 64 + "-0.timer", desc="")
                                                             for c in "cdef"]
    new = btr.fold_transient(BASE + [row(HC_A, desc="")])
    assert btr.guard(old, new, set()) == []


def test_losing_every_healthcheck_timer_still_holds():
    old = btr.fold_transient(BASE + [row(HC_A, desc="")])
    assert any("safety unit" in w for w in btr.guard(old, BASE, set()))
    # a real safety unit removal still holds as before
    assert btr.guard(BASE + [row("example-integrity-sweep.timer")], BASE, set())
