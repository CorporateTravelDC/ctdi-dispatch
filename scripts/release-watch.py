#!/usr/bin/env python3
"""scripts/release-watch.py -- watch the next Fedora (host) and Debian (container base) releases and open an upgrade
test window early (operator 2026-12-06).

Why: the Fedora 45 upgrade on 2026-12-06 was found a month after its release, and at reboot time /boot turned out
to be 114 MB short (nine kernels: three builds x three versions). Upgrades should be rehearsed, not discovered.

  run (timer, weekly; Persistent)
    Fedora: the current release N comes from /etc/os-release; N+1's official schedule (fedorapeople key ICS) gives
      its beta freeze and current final target date; Bodhi gives N's end of life.
      - 6 months before N+1's final target: one heads-up (p3) with the dates.
      - the upgrade-test window opens at the EARLIER of (final target - 60 days) and the beta freeze. From then on,
        weekly readiness checks run until the box is on N+1:
          /boot headroom: free space for one more kernel of every installed kernel build, plus 50 MB
          third-party repos: every enabled repo whose baseurl uses $releasever answers for N+1
          the board-specific kernel (kernel-rpi5-core) exists for N+1 (dnf repoquery, unprivileged)
        p3 when the window opens and when everything passes; p4 for each week a check fails.
      - N's end of life within 60 days: p4.
    Debian (container base): the codename the images pin (the apt-snapshot guard's suites) and distro-info-data's
      debian.csv. When the next codename gets a release date: a heads-up; 60 days before it: the window opens with a
      checklist (base image tag, snapshot suites, a throwaway rebuild). The current codename's end of life within
      180 days: p4. No date announced yet is normal and stays quiet.
  status    print the state

Read-only on the system: it never upgrades, downloads packages or changes repos. Alerts go to ops-health once per key.
Test seams: RELEASE_WATCH_NOW, RELEASE_WATCH_STATE, RELEASE_WATCH_OS_RELEASE, RELEASE_WATCH_FIXTURES (dir with
url-to-file map fixtures.json), RELEASE_WATCH_REPOS_DIR, RELEASE_WATCH_BOOT, RELEASE_WATCH_DNF ("skip"),
RELEASE_WATCH_NTFY_LOG. ASCII output only.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
STATE = Path(os.environ.get("RELEASE_WATCH_STATE", "/var/lib/corporatetraveldc/release-watch.json"))
OS_RELEASE = Path(os.environ.get("RELEASE_WATCH_OS_RELEASE", "/etc/os-release"))
REPOS_DIR = Path(os.environ.get("RELEASE_WATCH_REPOS_DIR", "/etc/yum.repos.d"))
BOOT = Path(os.environ.get("RELEASE_WATCH_BOOT", "/boot"))
ENV_FILE = Path("/etc/corporatetraveldc/dispatch.env")
SECRETS_FILE = Path("/etc/corporatetraveldc/dispatch-secrets.env")
FEDORA_ICS = "https://fedorapeople.org/groups/schedule/f-{n}/f-{n}-key.ics"
BODHI = "https://bodhi.fedoraproject.org/releases/F{n}"
DEBIAN_CSV = "https://salsa.debian.org/debian/distro-info-data/-/raw/main/debian.csv"
OFFICIAL_REPOS = {"fedora", "updates", "updates-testing", "fedora-cisco-openh264"}
DAY = 86400


def now() -> int:
    v = os.environ.get("RELEASE_WATCH_NOW")
    return int(v) if v else int(dt.datetime.now(dt.timezone.utc).timestamp())


def day(epoch: int | None) -> str | None:
    return None if epoch is None else dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%d")


def fetch(url: str) -> str | None:
    fx = os.environ.get("RELEASE_WATCH_FIXTURES")
    if fx:
        m = json.loads((Path(fx) / "fixtures.json").read_text())
        f = m.get(url)
        return (Path(fx) / f).read_text() if f else None
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json, text/calendar, text/plain, */*",
                                                   "User-Agent": "ctdc-release-watch"})
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 (fixed https hosts)
            return r.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, TimeoutError):
        return None


def reachable(url: str) -> bool:
    fx = os.environ.get("RELEASE_WATCH_FIXTURES")
    if fx:
        return url in json.loads((Path(fx) / "fixtures.json").read_text())
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=30) as r:  # noqa: S310
            return 200 <= r.status < 300
    except (urllib.error.URLError, OSError, TimeoutError):
        return False


# --- Fedora ---------------------------------------------------------------------------------------
def os_version() -> int | None:
    try:
        m = re.search(r'^VERSION_ID="?(\d+)', OS_RELEASE.read_text(), re.M)
        return int(m.group(1)) if m else None
    except OSError:
        return None


def ics_milestones(text: str) -> dict:
    text = text.replace("\r\n ", "").replace("\n ", "")
    out: dict = {}
    for ev in text.split("BEGIN:VEVENT")[1:]:
        s = re.search(r"^SUMMARY:(.*)$", ev, re.M)
        d = re.search(r"^DTSTART[^:]*:(\d{8})", ev, re.M)
        if not (s and d):
            continue
        summary = s.group(1).strip()
        epoch = int(dt.datetime.strptime(d.group(1), "%Y%m%d").replace(tzinfo=dt.timezone.utc).timestamp())
        if summary.startswith("Beta Freeze"):
            out.setdefault("beta_freeze", epoch)
        elif summary.startswith("Current Final Target date"):
            out["final_target"] = epoch
        elif summary.startswith("Final Release Public Availability"):
            out.setdefault("final_ga", epoch)
    if "final_target" not in out and "final_ga" in out:
        out["final_target"] = out["final_ga"]
    return out


def boot_headroom() -> tuple[bool, str]:
    """Free space for one more kernel of every installed build (newest file set per build) + 50 MB."""
    builds: dict = {}
    for v in BOOT.glob("vmlinux-*"):
        m = re.search(r"\.(rpi\d*)\.fc\d+", v.name)
        flavor = m.group(1) if m else "generic"
        if flavor not in builds or v.stat().st_mtime > builds[flavor].stat().st_mtime:
            builds[flavor] = v
    need = 50 * 1024 * 1024
    for v in builds.values():
        ver = v.name[len("vmlinux-"):]
        for f in (v, BOOT / f"System.map-{ver}", BOOT / f"config-{ver}"):
            need += f.stat().st_size if f.exists() else 0
        dtb = BOOT / f"dtb-{ver}"
        need += sum(p.stat().st_size for p in dtb.rglob("*") if p.is_file()) if dtb.is_dir() else 0
    st = os.statvfs(BOOT)
    free = st.f_bavail * st.f_frsize
    ok = free >= need
    return ok, f"/boot free {free // 2**20} MB, needs {need // 2**20} MB for {len(builds)} kernel build(s)"


def third_party_repos(nxt: int) -> tuple[bool, str]:
    arch = os.uname().machine
    missing, checked = [], 0
    for f in sorted(REPOS_DIR.glob("*.repo")):
        section, enabled, base = None, False, None
        rows = f.read_text().splitlines() + ["[__end__]"]
        for ln in rows:
            m = re.match(r"^\[(.+)\]$", ln.strip())
            if m:
                if section and enabled and base and "$releasever" in base and section not in OFFICIAL_REPOS:
                    checked += 1
                    url = base.replace("$releasever", str(nxt)).replace("$basearch", arch).rstrip("/") + "/repodata/repomd.xml"
                    if not reachable(url):
                        missing.append(section)
                section, enabled, base = m.group(1), False, None
                continue
            k, _, v = ln.partition("=")
            k, v = k.strip(), v.strip()
            if k == "enabled":
                enabled = v == "1"
            elif k == "baseurl":
                base = v.split()[0] if v else None
    if missing:
        return False, f"third-party repos without Fedora {nxt}: {', '.join(missing)} (of {checked} checked)"
    return True, f"third-party repos: all {checked} answer for Fedora {nxt}"


def board_kernel(nxt: int) -> tuple[bool | None, str]:
    if os.environ.get("RELEASE_WATCH_DNF") == "skip":
        return None, "board kernel: not checked"
    try:
        r = subprocess.run(["dnf", "repoquery", "--assumeno", "-q", f"--releasever={nxt}", "--repo=kernel-rpi",
                            "--latest-limit=1", "--qf", "%{evr}\n", "kernel-rpi5-core"],
                           capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None, "board kernel: dnf not runnable"
    evr = next((ln.strip() for ln in r.stdout.splitlines() if re.match(r"^\d", ln.strip())), None)
    return (True, f"board kernel kernel-rpi5-core {evr}") if evr else (False, f"board kernel: no kernel-rpi5-core for Fedora {nxt} yet")


def fedora(st: dict, t: int) -> list[str]:
    log: list[str] = []
    cur = os_version()
    if cur is None:
        return ["fedora: no VERSION_ID in os-release"]
    nxt = cur + 1
    ics = fetch(FEDORA_ICS.format(n=nxt))
    ms = ics_milestones(ics) if ics else {}
    f = st.setdefault("fedora", {})
    f.update({"current": cur, "next": nxt, "checked_at": day(t)})
    if "final_target" not in ms:
        log.append(f"fedora: no schedule for {nxt} yet")
    else:
        start = min(ms["final_target"] - 60 * DAY, ms.get("beta_freeze", ms["final_target"]))
        f.update({"beta_freeze": day(ms.get("beta_freeze")), "final_target": day(ms["final_target"]),
                  "test_window_opens": day(start)})
        log.append(f"fedora: {cur} -> {nxt}: beta freeze {day(ms.get('beta_freeze'))}, final target "
                   f"{day(ms['final_target'])}, upgrade test from {day(start)}")
        if t >= ms["final_target"] - 182 * DAY:
            alert(st, f"fedora{nxt}:headsup", f"Fedora {nxt} is coming",
                  f"Fedora {nxt}: beta freeze {day(ms.get('beta_freeze'))}, final target {day(ms['final_target'])}. "
                  f"The upgrade test window opens {day(start)} (T-60 days or beta freeze, whichever is first).", 3)
        if t >= start:
            checks = [boot_headroom(), third_party_repos(nxt), board_kernel(nxt)]
            log += ["  " + msg for _, msg in checks]
            failed = [msg for ok, msg in checks if ok is False]
            week = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%G-W%V")
            alert(st, f"fedora{nxt}:window", f"Fedora {nxt}: upgrade test window open",
                  f"Rehearse the upgrade to Fedora {nxt} now (final target {day(ms['final_target'])}). "
                  + " | ".join(msg for _, msg in checks), 3)
            if failed:
                alert(st, f"fedora{nxt}:fail:{week}", f"Fedora {nxt}: upgrade NOT ready",
                      " | ".join(failed) + ". Fix before the upgrade (see docs/RELEASE_WATCH.md).", 4)
            elif all(ok for ok, _ in checks):
                alert(st, f"fedora{nxt}:ready", f"Fedora {nxt}: upgrade checks pass",
                      " | ".join(msg for _, msg in checks), 3)
    bodhi = fetch(BODHI.format(n=cur))
    try:
        eol = json.loads(bodhi).get("eol") if bodhi else None
    except ValueError:
        eol = None
    if eol:
        f["current_eol"] = eol
        eol_t = int(dt.datetime.strptime(eol, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp())
        if t >= eol_t - 60 * DAY:
            alert(st, f"fedora{cur}:eol", f"Fedora {cur} reaches end of life {eol}",
                  f"Fedora {cur} stops getting updates on {eol}. Upgrade to {nxt} before then.", 4)
    return log


# --- Debian (container base) ----------------------------------------------------------------------
def base_codename() -> str | None:
    try:
        text = (HERE / "build/apt-snapshot-guard.py").read_text()
        m = re.search(r'SUITES = \[\("debian", "([a-z]+)"\)', text)
        return m.group(1) if m else None
    except OSError:
        return None


def debian(st: dict, t: int) -> list[str]:
    code = base_codename()
    text = fetch(DEBIAN_CSV)
    if not code or not text:
        return [f"debian: {'no codename' if not code else 'release data unavailable'}"]
    rows = list(csv.DictReader(io.StringIO(text)))
    by = {r["series"]: r for r in rows if r.get("version")}
    cur = by.get(code)
    if not cur:
        return [f"debian: {code} not in the release data"]
    nxt = next((r for r in rows if r.get("version") and r["version"].isdigit()
                and int(r["version"]) == int(cur["version"]) + 1), None)
    d = st.setdefault("debian", {})
    d.update({"base": code, "base_eol": cur.get("eol") or None, "checked_at": day(t)})
    log = [f"debian: images on {code} ({cur['version']}), eol {cur.get('eol') or 'not set'}"]

    def ep(s: str | None) -> int | None:
        return int(dt.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp()) if s else None

    if nxt:
        rel = ep(nxt.get("release") or None)
        d.update({"next": nxt["series"], "next_release": nxt.get("release") or None})
        if rel is None:
            log.append(f"debian: next is {nxt['series']} ({nxt['version']}), no release date announced yet")
        else:
            log.append(f"debian: next is {nxt['series']} ({nxt['version']}), release {nxt['release']}")
            alert(st, f"debian{nxt['version']}:headsup", f"Debian {nxt['version']} ({nxt['series']}) has a date",
                  f"Debian {nxt['series']} is set for {nxt['release']}. The container base ({code}) test window "
                  f"opens {day(rel - 60 * DAY)}.", 3)
            if t >= rel - 60 * DAY:
                alert(st, f"debian{nxt['version']}:window", f"Debian {nxt['series']}: container base test window open",
                      f"Rehearse the base move {code} -> {nxt['series']}: base image tag for {nxt['series']}, snapshot "
                      "suites in apt-snapshot-guard.py, one throwaway rebuild and the image tests.", 3)
    eol = ep(cur.get("eol") or None)
    if eol and t >= eol - 180 * DAY:
        alert(st, f"debian{cur['version']}:eol", f"Debian {code} reaches end of life {cur['eol']}",
              f"The images' base ({code}) ends regular support on {cur['eol']}. Move to the next release first.", 4)
    return log


# --- state + alerts --------------------------------------------------------------------------------
def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def read_env_var(name: str, path: Path) -> str:
    try:
        for ln in path.read_text().splitlines():
            if ln.startswith(name + "="):
                return ln.split("=", 1)[1]
    except OSError:
        pass
    return ""


def alert(st: dict, key: str, title: str, msg: str, priority: int) -> None:
    sent = st.setdefault("alerts_sent", [])
    if key in sent:
        return
    sent.append(key)
    del sent[:-200]
    sink = os.environ.get("RELEASE_WATCH_NTFY_LOG")
    if sink:
        with open(sink, "a") as fh:
            fh.write(json.dumps({"key": key, "title": title, "priority": priority, "msg": msg}) + "\n")
        return
    base = read_env_var("NTFY_BASE_URL", ENV_FILE) or "http://127.0.0.1:2586"
    topic = read_env_var("NTFY_OPS_TOPIC", ENV_FILE) or "ops-health"
    token = read_env_var("NTFY_TOKEN", SECRETS_FILE).split(":", 1)[0]
    req = urllib.request.Request(f"{base}/{topic}", data=msg.encode(), method="POST",
                                 headers={"Title": title, "Priority": str(priority), "Tags": "calendar"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        urllib.request.urlopen(req, timeout=5).close()  # noqa: S310 (operator's own ntfy)
    except (urllib.error.URLError, OSError):
        print(f"release-watch: ntfy send failed (token_set={'yes' if token else 'no'})")


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "run"
    st = load_state()
    if cmd == "status":
        print(json.dumps({k: v for k, v in st.items() if k != "alerts_sent"}, indent=2, sort_keys=True))
        return 0
    if cmd != "run":
        print("usage: release-watch.py run | status", file=sys.stderr)
        return 2
    t = now()
    for line in fedora(st, t) + debian(st, t):
        print(line)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.new")
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n")
    tmp.replace(STATE)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
