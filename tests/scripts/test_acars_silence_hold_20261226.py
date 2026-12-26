"""2026-12-26 (operator): the ACARS/VDLM/HFDL silence watchdog honours a hold.

The VDL antenna failed on 2026-12-25 and VDLM is disabled pending new
hardware. A hold file silences that channel's "feed silent" push; traffic
again removes the hold and pushes one "feed back" message.

The tests run the real script with stand-in `journalctl` and `curl` on PATH
and a temporary state directory. No network, no unit, no real journal.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "acars-feed-silence-watchdog.sh"


def _journal(deltas: list[int], total: int = 0) -> str:
    """acarsrouter's 3-line VDLM summary blocks, oldest first."""
    out = []
    t = 1_700_000_000
    for d in deltas:
        total += d
        out.append(f"{t}.000000 host acars_router[1]: INFO acars_connection_manager::message_handler: "
                   "VDLM in the last 5 minute(s):")
        out.append(f"{t}.000001 host acars_router[1]: Total messages processed: {total}")
        out.append(f"{t}.000002 host acars_router[1]: Total messages processed since last update: {d}")
        t += 300
    return "\n".join(out) + "\n"


@pytest.fixture()
def rig(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    state = tmp_path / "acars-silence-state"
    state.mkdir()
    pushes = tmp_path / "pushes.txt"
    journal = tmp_path / "journal.txt"
    (bin_dir / "journalctl").write_text(f'#!/bin/bash\ncat "{journal}"\n')
    # curl stand-in: record the Title header only.
    (bin_dir / "curl").write_text(
        '#!/bin/bash\nwhile [[ $# -gt 0 ]]; do\n'
        f'  if [[ "$1" == -H && "$2" == Title:* ]]; then echo "$2" >> "{pushes}"; fi\n'
        '  shift\ndone\nexit 0\n')
    for f in bin_dir.iterdir():
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", ACARS_SILENCE_STATE_DIR=str(state))

    def run(*args):
        return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True,
                              text=True, timeout=60)

    def titles():
        return pushes.read_text().splitlines() if pushes.exists() else []

    # VDLM armed with a real past peak, as on the box.
    (state / "VDLM.state.json").write_text(json.dumps({"armed": True, "peak_total": 30942}))
    return run, journal, state, titles


def test_silent_without_hold_still_pushes(rig):
    run, journal, state, titles = rig
    journal.write_text(_journal([0, 0, 0]))
    assert run().returncode == 0
    assert titles() == ["Title: VDLM feed silent"]


def test_hold_silences_the_push(rig):
    run, journal, state, titles = rig
    assert run("--hold", "VDLM", "antenna failed 2026-12-25").returncode == 0
    assert (state / "VDLM.hold").read_text().startswith("antenna failed 2026-12-25")
    journal.write_text(_journal([0, 0, 0]))
    r = run()
    assert r.returncode == 0
    assert titles() == []
    assert "on hold" in r.stdout
    assert (state / "VDLM.hold").exists()


def test_traffic_again_clears_hold_and_pushes_once(rig):
    run, journal, state, titles = rig
    run("--hold", "VDLM", "antenna failed")
    journal.write_text(_journal([0, 0, 7]))
    assert run().returncode == 0
    assert titles() == ["Title: VDLM feed back"]
    assert not (state / "VDLM.hold").exists()
    # Next run with traffic: no second "back" push.
    journal.write_text(_journal([0, 7, 9]))
    run()
    assert titles() == ["Title: VDLM feed back"]


def test_release_and_bad_channel(rig):
    run, journal, state, titles = rig
    run("--hold", "VDLM", "x")
    assert run("--release", "VDLM").returncode == 0
    assert not (state / "VDLM.hold").exists()
    assert run("--hold", "NOPE", "x").returncode == 2


def test_status_shows_hold(rig):
    run, journal, state, titles = rig
    run("--hold", "VDLM", "antenna failed")
    journal.write_text(_journal([0, 0, 0]))
    r = run("--status")
    assert "HOLD: antenna failed" in r.stdout
    assert titles() == []
