"""common.pihole_requests -- scoped Pi-hole action requests (2026-12-30, operator).

The operator asked for "a scoped permission for routine work for Pi-hole ... similar to the watchlist adds", and
added deny.add to the allowed options. dispatch-web records a request here (state pending); the root applier
(config/pihole-actions/applier.py) takes it with its own token, checks it again against the live Pi-hole, applies
it or refuses it, and writes the outcome back. Nothing here changes Pi-hole.

Actions (each one is its own token scope, ``pihole.<action>``; ``pihole.read`` covers check and the listing):
  check               report how Pi-hole treats a name now (blocked or answered, and by which kind of rule)
  allow.add           exact or wildcard allow
  deny.add            exact or wildcard deny
  rule.remove         remove a rule that an agent request added (never one the operator added)
  client.label        label a device address in Pi-hole's client list
  sanctions.exclude.add  keep this name out of the sanctions feed's list (a push and an email go to the operator)

The checks here are the first gate (shape, the caps). 2026-12-31 (operator): a change over the slice caps (50 a day,
10 an hour, every account together; common/slice_overcap.py) is not refused: it waits as 'awaiting-approval' in
the actor's open batch until a human GPG-signs and SSH-approves the batch (scripts/slice-approve.sh sign BATCH). The applier repeats them and adds the live ones
(public suffixes, the DoH and threat-intelligence lists, names devices already use, the protected list).
"""
from __future__ import annotations

import ipaddress
import json
import re
import secrets
from datetime import datetime, timezone

from common import db, slice_overcap

ACTIONS = ("check", "allow.add", "deny.add", "rule.remove", "client.label", "sanctions.exclude.add")
CHANGES = tuple(a for a in ACTIONS if a != "check")
SLICE = "pihole"
DAILY_CAP = slice_overcap.SLICE_CAPS[SLICE]["day"]    # changes, all accounts, per UTC day (then a signed approval)
HOUR_CAP = slice_overcap.SLICE_CAPS[SLICE]["hour"]    # changes, all accounts, per rolling hour (then the same)
CHECK_CAP = 200                      # checks per account per UTC day
DOMAIN_RE = re.compile(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
REASON_RE = re.compile(r"[A-Za-z0-9_#:/., -]{0,160}")     # the characters Pi-hole accepts in a comment
LABEL_RE = re.compile(r"[A-Za-z0-9_#:/., -]{1,40}")
LOCAL_SUFFIXES = (".lan", ".local", ".home.arpa", ".internal", ".arpa", ".ts.net", ".localdomain")
CLIENT_NETS = tuple(ipaddress.ip_network(n) for n in ("100.64.0.0/10", "fd7a:115c:a1e0::/48", "10.x.x.x/8",
                                                       "172.x.x.x/12", "192.168.x.x/16"))
# Multi-label public suffixes and shared hosting zones a wildcard must never cover. A curated list, not the whole
# Public Suffix List (the box holds only its compiled form); every single-label TLD is refused by the label count.
PUBLIC_SUFFIXES = frozenset("""
co.uk org.uk ac.uk gov.uk me.uk ltd.uk plc.uk net.uk com.au net.au org.au edu.au gov.au co.nz org.nz co.jp ne.jp
or.jp ac.jp go.jp co.kr or.kr com.cn net.cn org.cn gov.cn com.hk com.tw com.sg com.my co.in net.in org.in gov.in
com.br net.br org.br gov.br com.mx com.ar co.za org.za com.tr com.ru com.ua co.il com.sa com.eg com.pk com.ng
co.id com.ph com.vn co.th eu.com uk.com us.com gb.net
github.io githubusercontent.com gitlab.io pages.dev workers.dev netlify.app vercel.app herokuapp.com appspot.com
blogspot.com web.app firebaseapp.com azurewebsites.net cloudapp.net trafficmanager.net amazonaws.com cloudfront.net
elasticbeanstalk.com s3.amazonaws.com fastly.net global.ssl.fastly.net akamaihd.net akamaized.net edgekey.net
edgesuite.net azureedge.net r2.dev fly.dev onrender.com repl.co glitch.me ngrok.io ngrok-free.app duckdns.org
dyndns.org no-ip.org
""".split())

_DDL = """CREATE TABLE IF NOT EXISTS pihole_requests (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'exact', client TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
    result TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}', applied_at TEXT,
    batch_id TEXT NOT NULL DEFAULT '')"""
COLS = ("id", "created_at", "actor", "action", "domain", "kind", "client", "label", "reason", "state", "result",
        "detail_json", "applied_at", "batch_id")
STATES = ("pending", "awaiting-approval", "applied", "refused", "failed")


class Refused(ValueError):
    """A request that fails a shape or cap check (the route answers 400 or 429 with this text)."""

    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ddl(c) -> None:
    from common import db_backend
    if db_backend.backend() != "postgres":
        c.execute(_DDL)


def norm_domain(raw: str) -> str:
    d = (raw or "").strip().lower().rstrip(".")
    if d.startswith("*."):
        d = d[2:]
    if not DOMAIN_RE.fullmatch(d):
        raise Refused("domain: a plain host name is needed (letters, digits, hyphens, dots)")
    if d.endswith(LOCAL_SUFFIXES):
        raise Refused("domain: a local or tailnet name is never a Pi-hole rule")
    return d


def wildcard_ok(d: str) -> str | None:
    """None when a wildcard on D is allowed, else the reason it is refused."""
    labels = d.split(".")
    if len(labels) < 2:
        return "a wildcard on a top-level domain is refused"
    if d in PUBLIC_SUFFIXES:
        return "a wildcard on a public suffix or a shared hosting zone is refused"
    return None


def norm_client(raw: str) -> str:
    try:
        ip = ipaddress.ip_address((raw or "").strip())
    except ValueError:
        raise Refused("client: an IPv4 or IPv6 address is needed") from None
    if not any(ip in n for n in CLIENT_NETS if n.version == ip.version):
        raise Refused("client: only a tailnet or home network address can be labelled")
    return str(ip)


def validate(action: str, body: dict) -> dict:
    """The stored fields of one request, or Refused."""
    if action not in ACTIONS:
        raise Refused(f"action: one of {', '.join(ACTIONS)}")
    reason = " ".join(str(body.get("reason") or "").split())
    if not REASON_RE.fullmatch(reason):
        raise Refused("reason: at most 160 letters, digits, spaces and _ # : / . , -")
    out = {"action": action, "domain": "", "kind": "exact", "client": "", "label": "", "reason": reason}
    if action == "client.label":
        out["client"] = norm_client(str(body.get("client") or ""))
        label = " ".join(str(body.get("label") or "").split())
        if not LABEL_RE.fullmatch(label):
            raise Refused("label: 1 to 40 letters, digits, spaces and _ # : / . , -")
        out["label"] = label
        return out
    out["domain"] = norm_domain(str(body.get("domain") or ""))
    kind = str(body.get("kind") or "exact").lower()
    if action in ("allow.add", "deny.add", "rule.remove"):
        if kind not in ("exact", "wild"):
            raise Refused("kind: exact or wild (agents never add a regex)")
        if kind == "wild" and action != "rule.remove":
            why = wildcard_ok(out["domain"])
            if why:
                raise Refused(why)
        out["kind"] = kind
    return out


def _count_checks_today(c, actor: str) -> int:
    q = ("SELECT COUNT(*) AS n FROM pihole_requests WHERE actor = ? AND created_at >= ? AND action = 'check' "
         "AND state <> 'refused'")
    return int(c.execute(q, (actor, f"{_now()[:10]}T00:00:00Z")).fetchone()["n"])


def _count_changes(c, since: str) -> int:
    """Changes since SINCE, every account: the ones taken, waiting to apply or applied (never the held or refused)."""
    q = (f"SELECT COUNT(*) AS n FROM pihole_requests WHERE created_at >= ? AND action IN "
         f"({','.join('?' * len(CHANGES))}) AND state IN ('pending', 'applied', 'failed')")
    return int(c.execute(q, (since, *CHANGES)).fetchone()["n"])


def create(actor: str, fields: dict) -> dict:
    """Store one request. A check over its per-account cap is refused (429); a change over the slice caps waits for
    a signed approval (state awaiting-approval, in the actor's open batch). Returns the row."""
    changes = fields["action"] != "check"
    rid = "phr_" + secrets.token_hex(8)
    row = {"id": rid, "created_at": _now(), "actor": actor, **fields, "state": "pending", "result": "",
           "detail_json": "{}", "applied_at": None, "batch_id": ""}
    new_batch, why = False, ""
    with db.conn() as c:
        _ddl(c)
        if not changes:
            n = _count_checks_today(c, actor)
            if n >= CHECK_CAP:
                raise Refused(f"daily cap reached: {n} of {CHECK_CAP} checks today (UTC)", 429)
        else:
            hour_ago = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - 3600, timezone.utc)
            why = slice_overcap.over_cap(SLICE, _count_changes(c, f"{row['created_at'][:10]}T00:00:00Z"),
                                         _count_changes(c, hour_ago.strftime("%Y-%m-%dT%H:%M:%SZ")))
            if why:
                row["batch_id"], new_batch = slice_overcap.open_batch(c, SLICE, actor)
                row["state"], row["result"] = "awaiting-approval", f"{why}: waits for a signed approval"
        c.execute(f"INSERT INTO pihole_requests ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})",
                  tuple(row[k] for k in COLS))
    if new_batch:
        slice_overcap.notify_new(SLICE, actor, row["batch_id"], why)
    return row


def batch_lines(bid: str) -> list[str]:
    """One line per held change in batch BID: the text a human signs."""
    with db.conn() as c:
        _ddl(c)
        rows = c.execute("SELECT id, action, domain, kind, client, label FROM pihole_requests WHERE batch_id = ? "
                         "AND state = 'awaiting-approval' ORDER BY created_at ASC, id ASC", (bid,)).fetchall()
    return [" ".join(x for x in (r["id"], r["action"], r["domain"] or r["client"], r["kind"],
                                 (r["label"] or "").replace(" ", "_")) if x) for r in rows]


def release_batches() -> dict:
    """Move each sealed batch's held changes on: approved -> pending (only the ones listed in the signed text; one
    that joined while it was sealing goes to a new open batch), refused -> refused. Rerun-safe."""
    out = {"released": 0, "refused": 0}
    for b in slice_overcap.listing(SLICE, states=("sealed", "approved", "refused")):
        st = slice_overcap.resolve(b["id"])
        if st == "waiting":
            continue
        signed = {ln.split(" ", 1)[0] for ln in (slice_overcap.get(b["id"]) or {}).get("command", "").splitlines()
                  if ln.startswith("phr_")}
        with db.conn() as c:
            _ddl(c)
            rows = c.execute("SELECT id, actor FROM pihole_requests WHERE batch_id = ? AND state = 'awaiting-approval'",
                             (b["id"],)).fetchall()
            for r in rows:
                if st == "approved" and r["id"] in signed:
                    c.execute("UPDATE pihole_requests SET state = 'pending', result = '' WHERE id = ? "
                              "AND state = 'awaiting-approval'", (r["id"],))
                    out["released"] += 1
                elif st == "approved":
                    nb, _ = slice_overcap.open_batch(c, SLICE, r["actor"])
                    c.execute("UPDATE pihole_requests SET batch_id = ? WHERE id = ?", (nb, r["id"]))
                else:
                    c.execute("UPDATE pihole_requests SET state = 'refused', result = ?, applied_at = ? WHERE id = ? "
                              "AND state = 'awaiting-approval'",
                              ("over cap: the approval was denied, withdrawn or expired", _now(), r["id"]))
                    out["refused"] += 1
    return out


def _row(r) -> dict:
    d = {k: r[k] for k in COLS}          # sqlite3.Row and the Postgres dict_row both index by name
    try:
        d["detail"] = json.loads(d.pop("detail_json") or "{}")
    except ValueError:
        d["detail"] = {}
    return d


def get(rid: str) -> dict | None:
    with db.conn() as c:
        _ddl(c)
        r = c.execute(f"SELECT {','.join(COLS)} FROM pihole_requests WHERE id = ?", (rid,)).fetchone()
    return _row(r) if r else None


def listing(limit: int = 50, state: str | None = None) -> list[dict]:
    limit = max(1, min(int(limit), 200))
    with db.conn() as c:
        _ddl(c)
        if state:
            rows = c.execute(f"SELECT {','.join(COLS)} FROM pihole_requests WHERE state = ? ORDER BY created_at DESC "
                             f"LIMIT {limit}", (state,)).fetchall()
        else:
            rows = c.execute(f"SELECT {','.join(COLS)} FROM pihole_requests ORDER BY created_at DESC LIMIT {limit}"
                             ).fetchall()
    return [_row(r) for r in rows]


def pending(limit: int = 20) -> list[dict]:
    """Oldest first, for the applier. Releases approved batches first; a released change carries its batch's
    signed text and GPG signature, which the applier verifies again before it passes the caps."""
    limit = max(1, min(int(limit), 50))
    release_batches()
    with db.conn() as c:
        _ddl(c)
        rows = c.execute(f"SELECT {','.join(COLS)} FROM pihole_requests WHERE state = 'pending' "
                         f"ORDER BY created_at ASC LIMIT {limit}").fetchall()
    out = [_row(r) for r in rows]
    for r in out:
        if r.get("batch_id"):
            r["batch"] = slice_overcap.proof(r["batch_id"])
    return out


def record_result(rid: str, state: str, result: str, detail: dict | None = None) -> bool:
    """The applier's outcome; only a pending request moves (a rerun never rewrites a finished one)."""
    if state not in ("applied", "refused", "failed"):
        raise Refused("state: applied, refused or failed")
    result = " ".join(str(result or "").split())[:300]
    blob = json.dumps(detail or {}, sort_keys=True)[:4000]
    with db.conn() as c:
        _ddl(c)
        cur = c.execute("UPDATE pihole_requests SET state = ?, result = ?, detail_json = ?, applied_at = ? "
                        "WHERE id = ? AND state = 'pending'", (state, result, blob, _now(), rid))
        return (cur.rowcount or 0) == 1
