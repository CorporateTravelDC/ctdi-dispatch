#!/usr/bin/env python3
"""config/dnf-host/ctdc-dnf-host.py -- host package maintenance (operator 2026-12-06; docs/DNF_HOST.md).
Installed by config/dnf-host/apply.sh as /usr/local/libexec/ctdc/ctdc-dnf-host.py and run by root timers; root never
runs it from the checkout.

  check      (every 6 h)  download pending updates (dnf5 automatic, no install); record how many are pending and how
                          many are security updates; security updates waiting more than 24 h -> p4, once a day
  hold       (ExecCondition of apply) exit 0 = go; exit 1 = skip this run, because a relay, rollout or stack refresh
                          is running, the thermal guard is in lockdown, or load1 is at or above the baseline gate
  apply      (daily)      install updates (dnf5 automatic); success is recorded; failure -> p4
  maintain   (daily)      - no successful apply for 6 days -> run apply now (only an active rollout or relay still
                            holds it) and say so (p4)
                          - kernel retention: keep the newest generic kernel (the rescue kernel) and remove older
                            generic ones; the Pi 5 builds are kept to two by installonly_limit=2; never the running one
                          - a reboot is needed (dnf needs-restarting) -> p3, once per boot and kernel; never reboots
  status     print the state

Test seams: DNF_HOST_STATE, DNF_HOST_NOW, DNF_HOST_DRYRUN=1 (print commands instead of running them),
DNF_HOST_NTFY_LOG, DNF_HOST_LOADAVG, DNF_HOST_GUARD_STATE, DNF_HOST_BASELINE, DNF_HOST_PROCS (newline list of command
lines to test the hold against), DNF_HOST_RPM_GENERIC (space-separated generic kernel versions), DNF_HOST_RUNNING.
ASCII output only.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

STATE = Path(os.environ.get("DNF_HOST_STATE", "/var/lib/corporatetraveldc/dnf-host.json"))
GUARD_STATE = Path(os.environ.get("DNF_HOST_GUARD_STATE", "/var/lib/corporatetraveldc/thermal_ingest_guard_state.json"))
BASELINE = Path(os.environ.get("DNF_HOST_BASELINE", "/var/lib/corporatetraveldc/load-baseline.json"))
LOADAVG = Path(os.environ.get("DNF_HOST_LOADAVG", "/proc/loadavg"))
ENV_FILE = Path("/etc/corporatetraveldc/dispatch.env")
SECRETS_FILE = Path("/etc/corporatetraveldc/dispatch-secrets.env")
DAY = 86400
FORCE_AFTER_S = 6 * DAY
BUSY = re.compile(r"serialized-rollout|stack-refresh|/srv/ctdc-ea/(warm|relay-[a-z0-9-]+\.sh)\b|relay-all")


def now() -> float:
    v = os.environ.get("DNF_HOST_NOW")
    return float(v) if v else time.time()


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".json.new")
    tmp.write_text(json.dumps(st, indent=2, sort_keys=True) + "\n")
    tmp.chmod(0o644)
    tmp.replace(STATE)


def run(cmd: list[str], timeout: int = 3600) -> tuple[int, str]:
    if os.environ.get("DNF_HOST_DRYRUN") == "1":
        print("DRYRUN: " + " ".join(cmd))
        return 0, ""
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    return r.returncode, r.stdout + r.stderr


# --- hold -----------------------------------------------------------------------------------------
def busy_reason(rollout_only: bool = False) -> str | None:
    procs = os.environ.get("DNF_HOST_PROCS")
    if procs is None:
        try:
            procs = subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            procs = ""
    for line in procs.splitlines():
        if BUSY.search(line):
            return "a relay, rollout or stack refresh is running"
    if rollout_only:
        return None
    try:
        if int(json.loads(GUARD_STATE.read_text()).get("tier") or 0) >= 2:
            return "the thermal guard is in lockdown"
    except (OSError, ValueError):
        pass
    load1 = float(LOADAVG.read_text().split()[0])
    gate = 24.0
    try:
        b = json.loads(BASELINE.read_text())
        if b.get("median_24h") is not None and now() - float(b.get("updated_at", 0)) <= 7200 and int(b.get("count", 0)) >= 12:
            gate = min(34.0, max(24.0, float(b["median_24h"]) + 6))
    except (OSError, ValueError, TypeError):
        pass
    if load1 >= gate:
        return f"load1 {load1:.1f} >= gate {gate:.1f}"
    return None


# --- kernel retention ------------------------------------------------------------------------------
def generic_kernels() -> list[str]:
    v = os.environ.get("DNF_HOST_RPM_GENERIC")
    if v is not None:
        return v.split()
    r = subprocess.run(["rpm", "-q", "--qf", "%{VERSION}-%{RELEASE}\n", "kernel-core"],
                       capture_output=True, text=True, timeout=60)
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip() and "not installed" not in ln]


def _vkey(v: str) -> list:
    return [int(x) if x.isdigit() else x for x in re.split(r"[.\-]", v)]


def rescue_trim_plan(versions: list[str], running: str) -> list[str]:
    """Generic (rescue) kernel versions to remove: everything but the newest, never the running one."""
    keep = max(versions, key=_vkey) if versions else None
    return [v for v in versions if v != keep and not running.startswith(v)]


# --- alerts ---------------------------------------------------------------------------------------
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
    del sent[:-100]
    sink = os.environ.get("DNF_HOST_NTFY_LOG")
    if sink:
        with open(sink, "a") as fh:
            fh.write(json.dumps({"key": key, "title": title, "priority": priority, "msg": msg}) + "\n")
        return
    base = read_env_var("NTFY_BASE_URL", ENV_FILE) or "http://127.0.0.1:2586"
    topic = read_env_var("NTFY_OPS_TOPIC", ENV_FILE) or "ops-health"
    token = read_env_var("NTFY_TOKEN", SECRETS_FILE).split(":", 1)[0]
    req = urllib.request.Request(f"{base}/{topic}", data=msg.encode(), method="POST",
                                 headers={"Title": title, "Priority": str(priority), "Tags": "package"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        urllib.request.urlopen(req, timeout=5).close()  # noqa: S310 (operator's own ntfy)
    except (urllib.error.URLError, OSError):
        print(f"dnf-host: ntfy send failed (token_set={'yes' if token else 'no'})")


def today() -> str:
    return dt.datetime.fromtimestamp(now(), dt.timezone.utc).strftime("%Y-%m-%d")


# --- modes ----------------------------------------------------------------------------------------
def count_pending(extra: list[str]) -> int:
    rc, out = run(["dnf", "check-upgrade", "-q", *extra], timeout=1800)
    if rc not in (0, 100):
        return -1
    return sum(1 for ln in out.splitlines() if re.match(r"^\S+\.\S+\s+\S+\s+\S+", ln))


def do_check(st: dict) -> int:
    rc, _ = run(["dnf5", "automatic", "--downloadupdates", "--no-installupdates"])
    pending, security = count_pending([]), count_pending(["--security"])
    t = now()
    st.update({"checked_at": t, "pending": pending, "security_pending": security, "download_rc": rc})
    if security > 0:
        st.setdefault("security_since", t)
        if t - st["security_since"] > DAY:
            alert(st, f"security-waiting:{today()}", "Host: security updates waiting",
                  f"{security} security update(s) waiting more than 24 h. The daily apply is being held or failing; "
                  "see /var/lib/corporatetraveldc/dnf-host.json.", 4)
    else:
        st.pop("security_since", None)
    print(f"dnf-host check: {pending} pending, {security} security (download rc {rc})")
    return 0


def do_apply(st: dict, forced: bool = False) -> int:
    rc, out = run(["dnf5", "automatic", "--downloadupdates", "--installupdates"])
    t = now()
    st["last_apply_at"], st["last_apply_rc"] = t, rc
    if rc == 0:
        st["last_apply_ok"] = t
        print(f"dnf-host apply: OK{' (forced by the 6-day watchdog)' if forced else ''}")
        return 0
    alert(st, f"apply-failed:{today()}", "Host: package updates FAILED to apply",
          f"dnf5 automatic exited {rc}. " + " ".join(out.strip().splitlines()[-3:])[:300], 4)
    print(f"dnf-host apply: FAILED (rc {rc})")
    return 1


def do_maintain(st: dict) -> int:
    t = now()
    last = st.get("last_apply_ok")
    if last is None or t - float(last) > FORCE_AFTER_S:
        why = busy_reason(rollout_only=True)
        if why:
            print(f"dnf-host maintain: apply overdue but {why}; next run")
        else:
            alert(st, f"forced-apply:{today()}", "Host: no package update in 6 days; applying now",
                  "The daily apply was held or failed for 6 days, so the watchdog is applying updates now "
                  "(only an active relay or rollout can hold it).", 4)
            do_apply(st, forced=True)
    running = os.environ.get("DNF_HOST_RUNNING") or os.uname().release
    plan = rescue_trim_plan(generic_kernels(), running)
    if plan:
        pkgs = [f"{n}-{v}" for v in plan for n in ("kernel", "kernel-core", "kernel-modules")]
        rc, _ = run(["dnf", "remove", "-y", *pkgs], timeout=1800)
        print(f"dnf-host maintain: rescue kernel trimmed to the newest (removed {', '.join(plan)}; rc {rc})")
    rc, out = run(["dnf", "needs-restarting"], timeout=600)
    if rc == 1:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip() if Path("/proc/sys/kernel/random/boot_id").exists() else "?"
        alert(st, f"reboot-needed:{boot_id}", "Host: reboot needed for updates",
              "Updated core packages (kernel or system libraries) take effect after a reboot. Nothing reboots on its "
              "own: choose a quiet time (see docs/DNF_HOST.md).", 3)
    return 0


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else "status"
    st = load_state()
    if cmd == "status":
        print(json.dumps({k: v for k, v in st.items() if k != "alerts_sent"}, indent=2, sort_keys=True))
        return 0
    if cmd == "hold":
        why = busy_reason()
        if why:
            print(f"dnf-host: apply skipped: {why}")
            return 1
        return 0
    if cmd not in ("check", "apply", "maintain"):
        print("usage: ctdc-dnf-host.py check | hold | apply | maintain | status", file=sys.stderr)
        return 2
    rc = {"check": do_check, "apply": do_apply, "maintain": do_maintain}[cmd](st)
    save_state(st)
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv))
