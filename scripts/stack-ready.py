#!/usr/bin/env python3
"""
scripts/stack-ready.py -- databases first, boot safeties green, then everything else (operator 2027-01-02).

Operator 2027-01-02: "no quadlet ever starts before whatever database it needs is there ... all the databases have
to be loaded before any quadlet ever starts moving, and the bootstrap trigger safeties have to be green before
something launches (unless a human in the loop has already set a diagnostic run for this). Those things are going
to blow up loudly." Why: at the 2027-01-01 06:51Z boot (uncommanded; the hold was cleared 07:47:56Z),
faa-cifp-parse started at 06:51:51Z and office-enabled at 07:11Z, both inside the hold and before the stack was up.
docs/BOOT_STORM_TIMER_REQUIRES.md, "Databases first, safeties green".

Commands (the operator's user manager runs them; ASCII output only):
  gate UNIT        every quadlet's ExecStartPre (.config/containers/systemd/container.d/10-stack-ready.conf, %N).
                   A diagnostic pass for UNIT -> start (the checks are skipped, and the journal says so).
                   A database unit -> start once the boot safeties are green.
                   Any other unit -> start once the ready mark for THIS boot exists, no uncommanded-reboot hold
                   exists, and every required database is running (and healthy, where it has a health check).
                   Waits up to STACK_READY_GATE_WAIT_S (1800) for that, then refuses: exit 1, the unit fails,
                   and one alert per boot and reason goes to ops-health (unit-failure-notify.sh).
  mark             the bring-up (stack-boot-ctl.sh) after it started the databases: waits for the safeties and
                   for every required database to pass its health check, then writes the ready mark for this boot.
                   Exit 1 (and one alert) if that does not happen in time; the bring-up then starts nothing else.
  wait-safeties    the bring-up, before it starts anything: waits up to STACK_READY_HOLD_WAIT_S (14400).
  members --dbs|--late
                   the units the bring-up starts from live state: --dbs every required database; --late the
                   enabled office apps, the enabled radio units and the installed blog apps (see "Enabled" below).
  diag UNIT [--minutes N] | diag --clear UNIT | diag --list
                   a diagnostic pass for one unit, set by a human from the operator's account (default 60 min,
                   at most 1440). The pass lives in the operator's runtime directory (mode 0700), which no agent
                   account can write.
  status [--no-manifest]
                   safeties, databases, mark, members and passes, one line each. No changes. --no-manifest skips
                   the manifest check (a relay rehearsal runs this script from an unsigned scratch tree).

Boot safeties (all must hold): /run/ctdc-boot-guard/verified exists (this boot was commanded, or its hold was
cleared), /var/lib/ctdc-lockdown/uncommanded-reboot-hold does not exist, /var/lib/ctdc-lockdown/lockdown-active
does not exist, and the signed manifest verifies this script and the bring-up. A lockdown that starts later in a
session does not refuse starts here: the mark already exists, and lockdown.sh keeps its own behaviour.

Enabled (operator 2027-01-02: "a trigger that adds them to the lists ... if they are enabled"):
  office  corporatetraveldc-office-enabled.timer is enabled -> the office database joins the databases, and the
          other ENABLED_UNITS of scripts/office-skeleton-ctl.py (FreshRSS, whisper.cpp) join --late.
  radio   a unit of RADIO_AT_BOOT whose every ConditionPathExists= path exists (its hardware and secrets are
          present) joins --late. ardopcf and fldigi stay on demand (operator 2026-11-27).
  blog    a quadlet of The Executive Standard's stack installed in ~/.config/containers/systemd: es-postgres joins
          the databases; es-artalk, then es-newsletter, join --late.

Test seam (honoured only when not root): STACK_READY_TEST_ROOT puts every path under it and skips the manifest
check; STACK_READY_PODMAN / STACK_READY_SYSTEMCTL / STACK_READY_NOTIFY name stand-in commands.
"""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import time

REPO = pathlib.Path(__file__).resolve().parents[1]
TAG = "stack-ready:"
TEST_ROOT = os.environ.get("STACK_READY_TEST_ROOT", "") if os.geteuid() != 0 else ""

# database unit -> (container name, has a HealthCmd). The office database is required only when office is enabled.
DATABASES = {
    "corporatetraveldc-pgsql": ("corporatetraveldc-pgsql", True),
    "nextcloud-db": ("nextcloud-db", False),
}
OFFICE_DB = "corporatetraveldc-pgsql-office"
OFFICE_TIMER = "corporatetraveldc-office-enabled.timer"
# The four radio units that carried [Install] WantedBy=default.target until 2027-01-02.
RADIO_AT_BOOT = ("corporatetraveldc-aprs-igate", "corporatetraveldc-direwolf", "corporatetraveldc-pat",
                 "corporatetraveldc-rigctld")
RADIO_DIR = REPO / ".config/containers/systemd/emcomm-radio"
# The Executive Standard's own stack (executivestandard-website repository, installed as user quadlets beside these).
# It carried [Install] WantedBy=default.target until 2027-01-02, so es-postgres and es-newsletter started at 06:51:3xZ on
# 2027-01-01, inside the uncommanded-reboot hold. Each joins only when its quadlet is installed.
ES_DB = "es-postgres"
ES_APPS = ("es-artalk", "es-newsletter")   # start order: es-newsletter calls es-artalk
MANIFEST_FILES = ("scripts/stack-ready.py", "scripts/stack-boot-ctl.sh",
                  ".config/containers/systemd/container.d/10-stack-ready.conf")


def _p(path: str) -> pathlib.Path:
    return pathlib.Path(TEST_ROOT + path) if TEST_ROOT else pathlib.Path(path)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


VERIFIED = "/run/ctdc-boot-guard/verified"
HOLD = "/var/lib/ctdc-lockdown/uncommanded-reboot-hold"
LOCKDOWN = "/var/lib/ctdc-lockdown/lockdown-active"
BOOT_ID = "/proc/sys/kernel/random/boot_id"


def state_dir() -> pathlib.Path:
    base = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
    return _p(base + "/ctdc-stack-ready")


def boot_id() -> str:
    try:
        return _p(BOOT_ID).read_text().strip()
    except OSError:
        return "unknown"


def _run(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(cmd, 124, "", type(e).__name__)


def _cmd(var: str, default: str) -> list[str]:
    return (os.environ.get(var) or default).split()


# ------------------------------------------------------------------------------------------------- checks --
def safeties(check_manifest: bool = True) -> list[str]:
    """The reasons the boot safeties are not green (empty list: green)."""
    bad = []
    if not _p(VERIFIED).is_file():
        bad.append("this boot is not marked verified by the boot guard (/run/ctdc-boot-guard/verified)")
    if _p(HOLD).exists():
        bad.append("an uncommanded-reboot hold exists (/var/lib/ctdc-lockdown/uncommanded-reboot-hold)")
    if _p(LOCKDOWN).exists():
        bad.append("the lockdown marker exists (/var/lib/ctdc-lockdown/lockdown-active)")
    if check_manifest and not TEST_ROOT:
        r = _run(["bash", str(REPO / "scripts/verify-manifest.sh"), *MANIFEST_FILES], timeout=60)
        if r.returncode != 0:
            bad.append("the signed manifest does not verify the gate files")
    return bad


def office_enabled() -> bool:
    r = _run(_cmd("STACK_READY_SYSTEMCTL", "systemctl") + ["--user", "is-enabled", OFFICE_TIMER])
    return r.stdout.strip() == "enabled"


def office_apps() -> list[str]:
    spec = importlib.util.spec_from_file_location("office_skeleton_ctl", REPO / "scripts/office-skeleton-ctl.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return [u for u in mod.ENABLED_UNITS if u != OFFICE_DB]


def installed(unit: str) -> bool:
    """A user quadlet for UNIT is installed (top level of the live quadlet directory)."""
    home = os.environ.get("HOME") or str(pathlib.Path.home())
    return _p(f"{home}/.config/containers/systemd/{unit}.container").is_file()


def required_databases() -> dict[str, tuple[str, bool]]:
    dbs = dict(DATABASES)
    if office_enabled():
        dbs[OFFICE_DB] = (OFFICE_DB, True)
    if installed(ES_DB):
        dbs[ES_DB] = (ES_DB, True)
    return dbs


def _conditions(unit: str) -> list[str]:
    f = RADIO_DIR / f"{unit}.container"
    out = []
    for line in f.read_text().splitlines():
        m = re.match(r"\s*ConditionPathExists=(\S+)\s*$", line)
        if m:
            out.append(m.group(1))
    return out


def radio_enabled() -> list[str]:
    on = []
    for unit in RADIO_AT_BOOT:
        conds = _conditions(unit)
        if conds and all(_p(c).exists() for c in conds):
            on.append(unit)
    return on


def late_members() -> list[str]:
    return (office_apps() if office_enabled() else []) + radio_enabled() + [u for u in ES_APPS if installed(u)]


def db_state(dbs: dict[str, tuple[str, bool]], run_health: bool) -> list[str]:
    """The reasons the required databases are not there (empty: all there). run_health runs each health check
    (the mark); otherwise the last recorded health status is read (every gate; cheap)."""
    podman = _cmd("STACK_READY_PODMAN", "podman")
    bad = []
    for unit, (name, health) in dbs.items():
        r = _run(podman + ["container", "inspect", "--format", "{{.State.Status}}", name])
        if r.returncode != 0 or r.stdout.strip() != "running":
            bad.append(f"database {unit} is not running")
            continue
        if not health:
            r = _run(podman + ["exec", name, "pg_isready", "-q"])
            if r.returncode != 0:
                bad.append(f"database {unit} does not accept connections (pg_isready)")
        elif run_health:
            if _run(podman + ["healthcheck", "run", name]).returncode != 0:
                bad.append(f"database {unit} fails its health check")
        else:
            r = _run(podman + ["container", "inspect", "--format", "{{.State.Health.Status}}", name])
            if r.stdout.strip() not in ("healthy", "starting"):
                bad.append(f"database {unit} health is '{r.stdout.strip() or 'unknown'}'")
    return bad


def mark_path() -> pathlib.Path:
    return state_dir() / "ready.json"


def mark_ok() -> bool:
    try:
        m = json.loads(mark_path().read_text())
    except (OSError, ValueError):
        return False
    return m.get("boot_id") == boot_id()


# ----------------------------------------------------------------------------------------- diagnostic pass --
def _pass_path(unit: str) -> pathlib.Path:
    if not re.fullmatch(r"[A-Za-z0-9@._-]+", unit):
        raise SystemExit(f"{TAG} not a unit name: {unit!r}")
    return state_dir() / "diag" / f"{unit}.json"


def diag_pass(unit: str) -> dict | None:
    try:
        d = json.loads(_pass_path(unit).read_text())
    except (OSError, ValueError):
        return None
    if d.get("unit") != unit or d.get("boot_id") != boot_id() or float(d.get("expires", 0)) <= time.time():
        return None
    return d


def _utc(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(t))


def cmd_diag(args: list[str]) -> int:
    if args[:1] == ["--list"]:
        d = state_dir() / "diag"
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            p = diag_pass(f.stem)
            print(f"{TAG} pass {f.stem}: " + (f"until {_utc(p['expires'])}" if p else "expired or for another boot"))
        return 0
    if args[:1] == ["--clear"] and len(args) == 2:
        _pass_path(args[1]).unlink(missing_ok=True)
        print(f"{TAG} diagnostic pass for {args[1]} cleared")
        return 0
    if not args or args[0].startswith("-"):
        print("usage: stack-ready.py diag UNIT [--minutes N] | diag --clear UNIT | diag --list", file=sys.stderr)
        return 2
    unit, minutes = args[0], 60
    if args[1:2] == ["--minutes"] and len(args) == 3 and args[2].isdigit():
        minutes = int(args[2])
    elif len(args) != 1:
        print("usage: stack-ready.py diag UNIT [--minutes N]", file=sys.stderr)
        return 2
    if not 1 <= minutes <= 1440:
        print(f"{TAG} --minutes must be 1..1440", file=sys.stderr)
        return 2
    now = time.time()
    p = _pass_path(unit)
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    p.write_text(json.dumps({"unit": unit, "boot_id": boot_id(), "set_at": now, "expires": now + 60 * minutes,
                             "uid": os.getuid()}))
    print(f"{TAG} DIAGNOSTIC PASS for {unit} until {_utc(now + 60 * minutes)}: its start skips every check")
    return 0


# ---------------------------------------------------------------------------------------------- alerting --
def alert_once(unit: str, reason: str) -> None:
    """One ops-health alert per boot and reason class (the journal names every refused unit)."""
    key = re.sub(r"[^a-z]+", "-", reason.split("(")[0].lower()).strip("-")[:60] or "refused"
    flag = state_dir() / "alerted" / f"{boot_id()}-{key}"
    if flag.exists():
        return
    flag.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flag.touch()
    notify = _cmd("STACK_READY_NOTIFY", str(REPO / "scripts/unit-failure-notify.sh"))
    _run(notify + [unit, f"Start of {unit} refused: {reason}. Nothing starts before every database is ready and "
                         f"the boot safeties are green. Other units refused for the same reason this boot are named "
                         f"in the journal only (journalctl --user -g 'stack-ready: REFUSED')."], timeout=20)


def _wait(check, limit_s: int, sample_s: int = 10) -> list[str]:
    t0 = time.monotonic()
    while True:
        bad = check()
        if not bad or time.monotonic() - t0 >= limit_s:
            return bad
        time.sleep(sample_s)


# --------------------------------------------------------------------------------------------- commands --
def cmd_gate(unit: str) -> int:
    p = diag_pass(unit)
    if p:
        print(f"{TAG} DIAGNOSTIC PASS for {unit} (set {_utc(p['set_at'])}, until {_utc(p['expires'])}): "
              f"checks skipped")
        return 0
    limit = _env_int("STACK_READY_GATE_WAIT_S", 1800)
    sample = _env_int("STACK_READY_SAMPLE_S", 10)
    if unit in DATABASES or unit in (OFFICE_DB, ES_DB):
        bad = _wait(lambda: safeties(check_manifest=False), limit, sample)
    else:
        def check() -> list[str]:
            b = []
            if not mark_ok():
                b.append("the stack-ready mark for this boot does not exist yet (the databases are not all ready)")
            if _p(HOLD).exists():
                b.append("an uncommanded-reboot hold exists")
            return b or db_state(required_databases(), run_health=False)
        bad = _wait(check, limit, sample)
    if not bad:
        print(f"{TAG} {unit}: databases ready and boot safeties green")
        return 0
    print(f"{TAG} REFUSED start of {unit}: {'; '.join(bad)}. For a diagnostic run: "
          f"scripts/stack-ready.py diag {unit}", file=sys.stderr)
    alert_once(unit, bad[0])
    return 1


def cmd_mark() -> int:
    bad = _wait(safeties, _env_int("STACK_READY_HOLD_WAIT_S", 14400), _env_int("STACK_READY_SAMPLE_S", 15))
    dbs = required_databases()
    if not bad:
        bad = _wait(lambda: db_state(dbs, run_health=True), _env_int("STACK_READY_DB_WAIT_S", 600),
                    _env_int("STACK_READY_SAMPLE_S", 5))
    if bad:
        print(f"{TAG} NOT READY: {'; '.join(bad)}. No other unit starts.", file=sys.stderr)
        alert_once("corporatetraveldc-stack-boot-stagger", bad[0])
        return 1
    d = state_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = mark_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({"boot_id": boot_id(), "at": time.time(), "databases": sorted(dbs)}))
    os.replace(tmp, mark_path())
    print(f"{TAG} READY: {', '.join(sorted(dbs))} healthy, boot safeties green; mark written for this boot")
    return 0


def cmd_wait_safeties() -> int:
    bad = _wait(safeties, _env_int("STACK_READY_HOLD_WAIT_S", 14400), _env_int("STACK_READY_SAMPLE_S", 15))
    if bad:
        print(f"{TAG} HELD: {'; '.join(bad)}. Nothing starts.", file=sys.stderr)
        alert_once("corporatetraveldc-stack-boot-stagger", bad[0])
        return 1
    print(f"{TAG} boot safeties green")
    return 0


def cmd_status(check_manifest: bool = True) -> int:
    s = safeties(check_manifest=check_manifest)
    print(f"{TAG} safeties: " + ("green" if not s else "NOT green: " + "; ".join(s)))
    dbs = required_databases()
    b = db_state(dbs, run_health=False)
    print(f"{TAG} databases ({', '.join(sorted(dbs))}): " + ("ready" if not b else "; ".join(b)))
    print(f"{TAG} mark for this boot: " + ("present" if mark_ok() else "ABSENT"))
    print(f"{TAG} office enabled: {'yes' if office_enabled() else 'no'}; late members: "
          f"{' '.join(late_members()) or '(none)'}")
    return cmd_diag(["--list"])


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == "gate" and len(rest) == 1:
        return cmd_gate(rest[0])
    if cmd == "mark" and not rest:
        return cmd_mark()
    if cmd == "wait-safeties" and not rest:
        return cmd_wait_safeties()
    if cmd == "members" and rest == ["--dbs"]:
        print("\n".join(required_databases()))
        return 0
    if cmd == "members" and rest == ["--late"]:
        print("\n".join(late_members()))
        return 0
    if cmd == "diag":
        return cmd_diag(rest)
    if cmd == "status" and rest in ([], ["--no-manifest"]):
        return cmd_status(check_manifest=not rest)
    print(f"{TAG} unknown command: {' '.join(argv)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
