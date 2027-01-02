"""A quadlet that a timer starts must not also start at boot (operator 2027-01-02: fix the failed units).

WantedBy=default.target in a quadlet's [Install] section makes systemd start the job at every boot and login, as
well as at its timer. faa-cifp-parse started 46 s after the 2027-01-01 boot, before the stack was up, and failed.
The timer alone runs the job, and Persistent=true catches up a missed run. docs/BOOT_STORM_TIMER_REQUIRES.md.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
QUADLETS = ROOT / ".config" / "containers" / "systemd"
TIMERS = ROOT / ".config" / "systemd" / "user"


def _timer_started():
    return sorted(p for p in QUADLETS.glob("*.container") if (TIMERS / f"{p.stem}.timer").is_file())


def test_there_are_timer_started_quadlets():
    names = {p.stem for p in _timer_started()}
    assert {"corporatetraveldc-faa-cifp-parse", "corporatetraveldc-faa-cifp-pull"} <= names


def test_no_timer_started_quadlet_is_wanted_at_boot():
    bad = []
    for p in _timer_started():
        for line in p.read_text().splitlines():
            if line.strip().replace(" ", "").startswith("WantedBy=") and not line.lstrip().startswith("#"):
                bad.append(f"{p.name}: {line.strip()}")
    assert not bad, bad
