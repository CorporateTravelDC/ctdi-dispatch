#!/usr/bin/env python3
"""scripts/box-timer-registry.py -- the box's scheduled-task registry, built from LIVE state, stamped like the LADD
master, with a guard that holds an implausible change (operator 2026-12-23).

    python3 scripts/box-timer-registry.py run            # snapshot, diff, guard, file (the daily timer runs this)
    python3 scripts/box-timer-registry.py show           # print the current table; writes nothing
    python3 scripts/box-timer-registry.py confirm SHA8   # the operator files a held version (after reading it)

WHY. The registry rule (2026-12-07) asked every account to list its recurring tasks by hand, the same day. The box's
own list drifted: timers were added in relays and listed later, or never. A list copied from the repo would be wrong
too, because the repo holds units that are not enabled. So the registry now comes from what systemd says is
scheduled: `systemctl --user list-timers` (the operator's units, the website and blog units included) and
`systemctl list-timers` (system timers, readable without root).

STAMPING (as the LADD look-aside master): each version is a canonical table, one row per timer. Its sha256, a
sequence number and the previous version's sha256 go in a hash-chained ledger
(~/.local/state/ctdc/timer-registry/ledger.jsonl), with the rows added, removed and changed. An unchanged table files
nothing (rerun-safe).

GUARD. A version is HELD, not filed, when the change is implausible for one day:
  - more than max(3, 10%) of the rows removed, or more than max(5, 25%) changed; or
  - a removed timer drives a heavy-job member or a safety unit (guard, sentinel, watchdog, tripwire, backup,
    integrity, liveness, lockdown, health, canary, dead-man).
A held version goes to pending/<sha8>.json, and a push and an email say so (quiet windows respected). Read it, then
`confirm SHA8` files it. Nothing is filed by the guard on its own.

FILING. A filed version is written as markdown to /srv/ctdc-handoff/box-timer-registry-from-dispatch/, which the
handoff mirror copies into the vault (Series/handoff/from-box/<date>/). No unattended box identity may write the
scheduled-task-registry contribution folder itself: contributions are signed by an agent's own key, and the dispatch
service identity has no contribute route. The mirror is the box's existing unattended path into the vault.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
STATE = Path(os.environ.get("TIMER_REGISTRY_STATE", str(Path.home() / ".local/state/ctdc/timer-registry")))
DROP = Path(os.environ.get("TIMER_REGISTRY_DROP", "/srv/ctdc-handoff/box-timer-registry-from-dispatch"))
ET = ZoneInfo("America/New_York")
SAFETY_RE = re.compile(r"guard|sentinel|watchdog|tripwire|backup|integrity|liveness|lockdown|health|canary|dead-?man",
                       re.I)
FIELDS = ("scope", "unit", "activates", "calendar", "description", "heavy", "model")
# 2026-12-27: Podman makes one TRANSIENT timer per running container with a healthcheck, named by the container id
# (libpod-healthcheck-<64 hex>-<hex>.timer; older Podman: <64 hex>[-<hex>].timer). Every container recreate (each
# rollout) removes one and adds another, and "health" in the name made each removal a safety-unit HOLD (rgeobudget's
# 15:10Z poller rollout). They are folded into one row per scope that carries their count: a count change files as a
# change, and the loss of every healthcheck timer still removes a "health" row and holds.
TRANSIENT_HC_RE = re.compile(r"^(libpod-healthcheck-)?[0-9a-f]{64}(-[0-9a-f]+)?\.timer$")
HC_UNIT = "libpod-healthcheck-*.timer"


def fold_transient(rows: list[dict]) -> list[dict]:
    """Replace the per-container healthcheck timers with one counted row per scope."""
    out, count = [], {}
    for r in rows:
        if TRANSIENT_HC_RE.match(r["unit"]):
            count[r["scope"]] = count.get(r["scope"], 0) + 1
        else:
            out.append(r)
    for scope, n in sorted(count.items()):
        out.append({"scope": scope, "unit": HC_UNIT, "activates": "libpod-healthcheck-*.service",
                    "calendar": f"{n} transient per-container timer(s)",
                    "description": "Podman container healthchecks (one transient timer per running container)",
                    "heavy": "", "model": "", "next_utc": "", "next_et": ""})
    return out


# ── pure parts (tested) ────────────────────────────────────────────────────────────────────────────────────────
def canonical(rows: list[dict]) -> str:
    rows = sorted(rows, key=lambda r: (r["scope"], r["unit"]))
    return json.dumps([{k: r.get(k, "") for k in FIELDS} for r in rows], sort_keys=True, ensure_ascii=False)


def sha(rows: list[dict]) -> str:
    return hashlib.sha256(canonical(rows).encode("utf-8")).hexdigest()


def diff(old: list[dict], new: list[dict]) -> dict:
    key = lambda r: (r["scope"], r["unit"])  # noqa: E731
    o = {key(r): r for r in old}
    n = {key(r): r for r in new}
    added = sorted(k[1] for k in n.keys() - o.keys())
    removed = sorted(k[1] for k in o.keys() - n.keys())
    changed = sorted(k[1] for k in n.keys() & o.keys()
                     if any(n[k].get(f, "") != o[k].get(f, "") for f in ("activates", "calendar", "description")))
    return {"added": added, "removed": removed, "changed": changed}


def guard(old: list[dict], new: list[dict], heavy_members: set[str]) -> list[str]:
    """Reasons to HOLD the new version (empty = file it). The first version (no old) is never held."""
    if not old:
        return []
    d = diff(old, new)
    n = len([r for r in old if not TRANSIENT_HC_RE.match(r["unit"])])
    removed = [u for u in d["removed"] if not TRANSIENT_HC_RE.match(u)]
    why = []
    if len(removed) > max(3, int(0.10 * n)):
        why.append(f"{len(removed)} of {n} timers removed in one run")
    if len(d["changed"]) > max(5, int(0.25 * n)):
        why.append(f"{len(d['changed'])} of {n} timers changed in one run")
    old_by_unit = {r["unit"]: r for r in old}
    for u in removed:   # per-container healthcheck timers from a version filed before the fold are left out (2026-12-27)
        act = old_by_unit[u].get("activates", "")
        if act in heavy_members:
            why.append(f"{u} removed, and it drives heavy-job member {act}")
        elif SAFETY_RE.search(u) or SAFETY_RE.search(act):
            why.append(f"{u} removed, and it is a safety unit")
    return why


def ledger_row(prev: dict | None, rows: list[dict], d: dict, now: float, filed: bool, why: list[str]) -> dict:
    row = {"seq": (prev["seq"] + 1) if prev else 1, "at": datetime.fromtimestamp(now, timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"), "sha256": sha(rows), "prev": prev["sha256"] if prev else "", "rows": len(rows),
           "added": d["added"], "removed": d["removed"], "changed": d["changed"], "filed": filed, "held_for": why}
    body = json.dumps({k: row[k] for k in sorted(row)}, sort_keys=True)
    row["entry_hash"] = hashlib.sha256(((prev or {}).get("entry_hash", "") + body).encode()).hexdigest()
    return row


def next_et(usec: str) -> tuple[str, str]:
    try:
        t = int(usec) / 1e6
    except (TypeError, ValueError):
        return "", ""
    if t <= 0:
        return "", ""
    u = datetime.fromtimestamp(t, timezone.utc)
    return u.strftime("%Y-%m-%d %H:%MZ"), u.astimezone(ET).strftime("%Y-%m-%d %H:%M %Z")


def render(rows: list[dict], stamp: dict) -> str:
    out = ["---", f"title: Box timer registry, seq {stamp['seq']} ({stamp['at'][:10]})",
           "author: box (scripts/box-timer-registry.py, from live systemd state)",
           f"sha256: {stamp['sha256']}", f"prev_sha256: {stamp['prev'] or '(first)'}", "---", "",
           f"# Box timer registry, seq {stamp['seq']}", "",
           f"Built {stamp['at']} from `systemctl --user list-timers` and `systemctl list-timers`, never from repo files.",
           f"{stamp['rows']} timers. Changes since the previous version: {len(stamp['added'])} added, "
           f"{len(stamp['removed'])} removed, {len(stamp['changed'])} changed.", ""]
    for label in ("added", "removed", "changed"):
        if stamp[label]:
            out.append(f"- {label}: " + ", ".join(f"`{u}`" for u in stamp[label]))
    out += ["", "| Scope | Timer | Schedule | Next run (UTC) | Next run (ET) | Runs | What it does | Heavy slot | Model |",
            "|---|---|---|---|---|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: (r["scope"], r["unit"])):
        cells = [r["scope"], f"`{r['unit']}`", r["calendar"] or "-", r.get("next_utc", "") or "-",
                 r.get("next_et", "") or "-", f"`{r['activates']}`", r["description"].replace("|", "/") or "-",
                 r["heavy"] or "no", r["model"] or "no"]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out) + "\n"


# ── live state ─────────────────────────────────────────────────────────────────────────────────────────────────
def _sc(scope: str, *args: str) -> str:
    cmd = ["systemctl"] + (["--user"] if scope == "user" else []) + list(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout


def _show(scope: str, units: list[str], props: str) -> dict[str, dict]:
    out = {}
    for i in range(0, len(units), 60):
        txt = _sc(scope, "show", "-p", props, *units[i:i + 60])
        for block in txt.split("\n\n"):
            kv = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if kv.get("Id"):
                out[kv["Id"]] = kv
    return out


def heavy_members() -> tuple[set[str], dict[str, str]]:
    try:
        p = json.loads((ROOT / "config/heavy-job-policy.json").read_text())
    except (OSError, ValueError):
        return set(), {}
    mem = p.get("members") or {}
    if isinstance(mem, list):
        return set(mem), {}
    return set(mem), {m: (spec or {}).get("tier", "yes") for m, spec in mem.items()}


def snapshot() -> list[dict]:
    members, tiers = heavy_members()
    rows = []
    for scope in ("user", "system"):
        try:
            data = json.loads(_sc(scope, "list-timers", "--all", "--output=json", "--no-pager") or "[]")
        except ValueError:
            data = []
        nexts = {t["unit"]: t.get("next") for t in data if t.get("unit")}
        units = sorted({t["unit"] for t in data if t.get("unit", "").endswith(".timer")})
        if not units:
            continue
        tinfo = _show(scope, units, "Id,Unit,TimersCalendar,TimersMonotonic")
        svcs = sorted({tinfo.get(u, {}).get("Unit", "") for u in units} - {""})
        sinfo = _show(scope, svcs, "Id,Description") if svcs else {}
        for u in units:
            ti = tinfo.get(u, {})
            act = ti.get("Unit", "")
            cal = "; ".join(re.findall(r"OnCalendar=([^;]+?)\s*;", ti.get("TimersCalendar", "")))
            mono = "; ".join(f"{a}={b}" for a, b in re.findall(r"\{ (On\w+Sec)=([^ ;]+)", ti.get("TimersMonotonic", "")))
            desc = sinfo.get(act, {}).get("Description", "")
            nu, ne = next_et(nexts.get(u) or "")
            heavy = tiers.get(act) or ("yes" if act in members else "")
            model = "likely" if re.search(r"\bllama|model\b|\bLLM\b", desc, re.I) else ""
            rows.append({"scope": scope, "unit": u, "activates": act, "calendar": cal or mono,
                         "description": desc[:240], "heavy": heavy, "model": model, "next_utc": nu, "next_et": ne})
    return fold_transient(rows)


def _ledger() -> list[dict]:
    p = STATE / "ledger.jsonl"
    try:
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    except OSError:
        return []


def _last_filed() -> tuple[dict | None, list[dict]]:
    filed = [r for r in _ledger() if r.get("filed")]
    if not filed:
        return None, []
    try:
        rows = json.loads((STATE / "versions" / f"{filed[-1]['sha256']}.json").read_text())
    except (OSError, ValueError):
        rows = []
    return filed[-1], rows


def _append_ledger(row: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "ledger.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def _file(rows: list[dict], row: dict) -> Path:
    (STATE / "versions").mkdir(parents=True, exist_ok=True)
    (STATE / "versions" / f"{row['sha256']}.json").write_text(json.dumps(rows, sort_keys=True))
    (STATE / "current.json").write_text(json.dumps(rows, sort_keys=True))
    DROP.mkdir(parents=True, exist_ok=True)
    md = DROP / f"box-timer-registry-{row['at'][:10].replace('-', '')}-seq{row['seq']:04d}.md"
    md.write_text(render(rows, row), encoding="utf-8")
    (DROP / "CURRENT.md").write_text(render(rows, row), encoding="utf-8")
    return md


def cmd_run(now: float | None = None) -> int:
    now = time.time() if now is None else now
    rows = snapshot()
    if not rows:
        print("!! systemd listed no timers; nothing filed (refusing to file an empty registry)")
        return 1
    prev, old = _last_filed()
    if prev and prev["sha256"] == sha(rows):
        print(f"registry unchanged (seq {prev['seq']}, {len(rows)} timers); nothing filed")
        return 0
    members, _ = heavy_members()
    why = guard(old, rows, members)
    d = diff(old, rows)
    any_prev = (_ledger() or [None])[-1]
    row = ledger_row(any_prev, rows, d, now, filed=not why, why=why)
    from common import reconcile_alert as ra
    if why:
        (STATE / "pending").mkdir(parents=True, exist_ok=True)
        (STATE / "pending" / f"{row['sha256'][:8]}.json").write_text(json.dumps({"row": row, "rows": rows}))
        _append_ledger(row)
        msg = (f"Timer registry change HELD ({'; '.join(why)}). Read: box-timer-registry.py show; "
               f"file: box-timer-registry.py confirm {row['sha256'][:8]}")
        ra.alert(f"timer-registry:{row['sha256'][:8]}", "Timer registry change held", msg, now=now, priority=4,
                 kind="timer_registry_held")
        print(msg)
        return 0
    _append_ledger(row)
    md = _file(rows, row)
    print(f"filed seq {row['seq']} ({len(rows)} timers; +{len(d['added'])} -{len(d['removed'])} ~{len(d['changed'])}) "
          f"sha256 {row['sha256'][:12]} -> {md}")
    return 0


def cmd_confirm(sha8: str, now: float | None = None) -> int:
    now = time.time() if now is None else now
    p = STATE / "pending" / f"{sha8}.json"
    if not re.fullmatch(r"[0-9a-f]{8}", sha8) or not p.exists():
        print(f"!! no held version {sha8}")
        return 1
    held = json.loads(p.read_text())
    rows = held["rows"]
    prev, old = _last_filed()
    any_prev = (_ledger() or [None])[-1]
    row = ledger_row(any_prev, rows, diff(old, rows), now, filed=True, why=[f"confirmed by the operator ({sha8})"])
    _append_ledger(row)
    md = _file(rows, row)
    p.unlink()
    from common import reconcile_alert as ra
    ra.resolve(f"timer-registry:{sha8}", f"Held timer registry {sha8} confirmed and filed as seq {row['seq']}.", now=now)
    print(f"confirmed {sha8}: filed seq {row['seq']} -> {md}")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run"); sub.add_parser("show")
    c = sub.add_parser("confirm"); c.add_argument("sha8")
    a = ap.parse_args(argv)
    if a.cmd == "run":
        return cmd_run()
    if a.cmd == "confirm":
        return cmd_confirm(a.sha8)
    rows = snapshot()
    print(render(rows, {"seq": 0, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "sha256": sha(rows),
                        "prev": "", "rows": len(rows), "added": [], "removed": [], "changed": []}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
