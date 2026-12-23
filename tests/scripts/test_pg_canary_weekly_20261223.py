"""scripts/pg-canary-weekly.sh (operator 2026-12-23): the weekly forced Postgres image update.

The heavy-work turn is taken, the load gate is waited for, the heavy jobs are paused and ALWAYS resumed, and
scripts/build/repin-pg-canary.sh runs with APPLY=1. A dated record holds each instance's result line; a FAIL exits 1,
a deferral exits 75. Every external step is replaced by a stub here, so no podman, systemctl or Postgres is touched.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/pg-canary-weekly.sh"
UNIT = ROOT / ".config/systemd/user/corporatetraveldc-pg-canary-weekly.service"
TIMER = ROOT / ".config/systemd/user/corporatetraveldc-pg-canary-weekly.timer"


def _stub(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)
    return path


def _run(tmp: Path, repin_rc: int = 0, load_rc: int = 0) -> tuple[subprocess.CompletedProcess, Path, Path]:
    events = tmp / "events.txt"
    events.write_text("")
    summary = ("######## Postgres canary summary\n"
               "   office: current (already runs the newest image)\n"
               + ("   dispatch: CANARY FAILED (live untouched; see above)\n" if repin_rc
                  else "   dispatch: canary PASS, applied (live restarted on the new image)\n"))
    repin = _stub(tmp / "repin.sh", f'echo "repin APPLY=$APPLY" >> "{events}"\nprintf %s "{summary}"\nexit {repin_rc}\n')
    load = _stub(tmp / "wait-load.sh", f'echo load >> "{events}"\nexit {load_rc}\n')
    guard = tmp / "guard.sh"
    guard.write_text(f'hj_pause() {{ echo pause >> "{events}"; echo "   heavy jobs paused"; }}\n'
                     f'hj_resume() {{ echo resume >> "{events}"; echo "   heavy jobs resumed"; }}\n')
    logs = tmp / "logs"
    env = dict(os.environ, PG_WEEKLY_REPIN=str(repin), PG_WEEKLY_WAIT_LOAD=str(load), PG_WEEKLY_GUARD_LIB=str(guard),
               PG_WEEKLY_LOG_DIR=str(logs), PG_WEEKLY_TURN_MAX_S="5", HEAVY_LOCK_DIR=str(tmp / "lock"),
               HJ_PAUSE_BASE=str(tmp / "pause"), HOME=str(tmp), CTDC_HEAVY_LOCK_HELD="")
    env.pop("CTDC_HEAVY_LOCK_HELD")
    # a stub uplink check: never metered here
    env["UPLINK_DEFAULT_IFACE"] = "eth-test0"
    env["NET_METERED_IFACES"] = "enu-test9"
    r = subprocess.run(["bash", str(SCRIPT)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    return r, events, logs


def test_order_is_load_pause_repin_resume(tmp_path):
    r, events, _ = _run(tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert events.read_text().split("\n")[:4] == ["load", "pause", "repin APPLY=1", "resume"]


def test_the_canary_runs_with_apply_on(tmp_path):
    _, events, _ = _run(tmp_path)
    assert "repin APPLY=1" in events.read_text()


def test_a_failed_canary_exits_nonzero_and_still_resumes(tmp_path):
    r, events, _ = _run(tmp_path, repin_rc=1)
    assert r.returncode == 1
    ev = events.read_text().split("\n")
    assert "resume" in ev and ev.index("resume") > ev.index("repin APPLY=1")
    assert ev.count("resume") == 1


def test_the_record_holds_each_instance_result(tmp_path):
    r, _, logs = _run(tmp_path, repin_rc=1)
    recs = sorted(logs.glob("pg-canary-weekly-*.log"))
    assert len(recs) == 1 and re.fullmatch(r"pg-canary-weekly-\d{8}-\d{4}\.log", recs[0].name)
    text = recs[0].read_text()
    assert "office: current" in text and "dispatch: CANARY FAILED" in text
    assert "RESULT: FAILED" in text


def test_no_load_headroom_defers_without_pausing_or_running(tmp_path):
    r, events, logs = _run(tmp_path, load_rc=1)
    assert r.returncode == 75
    ev = events.read_text()
    assert "pause" not in ev and "repin" not in ev
    assert "RESULT: DEFERRED" in next(logs.glob("pg-canary-weekly-*.log")).read_text()


def test_units_are_weekly_alerting_and_never_catch_up():
    unit, timer = UNIT.read_text(), TIMER.read_text()
    assert "OnFailure=corporatetraveldc-unit-failure-notify@%n.service" in unit
    assert "Type=oneshot" in unit and "scripts/pg-canary-weekly.sh" in unit
    assert re.search(r"^OnCalendar=Sun \*-\*-\* 06:15:00 UTC$", timer, re.M)
    assert re.search(r"^Persistent=false$", timer, re.M)
    assert "WantedBy=timers.target" in timer


def test_the_window_clears_the_backup_and_the_weekly_image_update():
    # nightly backup ~03:40-04:05Z, weekly external image update Sun 04:15 ET = 09:15Z (winter) / 08:15Z (summer)
    m = re.search(r"^OnCalendar=Sun \*-\*-\* (\d\d):(\d\d):00 UTC$", TIMER.read_text(), re.M)
    start = int(m.group(1)) * 60 + int(m.group(2))
    assert 4 * 60 + 5 < start and start + 90 <= 8 * 60 + 15
