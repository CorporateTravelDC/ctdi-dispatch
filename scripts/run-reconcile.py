#!/usr/bin/env python3
"""scripts/run-reconcile.py -- the end-of-run reconcile for every scheduled task (operator 2026-12-23).

    run-reconcile.py hook UNIT     ExecStopPost of every user service (.config/systemd/user/service.d/90-run-reconcile.conf)
    run-reconcile.py check UNIT    the same checks, printed, no alert (for a person)
    run-reconcile.py cloud         the cloud-lane check alone, printed, no alert

WHY. A scheduled task can "succeed" and still leave the system wrong: its timer stopped and never restarted, a master
it feeds left behind, an output it should write not written, a cloud lane that stopped filing. Each run now checks its
own declarations at the end, so a mismatch is known within one run, not two months later.

THE HOOK must be cheap and must never fail the unit it rides on: the drop-in calls it with a leading "-" (systemd
ignores its exit code) under `nice -n 19`; it exits at once for a service no timer drives; it uses no model and no
network (the vault lag comes from the master sentinel's state file); a 20 s alarm stops it; every error is swallowed.

Checks for a timer-driven service UNIT (declarations: config/run-manifest.json, seeded from the registry and
config/vault-masters.json; every unit gets the default checks):
  1. its own timer and every timer in `depends_on` is active (inactive for more than 3 h is a mismatch, so a relay's
     short heavy-job pause does not page; a pause that outlives 3 h does);
  2. every path in `writes` exists and was modified during this run (only when the run succeeded; a failed run is
     already paged by OnFailure);
  3. every master in `feeds` is current (no entry waiting more than 7 days, per the sentinel's last run).
When UNIT is the handoff mirror (it brings cloud contributions into research-intake/from-vault/), the cloud lanes are
checked too: each lane in Cowork's newest registry file that files to a vault task must have filed within its cadence
(daily 2 d, weekly 8 d, twice a month 17 d, monthly 33 d), and the masters it feeds must be current.
A mismatch sends a push and an email (common.reconcile_alert: one per mismatch per day, a resolved notice when it
clears, held through the 21:00-22:00 and 05:00-06:00 ET quiet windows, never dropped).
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
MANIFEST = ROOT / "config" / "run-manifest.json"
REGISTRY_CURRENT = Path(os.environ.get("TIMER_REGISTRY_STATE",
                                       str(Path.home() / ".local/state/ctdc/timer-registry"))) / "current.json"
SENTINEL_STATE = Path(os.environ.get("VAULT_MASTER_STATE",
                                     str(Path.home() / ".local/state/ctdc/vault-master-sentinel.json")))
FROM_VAULT = Path(os.environ.get("RECONCILE_FROM_VAULT", "/srv/ctdc-handoff/research-intake/from-vault"))
CLOUD_ACCOUNT = "ctdc-agent-anthropic-cowork"
INACTIVE_GRACE_S = 3 * 3600
STAMP_RE = re.compile(r"^(\d{8}T\d{6}Z)")


# ── pure parts (tested) ────────────────────────────────────────────────────────────────────────────────────────
def lane_interval_days(cadence_utc: str) -> float | None:
    c = cadence_utc.lower()
    if "1st and 15th" in c:
        return 17
    if re.search(r"\b\d{1,2}(st|nd|rd|th)\b", c):
        return 33
    if re.search(r"\b(mon|tue|wed|thu|fri|sat|sun)\b", c):
        return 8
    if "daily" in c or re.search(r"\bevery\b", c):
        return 2
    return None


def parse_lanes(registry_md: str) -> list[dict]:
    """Rows of a Cowork registry table: | # | Name | Cadence ET | Cadence UTC | Model | State | Files to |."""
    lanes = []
    for line in registry_md.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 7 or not cells[0].isdigit():
            continue
        name, cad_utc, state, files_to = cells[1], cells[3], cells[5].lower(), cells[6]
        if state != "enabled":
            continue
        tasks = re.findall(r"vault (?:contributions/)?([a-z0-9][a-z0-9-]+)", files_to)
        lanes.append({"name": name, "cadence_utc": cad_utc, "tasks": [t.rstrip("-/") for t in tasks],
                      "interval_days": lane_interval_days(cad_utc)})
    return lanes


def newest_stamp_age_days(names: list[str], now: float) -> float | None:
    from datetime import datetime, timezone
    stamps = sorted(m.group(1) for n in names if (m := STAMP_RE.match(n)))
    if not stamps:
        return None
    t = datetime.strptime(stamps[-1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()
    return (now - t) / 86400


def lane_mismatches(lanes: list[dict], files_by_task: dict[str, list[str]], lag: dict, now: float,
                    feeds: dict[str, list[str]]) -> list[tuple[str, str]]:
    """[(key, message)] for each lane that has not filed within its cadence, or whose fed master lags."""
    out = []
    for ln in lanes:
        iv = ln["interval_days"]
        for task in ln["tasks"]:
            if iv is not None:
                age = newest_stamp_age_days(files_by_task.get(task, []), now)
                if age is None or age > iv:
                    seen = "never" if age is None else f"{age:.1f} d ago"
                    out.append((f"cloud:{task}", f"Cloud lane '{ln['name']}' last filed {task} {seen}; its cadence "
                                                 f"({ln['cadence_utc']} UTC) allows {iv:g} d."))
            for master in feeds.get(task, []):
                if lag.get(master):
                    out.append((f"cloud:{task}:{master}", f"Cloud lane '{ln['name']}' feeds {master}, which has "
                                                          f"{lag[master]} entries waiting over 7 d to be promoted."))
    return out


def unit_mismatches(unit: str, decl: dict, state: dict) -> list[tuple[str, str]]:
    """state: {"timers": {timer: (active, inactive_since_s)}, "result": str, "start": epoch, "mtimes": {path: epoch|None},
    "lag": {master: n}}. Returns [(key, message)]."""
    out = []
    for t in [decl.get("timer")] + list(decl.get("depends_on", [])):
        if not t:
            continue
        active, since = state["timers"].get(t, (False, None))
        if not active and (since is None or since > INACTIVE_GRACE_S):
            out.append((f"{unit}:timer:{t}", f"{t} is not active"
                                             f"{'' if since is None else f' (for {since / 3600:.1f} h)'}; "
                                             f"{unit} will not run again until it is started."))
    if state.get("result") == "success":
        for p in decl.get("writes", []):
            m = state["mtimes"].get(p)
            if m is None:
                out.append((f"{unit}:writes:{p}", f"{unit} finished but {p} does not exist."))
            elif m + 5 < state["start"]:
                out.append((f"{unit}:writes:{p}", f"{unit} finished but did not update {p}."))
    for master in decl.get("feeds", []):
        if state["lag"].get(master):
            out.append((f"{unit}:feeds:{master}", f"{master} has {state['lag'][master]} entries waiting over 7 d; "
                                                  f"promote with: bash /srv/ctdc-ea/rmasters"))
    return out


# ── live state ─────────────────────────────────────────────────────────────────────────────────────────────────
def _manifest() -> dict:
    try:
        return json.loads(MANIFEST.read_text())
    except (OSError, ValueError):
        return {"units": {}}


def timer_services() -> dict[str, str]:
    """service -> timer, from the registry's current snapshot, else one list-timers call."""
    try:
        rows = json.loads(REGISTRY_CURRENT.read_text())
        return {r["activates"]: r["unit"] for r in rows if r.get("scope") == "user" and r.get("activates")}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        data = json.loads(subprocess.run(["systemctl", "--user", "list-timers", "--all", "--output=json", "--no-pager"],
                                         capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout)
        return {t["activates"]: t["unit"] for t in data if t.get("activates")}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def _show(units: list[str], props: str) -> dict[str, dict]:
    txt = subprocess.run(["systemctl", "--user", "show", "--timestamp=unix", "-p", props, *units],
                         capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL).stdout
    out = {}
    for block in txt.split("\n\n"):
        kv = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if kv.get("Id"):
            out[kv["Id"]] = kv
    return out


def _epoch(v: str) -> float | None:
    v = (v or "").strip()
    return float(v[1:]) if v.startswith("@") and v[1:].replace(".", "").isdigit() else None


def _lag() -> dict:
    try:
        return json.loads(SENTINEL_STATE.read_text()).get("lag", {})
    except (OSError, ValueError):
        return {}


def gather(unit: str, decl: dict, now: float) -> dict:
    timers = [t for t in [decl.get("timer")] + list(decl.get("depends_on", [])) if t]
    info = _show(timers + [unit], "Id,ActiveState,InactiveEnterTimestamp,ExecMainStartTimestamp")
    tstate = {}
    for t in timers:
        i = info.get(t, {})
        since = _epoch(i.get("InactiveEnterTimestamp", ""))
        tstate[t] = (i.get("ActiveState") == "active", None if since is None else now - since)
    start = _epoch(info.get(unit, {}).get("ExecMainStartTimestamp", "")) or now
    mtimes = {}
    for p in decl.get("writes", []):
        try:
            mtimes[p] = os.stat(p).st_mtime
        except OSError:
            mtimes[p] = None
    return {"timers": tstate, "result": os.environ.get("SERVICE_RESULT", "success"), "start": start,
            "mtimes": mtimes, "lag": _lag()}


def cloud_check(now: float) -> list[tuple[str, str]]:
    acct = FROM_VAULT / CLOUD_ACCOUNT
    reg = sorted((acct / "scheduled-task-registry").glob("*.md")) if (acct / "scheduled-task-registry").is_dir() else []
    if not reg:
        return []
    lanes = parse_lanes(reg[-1].read_text(encoding="utf-8", errors="replace"))
    files = {}
    for ln in lanes:
        for t in ln["tasks"]:
            d = acct / t
            files[t] = [p.name for p in d.iterdir()] if d.is_dir() else []
    feeds = {}
    try:
        for m in json.loads((ROOT / "config/vault-masters.json").read_text())["masters"]:
            feeds.setdefault(m["contributions"].rstrip("/").rsplit("/", 1)[-1], []).append(m["name"])
    except (OSError, ValueError, KeyError):
        pass
    return lane_mismatches(lanes, files, _lag(), now, feeds)


def reconcile(unit: str, alert: bool) -> list[tuple[str, str]]:
    now = time.time()
    svc_timer = timer_services()
    found: list[tuple[str, str]] = []
    checked: list[str] = []
    man = _manifest()
    if unit in svc_timer:
        decl = {"timer": svc_timer[unit], **man.get("default", {}), **man.get("units", {}).get(unit, {})}
        found += unit_mismatches(unit, decl, gather(unit, decl, now))
        checked.append(unit)
    if man.get("units", {}).get(unit, {}).get("cloud_lanes"):
        found += cloud_check(now)
        checked.append("cloud")
    if not alert:
        return found
    from common import reconcile_alert as ra
    ra.flush(now)
    st = json.loads(ra._state_path().read_text()) if ra._state_path().exists() else {}
    open_keys = {k for k in st.get("open", {}) if any(k.startswith(f"{c}:") for c in checked)}
    bad = {k for k, _ in found}
    for k, msg in found:
        ra.alert(k, f"Reconcile: {unit.removeprefix('corporatetraveldc-').removesuffix('.service')}", msg, now=now)
    for k in open_keys - bad:
        ra.resolve(k, now=now)
    return found


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "hook":
        signal.signal(signal.SIGALRM, lambda *_: os._exit(0))
        signal.alarm(20)
        try:
            reconcile(argv[1], alert=True)
        except Exception:  # noqa: BLE001 -- the hook never fails the unit it rides on
            pass
        finally:
            signal.alarm(0)
        return 0
    if len(argv) >= 2 and argv[0] == "check":
        for k, m in reconcile(argv[1], alert=False):
            print(f"MISMATCH {k}: {m}")
        return 0
    if argv and argv[0] == "cloud":
        rows = cloud_check(time.time())
        for k, m in rows:
            print(f"MISMATCH {k}: {m}")
        print(f"{len(rows)} cloud-lane mismatch(es)")
        return 0
    print(__doc__.split("\n\n")[0])
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
