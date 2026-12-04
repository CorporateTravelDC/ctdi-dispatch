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
REQUEST_EVERY_S = 20 * 3600             # the unattended run asks (and pushes) at most once a day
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


def _asked_recently(now: float) -> bool:
    from common import db, governance
    governance._ensure_approvals()
    with db.conn() as c:
        r = c.execute("SELECT created_at FROM approval_requests WHERE kind = 'backup-sync' AND command_pattern = ?"
                      " ORDER BY created_at DESC LIMIT 1", (PATTERN,)).fetchone()
    return bool(r) and float(r["created_at"]) > now - REQUEST_EVERY_S


def request(target: str = "", requester: str | None = None, manual: bool = False,
            unattended: bool = False, now: float | None = None) -> dict:
    """Create the weekly (or, manual=True, the 30-day manual) request unless one is still pending. Returns
    {"id", "new"}; an unattended run asks at most once a day ({"id": None, "new": False, "quiet": True})."""
    from common import governance
    now = time.time() if now is None else now
    pattern = MANUAL_PATTERN if manual else PATTERN
    p = pending_for(pattern)
    if p:
        return {"id": p["id"], "new": False}
    if unattended and not manual and _asked_recently(now):
        return {"id": None, "new": False, "quiet": True}
    days = MANUAL_DAYS if manual else GATE_DAYS
    cmd = (f"ctdi-backup.sh: sync the encrypted Borg repository on the USB stick to {target or 'BACKUP_TARGET'} "
           f"for the next {GATE_DAYS} days" + (f" (manual ALLOW: opens the automated sync for {days} days)" if manual else ""))
    if manual:
        r = governance.create_approval(pattern, cmd, kind="backup-sync",
                                       requester=requester or f"operator:{getpass.getuser()}",
                                       reasoning="manual ALLOW at the start of a run (caches dropped, passphrase typed)",
                                       ttl_seconds=governance.approval_ttl("backup-sync"))
        return {"id": r["id"], "new": True}
    r = governance.create_approval(PATTERN, cmd, kind="backup-sync",
                                   requester=requester or f"operator:{getpass.getuser()}",
                                   reasoning="weekly off-box sync gate (lapse = sync held, nothing deleted)",
                                   ttl_seconds=governance.approval_ttl("backup-sync"))
    try:   # the phone hears about it; a push failure never blocks the request
        from common import ntfy_push
        ntfy_push.send(topic="ops-health", title="Backup sync: weekly signature needed",
                       message=f"Nightly Borg archive is on the stick; the Proton sync is held until you sign: "
                               f"scripts/approve.sh allow {r['id']}"[:200], priority=4)
    except Exception:  # noqa: BLE001
        pass
    return {"id": r["id"], "new": True}


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check"); c.add_argument("--days", type=float, default=GATE_DAYS)
    q = sub.add_parser("request"); q.add_argument("--target", default="")
    q.add_argument("--manual", action="store_true"); q.add_argument("--unattended", action="store_true")
    sub.add_parser("gate"); sub.add_parser("liveness")
    a = ap.parse_args(argv)
    if a.cmd == "liveness":
        fails = liveness()
        print("ok" if not fails else "\n".join(fails))
        return 0 if not fails else 1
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
    if r.get("quiet"):
        print("asked within the last day; not asking again (sign any time: bash /srv/ctdc-ea/rss)")
        return 0
    print(f"{'requested' if r['new'] else 'already pending'} {r['id']}; sign with: scripts/approve.sh allow {r['id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
