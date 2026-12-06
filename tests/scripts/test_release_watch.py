"""Release watcher (operator 2026-12-06): a 6-month heads-up, an upgrade-test window at the earlier of T-60 days and the
beta freeze, weekly readiness checks (/boot headroom, third-party repos, board kernel), end-of-life warnings, and a
quiet Debian side until a date exists. All network, time and system paths stubbed through RELEASE_WATCH_* seams."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RW = ROOT / "scripts/release-watch.py"

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Beta Freeze (starts at 1400 UTC)
DTSTART:20270223T080000Z
END:VEVENT
BEGIN:VEVENT
SUMMARY:Final Release Public Availability (GA)
DTSTART:20270420T080000Z
END:VEVENT
BEGIN:VEVENT
SUMMARY:Current Final Target date
DTSTART:20270420T080000Z
END:VEVENT
END:VCALENDAR
"""
CSV = """version,codename,series,created,release,eol,eol-lts,eol-elts
13,Trixie,trixie,2023-06-10,2025-08-09,2028-08-09,2030-06-30,2035-06-30
14,Forky,forky,2025-08-09{forky_release}
"""


def ts(s):
    return int(datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


def _setup(tmp_path, eol="2027-12-08", forky_release="", repos_ok=True):
    fx = tmp_path / "fx"
    fx.mkdir()
    (fx / "f46.ics").write_text(ICS)
    (fx / "bodhi45.json").write_text(json.dumps({"name": "F45", "eol": eol}))
    (fx / "debian.csv").write_text(CSV.format(forky_release=forky_release))
    m = {"https://fedorapeople.org/groups/schedule/f-46/f-46-key.ics": "f46.ics",
         "https://bodhi.fedoraproject.org/releases/F45": "bodhi45.json",
         "https://salsa.debian.org/debian/distro-info-data/-/raw/main/debian.csv": "debian.csv"}
    arch = os.uname().machine
    if repos_ok:
        m[f"https://copr.example.invalid/kernel-rpi/fedora-46-{arch}/repodata/repomd.xml"] = "f46.ics"
    (fx / "fixtures.json").write_text(json.dumps(m))
    repos = tmp_path / "repos"
    repos.mkdir()
    (repos / "kernel-rpi.repo").write_text("[kernel-rpi]\nbaseurl=https://copr.example.invalid/kernel-rpi/fedora-$releasever-$basearch/\n"
                                           "enabled=1\n[updates-testing-kernel-rpi]\nbaseurl=https://copr.example.invalid/t/fedora-$releasever-$basearch/\nenabled=0\n")
    (repos / "fedora.repo").write_text("[fedora]\nmetalink=https://mirrors.example.invalid/?repo=fedora-$releasever\nenabled=1\n")
    osr = tmp_path / "os-release"
    osr.write_text('NAME="Fedora Linux"\nVERSION_ID=45\n')
    return fx, repos, osr


def _run(tmp_path, now, fx, repos, osr, boot=None):
    env = dict(os.environ, RELEASE_WATCH_NOW=str(now), RELEASE_WATCH_STATE=str(tmp_path / "state.json"),
               RELEASE_WATCH_OS_RELEASE=str(osr), RELEASE_WATCH_FIXTURES=str(fx), RELEASE_WATCH_REPOS_DIR=str(repos),
               RELEASE_WATCH_BOOT=str(boot or tmp_path), RELEASE_WATCH_DNF="skip",
               RELEASE_WATCH_NTFY_LOG=str(tmp_path / "ntfy.log"))
    r = subprocess.run([sys.executable, str(RW), "run"], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    p = tmp_path / "ntfy.log"
    return r.stdout, [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_quiet_far_out_then_headsup_at_six_months(tmp_path):
    fx, repos, osr = _setup(tmp_path)
    out, alerts = _run(tmp_path, ts("2026-08-01"), fx, repos, osr)
    assert "upgrade test from 2027-02-19" in out and alerts == []
    out, alerts = _run(tmp_path, ts("2026-12-06"), fx, repos, osr)
    assert [a["title"] for a in alerts] == ["Fedora 46 is coming"]
    _, again = _run(tmp_path, ts("2026-12-13"), fx, repos, osr)
    assert len(again) == 1                                                     # once per key


def test_window_opens_at_t_minus_60_and_runs_checks(tmp_path):
    fx, repos, osr = _setup(tmp_path)
    out, alerts = _run(tmp_path, ts("2027-02-18"), fx, repos, osr)
    assert "Fedora 46: upgrade test window open" not in [a["title"] for a in alerts]
    out, alerts = _run(tmp_path, ts("2027-02-19"), fx, repos, osr)
    titles = [a["title"] for a in alerts]
    assert "Fedora 46: upgrade test window open" in titles
    assert "third-party repos: all 1 answer for Fedora 46" in out              # disabled + official repos skipped
    assert "/boot free" in out


def test_missing_repo_fails_weekly_not_daily(tmp_path):
    fx, repos, osr = _setup(tmp_path, repos_ok=False)
    _, alerts = _run(tmp_path, ts("2027-02-19"), fx, repos, osr)
    fails = [a for a in alerts if a["title"] == "Fedora 46: upgrade NOT ready"]
    assert len(fails) == 1 and fails[0]["priority"] == 4 and "kernel-rpi" in fails[0]["msg"]
    _, alerts = _run(tmp_path, ts("2027-02-20"), fx, repos, osr)              # same ISO week: no repeat
    assert len([a for a in alerts if a["title"] == "Fedora 46: upgrade NOT ready"]) == 1
    _, alerts = _run(tmp_path, ts("2027-02-27"), fx, repos, osr)              # next week: again
    assert len([a for a in alerts if a["title"] == "Fedora 46: upgrade NOT ready"]) == 2


def test_boot_headroom_counts_one_kernel_per_build(tmp_path):
    fx, repos, osr = _setup(tmp_path)
    boot = tmp_path / "boot"
    boot.mkdir()
    for flavor in ("rpi5", "rpi"):
        (boot / f"vmlinux-6.18.62-1.{flavor}.fc45.aarch64").write_bytes(b"0" * 1000)
        (boot / f"System.map-6.18.62-1.{flavor}.fc45.aarch64").write_bytes(b"0" * 100)
    out, _ = _run(tmp_path, ts("2027-02-19"), fx, repos, osr, boot=boot)
    assert "for 2 kernel build(s)" in out and "needs 50 MB" in out          # 2.2 KB of kernels + the 50 MB margin


def test_eol_warning_within_60_days(tmp_path):
    fx, repos, osr = _setup(tmp_path, eol="2027-01-15")
    _, alerts = _run(tmp_path, ts("2026-12-01"), fx, repos, osr)
    assert any(a["title"] == "Fedora 45 reaches end of life 2027-01-15" and a["priority"] == 4 for a in alerts)


def test_debian_quiet_until_dated_then_window(tmp_path):
    fx, repos, osr = _setup(tmp_path)
    out, alerts = _run(tmp_path, ts("2026-12-06"), fx, repos, osr)
    assert "no release date announced yet" in out and not [a for a in alerts if "Debian" in a["title"]]
    dated = tmp_path / "dated"
    dated.mkdir()
    fx2, repos2, osr2 = _setup(dated, forky_release=",2027-07-01")
    _, alerts = _run(dated, ts("2027-05-10"), fx2, repos2, osr2)
    titles = [a["title"] for a in alerts]
    assert "Debian 14 (forky) has a date" in titles and "Debian forky: container base test window open" in titles


def test_units_and_codename_source():
    timer = (ROOT / ".config/systemd/user/corporatetraveldc-release-watch.timer").read_text()
    assert "Persistent=true" in timer and "\nRequires=" not in timer
    svc = (ROOT / ".config/systemd/user/corporatetraveldc-release-watch.service").read_text()
    assert "release-watch.py run" in svc
    assert 'SUITES = [("debian", "trixie")' in (ROOT / "scripts/build/apt-snapshot-guard.py").read_text()
