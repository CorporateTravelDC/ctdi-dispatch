"""common.connector_quiet -- every enabled agent connector, checked every hour (2026-12-13, operator).

Why: a Cowork scheduled task could not reach its connector and nothing alerted. The link keeper (common.gateway_hold)
only watches its listed cloud connectors, warns BEFORE a hold or grant lapses, and has no state for a session that has
already gone dormant. This check looks at the newest session of EVERY enabled connector and pushes (ops-health, p4)
when it is:

  unlinked   no session at all
  revoked    the newest session was revoked (a re-link is needed)
  dormant    the newest session went dormant (the vendor stopped renewing)
  quiet      active or held, but no call and no renewal for QUIET_HOURS (default 26; per connector in
             config/agent-gateway/connector-quiet.json, 0 = no quiet check)

2026-12-13 (operator, after the operator dead-man tripped unnoticed): the same pass also pages on the OPERATOR side:

  presence warn     operator presence older than deadman_days - warn_days_before (11 of 14): p4, ops-health
  presence tripped  past the dead-man: every agent refresh is refused until presence is recorded: p5
  presence lock     a signed presence lock is active (common.access_override): p5, daily until unlocked

Each (connector, state) is pushed at most once per UTC day. States the link keeper already reports for its own
connectors are left to it (revoked/never-linked for its watched slugs, quiet for slugs with its quiet tripwire), so
one failure never pages twice. Disabled connectors and those listed under "off" are ignored. Pushes name the
connector and account only, never a token, client id or connection id.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import time
from pathlib import Path

from common import platform_sentinels as ps

NAME = "connector-quiet"
KIND = "connector_quiet"
PRESENCE_KIND = "operator_presence"      # 2026-12-13: dead-man warning / tripped / presence lock
DEFAULT_QUIET_H = float(os.environ.get("CONNECTOR_QUIET_HOURS", "26"))
CONFIG = Path(os.environ.get("CONNECTOR_QUIET_CONFIG", str(Path(__file__).resolve().parents[2]
                                                         / "config/agent-gateway/connector-quiet.json")))
STATE = Path(os.environ.get("CONNECTOR_QUIET_STATE", str(ps.REPORTS_DIR / "connector-quiet-state.json")))
GW_CLI = "scripts/agent-gateway.sh"


def _config() -> dict:
    try:
        c = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        c = {}
    return {"quiet_hours": {str(k): float(v) for k, v in (c.get("quiet_hours") or {}).items()},
            "off": {str(s) for s in (c.get("off") or [])}}


def _day(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d")


def _fmt(t: float | None) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%MZ") if t else "never"


def _keeper_covers(slug: str, state: str) -> bool:
    """True when common.gateway_hold already reports this state for this connector."""
    from common import gateway_hold as gh
    if state in ("revoked", "unlinked") and slug in gh.WATCH:
        return True
    return state == "quiet" and gh.QUIET_H.get(slug, 0) > 0


def _how_to_fix(slug: str, account: str, vendor: str) -> str:
    status = f"check: bash {GW_CLI} status {slug}"
    relink = (f"re-link: bash scripts/relink/{account}.sh" if (Path(__file__).resolve().parents[2]
              / "scripts/relink" / f"{account}.sh").is_file() and account.startswith("ctdc-agent-anthropic-claude")
              else f"re-link: reconnect connector {slug} in the {vendor or 'vendor'}'s connector settings, then sign the link")
    return f"{status}; {relink}; keep it open through quiet spells: bash {GW_CLI} hold {slug} --days 90"


def assess(gw=None, now: float | None = None, cfg: dict | None = None) -> list[dict]:
    """One row per enabled connector: {slug, account, vendor, state, since, last} (state ok|quiet|dormant|revoked|unlinked)."""
    from common import agent_gateway
    gw = gw or agent_gateway
    now = now or time.time()
    cfg = cfg or _config()
    out = []
    for c in gw.connector_list():
        slug = c["slug"]
        if c.get("disabled_at") or slug in cfg["off"]:
            continue
        rows = gw.status(slug)
        s = rows[0] if rows else None
        r = {"slug": slug, "account": c.get("account") or (s or {}).get("account") or "", "vendor": c.get("vendor") or ""}
        if s is None:
            out.append({**r, "state": "unlinked", "last": None}); continue
        last = max(s.get("last_call_at") or 0, s.get("last_renewal_at") or 0) or s.get("created_at") or None
        if s["status"] in ("revoked", "dormant"):
            out.append({**r, "state": s["status"], "last": last}); continue
        qh = cfg["quiet_hours"].get(slug, DEFAULT_QUIET_H)
        quiet = bool(qh) and last is not None and now - last >= qh * 3600
        out.append({**r, "state": "quiet" if quiet else "ok", "last": last, "quiet_hours": qh})
    return out


def due(rows: list[dict], now: float) -> list[dict]:
    """Pushes due now (not yet de-duplicated): {slug, state, key, title, message}."""
    out = []
    for r in rows:
        if r["state"] == "ok" or _keeper_covers(r["slug"], r["state"]):
            continue
        what = {"unlinked": "has no session at all",
                "revoked": "has a revoked newest session",
                "dormant": "went dormant (the vendor stopped renewing)",
                "quiet": f"has made no call and no renewal for {r.get('quiet_hours', DEFAULT_QUIET_H):g} h or more"}[r["state"]]
        out.append({"slug": r["slug"], "state": r["state"], "key": f"{r['state']}:{_day(now)}",
                    "title": f"Agent connector {r['slug']}: {r['state']}",
                    "message": f"{r['account'] or r['slug']} ({r['slug']}) {what}; last call or renewal {_fmt(r['last'])}. "
                               f"Its scheduled work cannot reach the platform until this is fixed. "
                               + _how_to_fix(r["slug"], r["account"], r["vendor"])})
    return out


def operator_rows(now: float, seen_file: str | None = None) -> list[dict]:
    """Operator-side pages due now: presence warn/tripped and an active presence lock. Same shape as due()."""
    from common import access_override, presence
    out = []
    path = seen_file or os.environ.get("OPERATOR_SEEN_FILE", "/var/lib/corporatetraveldc/team-liveness/operator-last-login")
    try:
        seen = float(open(path).read().split()[0])
    except (OSError, ValueError, IndexError):
        seen = 0.0
    cfg = presence.config()
    st = presence.deadman_state(seen, now, cfg)
    if st != "ok":
        left = cfg["deadman_days"] - (now - seen) / 86400 if seen else 0
        msg = (f"Operator presence last recorded {_fmt(seen or None)}. "
               + (f"The agent-gateway dead-man trips in {left:.1f} days: every agent's renewals stop. "
                  if st == "warn" else "The agent-gateway dead-man has TRIPPED: every agent refresh is refused. ")
               + "Record presence: sign any approval with your approver key (strongest), or "
                 "`date +%s | sudo tee /var/lib/corporatetraveldc/team-liveness/lastlogin/<operator>`, or a fresh login "
                 "if logins count; it takes effect at the next team-liveness run (hourly).")
        out.append({"slug": "operator", "kind": PRESENCE_KIND, "state": f"presence-{st}", "key": f"presence-{st}:{_day(now)}",
                    "title": f"Operator presence: {'dead-man in %.1f days' % left if st == 'warn' else 'DEAD-MAN TRIPPED'}",
                    "message": msg, "priority": 4 if st == "warn" else 5})
    lk = access_override.locked()
    if lk:
        out.append({"slug": "operator", "kind": PRESENCE_KIND, "state": "presence-lock", "key": f"presence-lock:{_day(now)}",
                    "title": "PRESENCE LOCK active: agent access is off",
                    "message": f"A signed presence lock is active since {_fmt(lk.get('since'))} "
                               f"(issuers: {', '.join(lk.get('issuers') or []) or '?'}; reason: {lk.get('reason')}). Every "
                               "agent refresh, call and new link is refused until a signed unlock: "
                               "scripts/override-order.sh issue unlock \"<reason>\" (one admin, or two non-admins).",
                    "priority": 5})
    return out


def _load() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_name(STATE.name + ".tmp")
    tmp.write_text(json.dumps(st, indent=1, sort_keys=True))
    os.replace(tmp, STATE)


def run(now: float | None = None, gw=None, push: bool = True) -> list[dict]:
    """One pass: each due (connector, state) pushed once per UTC day; returns what was (or, push=False, would be) sent."""
    now = now or time.time()
    rows = assess(gw, now)
    st = _load()
    sent = []
    for d in due(rows, now) + operator_rows(now):
        sk = f"{d['slug']}:{d['state']}"
        if st.get(sk) == d["key"]:
            continue
        if push:
            ps.push(d.get("kind", KIND), d["message"], title=d["title"], priority=d.get("priority", 4), entity=d["slug"],
                    detail={"slug": d["slug"], "key": d["key"]})
            st[sk] = d["key"]
        sent.append(d)
    if push:
        _save(st)
    ps.write_report(NAME, {"generated": now, "connectors": [
        {k: r.get(k) for k in ("slug", "account", "state", "last")} for r in rows], "sent": sent})
    return sent
