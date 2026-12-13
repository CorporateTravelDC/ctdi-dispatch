"""common.presence -- operator presence from proof, not only from a login (operator 2026-12-13).

Why: the gateway's operator dead-man (common.agent_gateway.operator_seen_ok) read only the last login that lastlog2
or the sshd journal recorded. The operator works over mosh, which writes neither, so the dead-man tripped after 14
days of daily use; four approvals signed that morning with the operator's approver key counted for nothing.

Presence is now the NEWEST of these sources, in the order the config lists them:

  signed_approval  an approval request resolved by the operator with an SSH signature (any kind) -- the strongest
                   proof: it needs the passphrase-protected approver key
  presence_mark    the root-owned presence mark <state>/lastlogin/<operator> (written with sudo; root-owned, not a
                   symlink)
  login            login records: lastlog2, the sshd journal, and wtmp (`last`, so mosh/pts sessions count)

login_counts_as_presence (default true here) set to false makes only the first two count, so a stolen login or
session cannot keep agents alive -- only the approver key or sudo can. The config is the root-owned
/etc/corporatetraveldc/presence.json when present (a deployment's binding policy), else the tracked
config/agent-gateway/presence.json, else the defaults below. A blocked account's logins never count (common.
access_override). The root-run liveness switch (scripts/team-liveness.sh) computes this hourly and writes the epoch
to <state>/operator-last-login (read by the gateway, unchanged format) and the detail to operator-presence.json.

Standard library only: the root-installed copy runs it.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from pathlib import Path

SOURCES = ("signed_approval", "presence_mark", "login")
DEFAULTS = {"login_counts_as_presence": True, "deadman_days": 14, "warn_days_before": 3, "sources": list(SOURCES)}
ROOT_CONFIG = Path(os.environ.get("PRESENCE_ROOT_CONFIG", "/etc/corporatetraveldc/presence.json"))
REPO_CONFIG = Path(os.environ.get("PRESENCE_CONFIG", str(Path(__file__).resolve().parents[2]
                                                          / "config/agent-gateway/presence.json")))


def _root_owned(p: Path) -> bool:
    try:
        return not p.is_symlink() and p.stat().st_uid == int(os.environ.get("PRESENCE_ROOT_UID", "0"))
    except OSError:
        return False


def config(root_config: Path | None = None, repo_config: Path | None = None) -> dict:
    """The binding config. A root-owned /etc file wins (a deployment's policy cannot be loosened from the repo)."""
    rc, pc = Path(root_config or ROOT_CONFIG), Path(repo_config or REPO_CONFIG)
    for p, need_root in ((rc, True), (pc, False)):
        if not p.exists() or (need_root and not _root_owned(p)):
            continue
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        cfg = {**DEFAULTS, **{k: d[k] for k in DEFAULTS if k in d}, "from": str(p)}
        cfg["sources"] = [s for s in cfg["sources"] if s in SOURCES] or list(SOURCES)
        cfg["login_counts_as_presence"] = bool(cfg["login_counts_as_presence"])
        return cfg
    return {**DEFAULTS, "from": "defaults"}


def newest(found: dict[str, float], cfg: dict | None = None) -> tuple[int, str]:
    """(epoch, source) of the newest counting source; (0, "none") when nothing counts."""
    cfg = cfg or config()
    best = (0, "none")
    for s in cfg["sources"]:
        if s == "login" and not cfg["login_counts_as_presence"]:
            continue
        t = int(found.get(s) or 0)
        if t > best[0]:
            best = (t, s)
    return best


_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:?\d{2}|Z)?)")


def parse_last(text: str, user: str) -> int:
    """Newest login epoch for `user` from `last --time-format iso` output (wtmp: ssh, mosh and pts sessions alike).
    The first timestamp on a line is the login time; reboot and header lines are skipped."""
    best = 0
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != user:
            continue
        m = _ISO.search(line)
        if not m:
            continue
        s = m.group(1).replace("Z", "+00:00")
        if re.search(r"[+-]\d{4}$", s):
            s = s[:-2] + ":" + s[-2:]
        try:
            t = dt.datetime.fromisoformat(s)
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        best = max(best, int(t.timestamp()))
    return best


def deadman_state(seen: float, now: float, cfg: dict | None = None) -> str:
    """ok | warn (within warn_days_before of the dead-man) | tripped."""
    cfg = cfg or config()
    age = now - (seen or 0)
    limit = cfg["deadman_days"] * 86400
    if not seen or age > limit:
        return "tripped"
    if age > limit - cfg["warn_days_before"] * 86400:
        return "warn"
    return "ok"
