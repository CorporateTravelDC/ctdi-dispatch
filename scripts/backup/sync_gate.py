#!/usr/bin/env python3
"""scripts/backup/sync_gate.py -- the weekly signed gate on the off-box backup sync (2026-11-22, operator).

Operator: "Let's do the liveness and encrypted rclone": the Borg repository lives on the USB stick and syncs to
Proton, but the sync only runs while the operator has SIGNED a `backup-sync` approval within the last
GATE_DAYS (7). Same machinery as the liveness switch (scripts/team-liveness.sh, kind `liveness`): an
approval_requests row resolved `allowed` with a human SSH signature (scripts/approve.sh), looked up by
pattern and resolution time. A lapsed gate HOLDS the sync -- nothing on Proton is touched or deleted, and
the nightly Borg archive on the stick still runs -- and asks for a new signature (one pending request at
a time).

  sync_gate.py check   [--days N]          exit 0 + "ok <id> <resolved_at>" | exit 1 + "none"
  sync_gate.py request [--target T]        a new request unless one is already pending; prints the sign command
  sync_gate.py request --unattended        the same, then the held-sync push when due (12 h cadence, quiet windows)
  sync_gate.py headsup                     while open: one push about 24 h before a signature lapses (daytime ET)

2026-12-03 (operator): the AUTOMATED sync (the nightly run and the hourly catch-up) needs all three of
  1. liveness: no lockdown (the compromise lockdown, its persistent marker, the device-access lockdown), the tailnet
     Running, an outbound HTTPS probe answering, and the operator's account not inert (team-liveness);
  2. a MANUAL allow within 30 days: a `backup-sync-manual` approval, signed at the start of a manual run
     (/srv/ctdc-ea/rss: the caches are dropped, you type ALLOW and the approver passphrase);
  3. a signed backup-sync approval within 7 days (the weekly one, or that manual one).
Anything missing, or a check that cannot be read: LOCAL ONLY -- the archive stays on the USB stick, the target is not
touched, nothing is deleted.

  sync_gate.py gate                        exit 0 + "ok week=<id> manual=<id>" | exit 1 + "held <code>: <why>"
  sync_gate.py request --manual            the manual (30-day) request, for the interactive signer
  sync_gate.py liveness                    the liveness part alone: exit 0 "ok" | exit 1 + one failure per line
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import time
from pathlib import Path

PATTERN = "backup-sync-week"
GATE_DAYS = 7
MANUAL_PATTERN = "backup-sync-manual"   # 2026-12-03: signed interactively, caches dropped, passphrase typed
MANUAL_DAYS = 30
# 2026-12-23 (operator): the push repeats every 12 h while the sync is held (was: once a day), at priority 4, and 5 once
# held for more than 24 h; a push that falls due in a quiet window (21:00-22:00 or 05:00-06:00 America/New_York, local
# time, so DST moves it) is held and sent by the first run after the window; a heads-up goes about 24 h before a
# signature lapses, at a daytime ET hour. The request itself never expires (governance.NO_EXPIRY_KINDS).
# Why: on 12-21 and 12-22 the 4 h request lapsed overnight twice, the run re-asked once a day at most, and the push
# went out unregistered at p4 on ops-health, so the sync stayed held for two days with nothing to sign.
PUSH_EVERY_S = 12 * 3600
ESCALATE_AFTER_S = 24 * 3600
HEADS_UP_BEFORE_S = 24 * 3600
QUIET_HOURS_ET = (21, 5)                # each window is one local hour: 21:00-22:00 and 05:00-06:00
DAYTIME_ET = range(8, 21)               # heads-up hours: 08:00-20:59 ET
ET = "America/New_York"
SIGN_CMD = "bash /srv/ctdc-ea/rss"
STATE_FILE = os.environ.get("SYNC_GATE_STATE",
                            str(Path.home() / ".local/state/ctdc/backup-sync-push.json"))
LOCKDOWN_MARKERS = ("/run/corporatetraveldc-lockdown-active",            # scripts/lockdown.sh
                    "/var/lib/ctdc-lockdown/lockdown-active",            # its persistent marker (boot guard)
                    "/var/lib/corporatetraveldc/device-access/lockdown.json")   # device-release-gate.py
INERT_DIR = "/var/lib/corporatetraveldc/team-liveness/inert"            # team-liveness.sh is_inert
NET_PROBES = os.environ.get("LIVENESS_NET_PROBES", "https://login.tailscale.com https://api.github.com").split()


def check(days: float = GATE_DAYS, now: float | None = None,
          patterns: tuple[str, ...] = (PATTERN, MANUAL_PATTERN)) -> dict | None:
    """The newest signed, allowed backup-sync approval (of `patterns`) resolved within `days`, else None.
    2026-12-03: a manual allow counts as this week's signature too."""
    from common import db, governance
    now = time.time() if now is None else now
    governance._ensure_approvals()
    with db.conn() as c:
        r = c.execute("SELECT id, resolved_at, resolved_by FROM approval_requests WHERE kind = 'backup-sync'"
                      " AND command_pattern IN (" + ",".join("?" * len(patterns)) + ") AND status = 'allowed'"
                      " AND resolved_by IS NOT NULL AND resolution_sig IS NOT NULL AND resolved_at >= ?"
                      " ORDER BY resolved_at DESC LIMIT 1",
                      (*patterns, now - float(days) * 86400)).fetchone()
    return dict(r) if r else None


def _path(p: str) -> Path:
    fake = os.environ.get("SYNC_GATE_FAKE")   # tests: every absolute path is looked up under this root
    return Path(fake + p) if fake else Path(p)


def _tailnet_state() -> str:
    fake = os.environ.get("SYNC_GATE_FAKE")
    try:
        if fake:
            raw = (Path(fake) / "tailscale-status.json").read_text()
        else:
            raw = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                                 timeout=15, check=False).stdout
        return str(json.loads(raw).get("BackendState") or "unknown")
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unreadable"


def _network_live() -> bool:
    fake = os.environ.get("SYNC_GATE_FAKE")
    if fake:
        return not (Path(fake) / "network-down").exists()
    for u in NET_PROBES:                    # the team-liveness probe: TLS verified, any HTTP status
        try:
            if subprocess.run(["curl", "-s", "-o", "/dev/null", "--max-time", "8", "--proto", "=https", u],
                              timeout=12, check=False).returncode == 0:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
    return False


def liveness(account: str | None = None) -> list[str]:
    """Every reason the automated sync must not run right now (empty = live). A check that cannot be read fails."""
    account = account or getpass.getuser()
    fails: list[str] = []
    for m in LOCKDOWN_MARKERS:
        try:
            if _path(m).exists():
                fails.append(f"lockdown active ({m})")
        except OSError:
            fails.append(f"lockdown state unreadable ({m})")
    state = _tailnet_state()
    if state != "Running":
        fails.append(f"tailnet not running (BackendState {state})")
    if not _network_live():
        fails.append("network down (no HTTPS probe answered)")
    try:
        if (_path(INERT_DIR) / account).exists():
            fails.append(f"account {account} is inert (team-liveness)")
    except OSError:
        fails.append("team-liveness state unreadable")
    return fails


def gate(now: float | None = None, account: str | None = None) -> tuple[bool, str, str]:
    """The automated sync's decision: (allowed, code, text). Codes: ok, liveness, manual-30d, weekly-signature."""
    fails = liveness(account)
    if fails:
        return False, "liveness", "; ".join(fails)
    manual = check(MANUAL_DAYS, now, (MANUAL_PATTERN,))
    if not manual:
        return False, "manual-30d", f"no manual ALLOW (typed passphrase) in the last {MANUAL_DAYS} days"
    week = check(GATE_DAYS, now)
    if not week:
        return False, "weekly-signature", f"no signed backup-sync approval in the last {GATE_DAYS} days"
    return True, "ok", f"week={week['id']} manual={manual['id']}"


def pending(now: float | None = None) -> dict | None:
    return pending_for(PATTERN)


def pending_for(pattern: str) -> dict | None:
    from common import db, governance
    governance._ensure_approvals()
    with db.conn() as c:
        ids = [x["id"] for x in c.execute("SELECT id FROM approval_requests WHERE kind = 'backup-sync' AND "
                                          "command_pattern = ? AND status = 'pending' ORDER BY created_at DESC",
                                          (pattern,)).fetchall()]
    for i in ids:
        row = governance.approval_view(i)          # applies expiry-on-read
        if row and row["status"] == "pending":
            return row
    return None


def _et_hour(now: float) -> int:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(now, ZoneInfo(ET)).hour


def in_quiet_window(now: float) -> bool:
    """True inside 21:00-22:00 or 05:00-06:00 America/New_York (local time; DST handled by zoneinfo)."""
    return _et_hour(now) in QUIET_HOURS_ET


def _load_state() -> dict:
    try:
        return json.loads(Path(STATE_FILE).read_text())
    except (OSError, ValueError):
        return {}


def _save_state(st: dict) -> None:
    p = Path(STATE_FILE)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, sort_keys=True))
    tmp.replace(p)


def _newest_allowed(patterns: tuple[str, ...]) -> dict | None:
    from common import db, governance
    governance._ensure_approvals()
    with db.conn() as c:
        r = c.execute("SELECT id, resolved_at FROM approval_requests WHERE kind = 'backup-sync' AND command_pattern IN ("
                      + ",".join("?" * len(patterns)) + ") AND status = 'allowed' AND resolved_by IS NOT NULL"
                      " AND resolution_sig IS NOT NULL ORDER BY resolved_at DESC LIMIT 1", patterns).fetchone()
    return dict(r) if r else None


def held_since(now: float, st: dict | None = None) -> float:
    """When this hold began: the newest signature's lapse (7 days after the newest allowed one, 30 after the
    newest manual one, whichever came first), else the first unattended run that saw it held (state)."""
    lapses = []
    w = _newest_allowed((PATTERN, MANUAL_PATTERN))
    if w:
        lapses.append(float(w["resolved_at"]) + GATE_DAYS * 86400)
    m = _newest_allowed((MANUAL_PATTERN,))
    if m:
        lapses.append(float(m["resolved_at"]) + MANUAL_DAYS * 86400)
    past = [t for t in lapses if t <= now]
    if past:                                          # the hold began at the first lapse that has passed
        return min(past)
    st = st if st is not None else _load_state()
    return float(st.get("first_seen_held") or now)


def _send(kind: str, title: str, message: str, priority: int, detail: dict) -> bool:
    try:   # a push failure never blocks the request
        from common import ntfy_push
        return bool(ntfy_push.send(topic="ops-health", title=title, message=message[:200], priority=priority,
                                   kind=kind, vertical="platform_ops", entity="backup-sync", detail=detail))
    except Exception:  # noqa: BLE001
        return False


def push_if_due(now: float | None = None) -> dict:
    """The held-sync push, called by every unattended run while the gate is held. Sends when no push went in this
    hold, or the last one is 12 h old; inside a quiet window a due push is held (recorded) and the first run after
    the window sends it. Never dropped. Returns {"sent", "held_by_window", "priority", "held_h"}."""
    now = time.time() if now is None else now
    st = _load_state()
    since = held_since(now, st)
    if not st.get("first_seen_held"):
        st["first_seen_held"] = since              # only used while no signature has ever been allowed
    last = float(st.get("last_push") or 0)
    if last < since:
        last = 0.0                                     # a push from an earlier hold does not count for this one
    held_s = max(0.0, now - since)
    due = last == 0.0 or now - last >= PUSH_EVERY_S
    out = {"sent": False, "held_by_window": False, "priority": None, "held_h": round(held_s / 3600, 1)}
    if not due:
        _save_state(st)
        return out
    if in_quiet_window(now):
        st["due_held_by_window"] = now
        _save_state(st)
        out["held_by_window"] = True
        return out
    pri = 5 if held_s > ESCALATE_AFTER_S else 4
    hours = int(held_s // 3600)
    msg = (f"Off-box backup sync held {hours} h: the Proton copy is paused, the nightly archive is on the stick. "
           f"Sign the weekly gate: {SIGN_CMD}")
    sent = _send("backup_sync_held", "Backup sync held: signature needed", msg, pri,
                 {"state": "held", "slot": int(held_s // PUSH_EVERY_S), "since": int(since)})
    st["last_push"] = now
    st.pop("due_held_by_window", None)
    _save_state(st)
    out.update(sent=sent, priority=pri)
    return out


def heads_up(now: float | None = None) -> dict:
    """While the gate is open: one push about 24 h before the 7-day (or 30-day manual) signature lapses, at a daytime
    ET hour outside the quiet windows, so the sync is never held if the operator signs in time."""
    now = time.time() if now is None else now
    st = _load_state()
    lapses = []
    w = _newest_allowed((PATTERN, MANUAL_PATTERN))
    if w:
        lapses.append(("week", w["id"], float(w["resolved_at"]) + GATE_DAYS * 86400))
    m = _newest_allowed((MANUAL_PATTERN,))
    if m:
        lapses.append(("manual", m["id"], float(m["resolved_at"]) + MANUAL_DAYS * 86400))
    for part, rid, at in sorted(lapses, key=lambda x: x[2]):
        left = at - now
        if not (0 < left <= HEADS_UP_BEFORE_S):
            continue
        key = f"{part}:{rid}"
        if st.get("heads_up_for") == key:
            return {"sent": False, "already": key}
        if in_quiet_window(now) or _et_hour(now) not in DAYTIME_ET:
            return {"sent": False, "waiting_for_daytime": key}
        what = "weekly signature" if part == "week" else "30-day manual ALLOW"
        msg = (f"Backup sync: the {what} lapses in about {int(left // 3600)} h. Sign now and the Proton copy never "
               f"pauses: {SIGN_CMD}")
        sent = _send("backup_sync_lapsing", "Backup sync: signature lapses soon", msg, 4,
                     {"state": "lapsing", "part": part, "id": rid})
        st["heads_up_for"] = key
        _save_state(st)
        return {"sent": sent, "part": part}
    return {"sent": False}


def request(target: str = "", requester: str | None = None, manual: bool = False,
            unattended: bool = False, now: float | None = None) -> dict:
    """Create the weekly (or, manual=True, the 30-day manual) request unless one is still pending; a pending one is
    always reused, and it never expires (governance.NO_EXPIRY_KINDS). An unattended run then pushes per
    push_if_due(); an interactive caller (bash /srv/ctdc-ea/rss) is at the terminal and gets no push.
    Returns {"id", "new", "push"}."""
    from common import governance
    now = time.time() if now is None else now
    pattern = MANUAL_PATTERN if manual else PATTERN
    p = pending_for(pattern)
    if p:
        res = {"id": p["id"], "new": False}
    else:
        days = MANUAL_DAYS if manual else GATE_DAYS
        cmd = (f"ctdi-backup.sh: sync the encrypted Borg repository on the USB stick to {target or 'BACKUP_TARGET'} "
               f"for the next {GATE_DAYS} days"
               + (f" (manual ALLOW: opens the automated sync for {days} days)" if manual else ""))
        reason = ("manual ALLOW at the start of a run (caches dropped, passphrase typed)" if manual
                  else "weekly off-box sync gate (lapse = sync held, nothing deleted)")
        r = governance.create_approval(pattern, cmd, kind="backup-sync",
                                       requester=requester or f"operator:{getpass.getuser()}",
                                       reasoning=reason, ttl_seconds=governance.approval_ttl("backup-sync"))
        res = {"id": r["id"], "new": True}
    if unattended and not manual:
        res["push"] = push_if_due(now)
    return res


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check"); c.add_argument("--days", type=float, default=GATE_DAYS)
    q = sub.add_parser("request"); q.add_argument("--target", default="")
    q.add_argument("--manual", action="store_true"); q.add_argument("--unattended", action="store_true")
    sub.add_parser("gate"); sub.add_parser("liveness"); sub.add_parser("headsup")
    a = ap.parse_args(argv)
    if a.cmd == "liveness":
        fails = liveness()
        print("ok" if not fails else "\n".join(fails))
        return 0 if not fails else 1
    if a.cmd == "headsup":
        r = heads_up()
        print("heads-up sent" if r.get("sent") else f"no heads-up ({', '.join(k for k in r if k != 'sent') or 'nothing lapses within 24 h'})")
        return 0
    if a.cmd == "gate":
        ok, code, text = gate()
        print(f"ok {text}" if ok else f"held {code}: {text}")
        return 0 if ok else 1
    if a.cmd == "check":
        r = check(a.days)
        if not r:
            print("none")
            return 1
        print(f"ok {r['id']} {int(r['resolved_at'])}")
        return 0
    r = request(a.target, manual=a.manual, unattended=a.unattended)
    print(f"{'requested' if r['new'] else 'already pending'} {r['id']} (never expires); sign any time: {SIGN_CMD}")
    pu = r.get("push")
    if pu:
        if pu["sent"]:
            print(f"push sent at priority {pu['priority']} (held {pu['held_h']} h)")
        elif pu["held_by_window"]:
            print(f"push due but held by the quiet window; the first run after it sends it (held {pu['held_h']} h)")
        else:
            print(f"push not due yet (one every {PUSH_EVERY_S // 3600} h; held {pu['held_h']} h)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
