"""
Database layer. ~~SQLite, single file, append-friendly.~~ 2026-10-20:
Postgres only in production and the demo (src/common/pg_schema/ is the
authoritative schema); the SQLite SCHEMA and init_db_v* twins below serve the
test suite only, under CTDC_ALLOW_SQLITE_FOR_TESTS=1 (operator decision
2026-10-19; their removal is the post-freeze code half,
docs/POSTGRES_MIGRATION.md §3.7).
"""

import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Generator, Iterable

from common import config

log = logging.getLogger(__name__)


def _db_path() -> Path:
    p = Path(config.db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# 2026-09-04: one persistent connection per thread, reused across calls,
# instead of a fresh sqlite3.connect() on every single conn() call (root
# cause of the day/night load baseline gap -- 271 call sites, 57 inside
# loops, connection-per-call under WAL writer contention scaling worse
# than linearly with SWIM message volume; see the fdps_parser/tfms_parser
# hot paths). Thread-local, not one shared connection, because poller
# skills run blocking DB work via run_in_executor() threadpool threads
# and sqlite3 connections are not safe to share across threads.
_local = threading.local()


def _open_connection() -> sqlite3.Connection:
    # 2026-10-20: platform SQLite is retired (operator 2026-10-19). This is
    # the test-flag path only -- refuse before any file is created.
    from common import db_backend
    if not db_backend.sqlite_allowed_for_tests():
        raise db_backend.SqliteRetired(
            "common.db: the SQLite connection is test-only "
            f"({db_backend.SQLITE_TEST_FLAG}=1, tests/conftest.py); platform "
            "SQLite is retired (operator 2026-10-19)")
    c = sqlite3.connect(str(_db_path()), timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def close_thread_connection() -> None:
    """Close and drop this thread's cached connection, if any.

    Every existing call site is either a long-lived daemon thread (runs
    for the life of the process -- ais_watcher/acars_watcher listener
    threads, ingest/main.py's local_monitor, swim_client.py's per-feed
    threads, shared/watchlist.py's _poll_loop) or a run_in_executor()
    threadpool worker (bounded pool, threads persist and get reused
    across many calls). Neither needs this. A future SHORT-LIVED ad hoc
    threading.Thread that calls db.*() and then exits DOES need it --
    otherwise its cached connection leaks (open file handle) until
    Python's GC finalizes the thread object, which is not guaranteed to
    happen promptly. Call this at the end of such a thread's target
    function.
    """
    c = getattr(_local, "conn", None)
    if c is not None:
        try:
            c.close()
        except sqlite3.Error:
            pass
        _local.conn = None


@contextmanager
def conn() -> Generator[sqlite3.Connection, None, None]:
    """Context manager: autocommit on success, rollback on exception.

    DISPATCH_DB_BACKEND=postgres (Postgres migration Phase 1, see
    docs/POSTGRES_MIGRATION.md §4): delegates to common.db_backend.pg_conn()
    -- a psycopg_pool connection with the same commit-on-exit/rollback-on-
    exception contract, dict rows, and a `?`/`:name` -> `%s`/`%(name)s`
    placeholder shim so nothing below this line changes. This is the ONLY
    branch point; every one of this module's 500+ call sites is untouched.
    ~~DISPATCH_DB_BACKEND defaults to (and, absent an explicit operator
    change, stays) sqlite~~ -- 2026-10-20: it defaults to postgres, and the
    sqlite branch below runs only under the test flag
    (db_backend.backend() raises SqliteRetired otherwise; operator decision
    2026-10-19, platform SQLite retired). The SQLite schema and init_db_v*
    twin migrators below remain for the test suite only -- removing them is
    the post-freeze code half (docs/POSTGRES_MIGRATION.md §3.7).

    Reuses this thread's persistent connection rather than opening a new
    one every call (see _local above). If the connection itself turns
    out to be broken (disk I/O error, corruption) rather than just the
    current statement failing, drop it so the next call opens a fresh
    one instead of reusing a dead connection forever.
    """
    from common import db_backend
    if db_backend.backend() == "postgres":
        # 2026-10-16 demo/production split: role_conn() is the production
        # pool (pg_conn) unless DISPATCH_ROLE=demo, in which case it is the
        # demo instance's pool (demo_pg_conn) -- so runner-demo's chat
        # history and anything else routed through here lands on the demo
        # instance once relay 2 sets the role, with no call-site changes.
        with db_backend.role_conn() as pgc:
            yield pgc
        return

    c = getattr(_local, "conn", None)
    if c is None:
        c = _open_connection()
        _local.conn = c
    try:
        yield c
        c.commit()
    except Exception:
        try:
            c.rollback()
        except sqlite3.Error:
            close_thread_connection()
        raise


# ── Schema ─────────────────────────────────────────────────────────────────────

SCHEMA = """
-- Feed freshness tracking
CREATE TABLE IF NOT EXISTS feed_state (
    feed_name       TEXT PRIMARY KEY,
    fetched_at      REAL,           -- Unix timestamp
    error           TEXT,           -- NULL on success
    consecutive_failures INTEGER DEFAULT 0,
    payload_hash    TEXT            -- SHA-256 of raw payload (change detection)
);

-- TFRs: raw + enriched
CREATE TABLE IF NOT EXISTS tfrs (
    tfr_id          TEXT PRIMARY KEY,
    raw_json        TEXT NOT NULL,
    enriched_text   TEXT,           -- NULL until tfr-enrichment runs
    enriched_at     REAL,
    effective_start REAL,
    effective_end   REAL,
    is_vip          INTEGER DEFAULT 0,
    notified        INTEGER DEFAULT 0,
    inserted_at     REAL DEFAULT (unixepoch())
);

-- METAR / weather snapshot (latest only per station)
CREATE TABLE IF NOT EXISTS metar_snapshot (
    station         TEXT PRIMARY KEY,
    raw_metar       TEXT NOT NULL,
    ceiling_ft      INTEGER,
    visibility_sm   REAL,
    wind_kt         INTEGER,
    precip_code     TEXT,           -- RA / SN / TS / etc. — NULL if clear
    obs_time        REAL,
    fetched_at      REAL
);

-- NAS ground stops / GDPs
CREATE TABLE IF NOT EXISTS nas_programs (
    program_id      TEXT PRIMARY KEY,
    type            TEXT,           -- GDP | GS | AAR
    facility        TEXT,
    raw_json        TEXT,
    active          INTEGER DEFAULT 1,
    fetched_at      REAL
);

-- CPS scores (history + latest)
CREATE TABLE IF NOT EXISTS cps_scores (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    computed_at     REAL DEFAULT (unixepoch()),
    score           TEXT NOT NULL,  -- GREEN | YELLOW | RED
    label           TEXT NOT NULL,  -- GO | MARGINAL | NO-GO
    ceiling_factor  TEXT,
    visibility_factor TEXT,
    wind_factor     TEXT,
    precip_factor   TEXT,
    airspace_factor TEXT,
    gdp_factor      TEXT,
    narrative       TEXT
);

-- Route impact narrative (latest)
CREATE TABLE IF NOT EXISTS hot_alerts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    computed_at     REAL DEFAULT (unixepoch()),
    route_narrative TEXT,
    active_tfrs     TEXT,           -- JSON array of TFR IDs
    vip_flags       TEXT,           -- JSON array of VIP callsigns matched
    source          TEXT DEFAULT 'route'  -- 'route' | 'flight' | 'train'
);

-- Audit log (append-only, Tier 2 actions)
CREATE TABLE IF NOT EXISTS audit_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_time      REAL DEFAULT (unixepoch()),
    action          TEXT NOT NULL,
    tier            TEXT NOT NULL,
    token_prefix    TEXT,           -- First 8 chars of token (never full token)
    remote_addr     TEXT,
    detail          TEXT            -- JSON
);

-- Issued auth tokens (hash stored, never plaintext)
CREATE TABLE IF NOT EXISTS auth_tokens (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash      TEXT UNIQUE NOT NULL,
    token_prefix    TEXT NOT NULL,  -- ctdc_<user>_ prefix for display
    user_label      TEXT NOT NULL,
    tier            TEXT NOT NULL,  -- cert | shares | admin
    device_label    TEXT,
    created_at      REAL DEFAULT (unixepoch()),
    expires_at      REAL,           -- NULL = no expiry
    revoked_at      REAL            -- NULL = active
);

-- Trigger queue (admin mutations)
CREATE TABLE IF NOT EXISTS trigger_log (
    id              TEXT PRIMARY KEY,   -- UUID
    trigger_type    TEXT NOT NULL,
    payload         TEXT,               -- JSON
    queued_at       REAL DEFAULT (unixepoch()),
    outcome         TEXT DEFAULT 'in_flight',   -- in_flight | success | failed
    resolved_at     REAL,
    error_msg       TEXT
);

-- Dispatch chat history (2026-09-20 cutover: was runner/main.py's own
-- standalone dispatch-chat.db SQLite file -- see
-- src/common/pg_schema/0056_dispatch_chat.sql for the Postgres side)
CREATE TABLE IF NOT EXISTS chat_messages (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    role    TEXT    NOT NULL CHECK(role IN ('user','assistant')),
    content TEXT    NOT NULL,
    ts      REAL    NOT NULL,
    session TEXT    NOT NULL DEFAULT ''   -- 2026-11-29 (Ask P1), pg_schema/0094_chat_session.sql
);
CREATE INDEX IF NOT EXISTS idx_chat_ts ON chat_messages(ts);
"""


def init_db() -> None:
    """Create schema if not present. Safe to call on every startup."""
    with conn() as c:
        c.executescript(SCHEMA)


def init_db_all() -> None:
    """Run every init_db()/init_db_vN() function in this module, in
    version order, against the current DB connection. Added 2026-08-20 as
    the auto-detecting counterpart to web/main.py, poller/main.py, and
    ingest/main.py's own hand-listed init_db_vN() call chains -- those
    three are deliberately curated per-service subsets (ingest in
    particular intentionally skips versions it has no tables for, see its
    own startup comment) and this function does NOT replace them.

    This exists for callers that want the FULL current schema with zero
    chance of drifting stale, the same anti-hardcoding principle CLAUDE.md
    already applies to container/unit counts ("don't hardcode a total
    count, check live state instead") -- applied here to schema versions.
    Root cause this fixes: two test fixtures (tests/shared/test_watchlist.py's
    _IsolatedDB, tests/web/test_watchlist_batch.py's _setup_test_db) each
    hand-maintained their own partial copy of which migrations to apply --
    one stopped at init_db_v5() (missing hex_id/registration, added in
    v18), the other hand-copied a CREATE TABLE string that just fell
    further behind over time. Introspection makes that whole failure mode
    structurally impossible: any future SCHEMA_Vn is picked up automatically,
    nothing to remember to update.

    Safe to call repeatedly/out of order -- every init_db_vN() is itself
    idempotent (CREATE TABLE IF NOT EXISTS / ALTER TABLE with a
    duplicate-column guard)."""
    import re as _re
    import sys as _sys

    this_module = _sys.modules[__name__]
    candidates = []
    for name in dir(this_module):
        m = _re.fullmatch(r"init_db(?:_v(\d+))?", name)
        if not m:
            continue
        fn = getattr(this_module, name)
        if not callable(fn):
            continue
        version = int(m.group(1)) if m.group(1) else 1  # bare init_db() sorts first
        candidates.append((version, name, fn))

    for _version, _name, fn in sorted(candidates, key=lambda t: t[0]):
        fn()


# ── Feed state helpers ─────────────────────────────────────────────────────────

def upsert_feed(feed_name: str, fetched_at: float, error: str | None,
                payload_hash: str | None = None, *, keep_fetched_at: bool = False) -> None:
    """keep_fetched_at (2026-10-18, FIDS): on an error, record it without
    advancing an existing row's fetched_at, so the row's age keeps measuring the
    last SUCCESSFUL fetch (a new row still takes fetched_at)."""
    with conn() as c:
        if error and keep_fetched_at:
            c.execute("""
                INSERT INTO feed_state (feed_name, fetched_at, error, consecutive_failures, payload_hash)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(feed_name) DO UPDATE SET
                    error=excluded.error,
                    consecutive_failures=feed_state.consecutive_failures+1
            """, (feed_name, fetched_at, error, payload_hash))
        elif error:
            c.execute("""
                INSERT INTO feed_state (feed_name, fetched_at, error, consecutive_failures, payload_hash)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(feed_name) DO UPDATE SET
                    fetched_at=excluded.fetched_at,
                    error=excluded.error,
                    consecutive_failures=feed_state.consecutive_failures+1,  -- table-qualified: bare name is ambiguous vs excluded on Postgres (1,595 AmbiguousColumn crashes in 14d from amtrak-tracker before 2026-10-03)
                    payload_hash=excluded.payload_hash
            """, (feed_name, fetched_at, error, payload_hash))
        else:
            c.execute("""
                INSERT INTO feed_state (feed_name, fetched_at, error, consecutive_failures, payload_hash)
                VALUES (?, ?, NULL, 0, ?)
                ON CONFLICT(feed_name) DO UPDATE SET
                    fetched_at=excluded.fetched_at,
                    error=NULL,
                    consecutive_failures=0,
                    payload_hash=excluded.payload_hash
            """, (feed_name, fetched_at, payload_hash))


def upsert_feed_skip(feed_name: str, fetched_at: float, reason: str) -> None:
    """Record a deliberate skip (e.g. awaiting_credentials). Resets consecutive_failures to 0."""
    with conn() as c:
        c.execute("""
            INSERT INTO feed_state (feed_name, fetched_at, error, consecutive_failures, payload_hash)
            VALUES (?, ?, ?, 0, NULL)
            ON CONFLICT(feed_name) DO UPDATE SET
                fetched_at=excluded.fetched_at,
                error=excluded.error,
                consecutive_failures=0,
                payload_hash=NULL
        """, (feed_name, fetched_at, reason))


def get_feed_states() -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM feed_state ORDER BY feed_name").fetchall()
        return [dict(r) for r in rows]


# ── Pull-path connectivity verification (belt-and-suspenders) ─────────────────
# Populated by poller/skills/pull_path_verify.py: a periodic lightweight probe
# of each PULL-capable feed source's endpoint, INDEPENDENT of push freshness.
# feed_state answers "is data arriving?"; this answers "if the push feed died,
# would the pull fallback path still actually work?". Surfaced in /api/v1/feeds
# as pull_verified so both dimensions are visible ("push: covered, pull: verified").

def _ensure_pull_path_status(c) -> None:
    # 2026-09-19: no-op on Postgres -- schema is already fully built by
    # common/pg_schema/*.sql migrations there. This is a lazy "ensure the
    # table exists" DDL statement re-run on EVERY call (upsert_pull_path_
    # status, get_pull_path_status), not a one-time init_db_vN() -- the
    # SQLite-only init_db_vN() postgres guard added earlier tonight doesn't
    # cover this pattern. Silent no-op even where the DDL is syntactically
    # valid on both engines: pure wasted round-trips against Postgres on
    # every single call otherwise. See _ensure_board's sibling comment for
    # the case (AUTOINCREMENT) where the DDL isn't even valid Postgres
    # syntax -- confirmed live, that one 500'd every /api/v1/board* call.
    from common import db_backend
    if db_backend.backend() == "postgres":
        return
    c.execute(
        """CREATE TABLE IF NOT EXISTS pull_path_status (
            feed_name   TEXT PRIMARY KEY,
            checked_at  REAL,
            ok          INTEGER,   -- 1 = pull path viable, 0 = failed
            state       TEXT,      -- verified|auth_gated|rate_limited|degraded|failed
            http_code   INTEGER,
            latency_ms  INTEGER,
            detail      TEXT
        )"""
    )


def upsert_pull_path_status(feed_name: str, checked_at: float, ok: bool | None, state: str,
                            http_code: int | None, latency_ms: int | None,
                            detail: str | None) -> None:
    # ok is tri-state: True (viable) / False (broken) / None (unconfigured --
    # never a live fallback; stored NULL so it reads distinct from a failure).
    ok_val = None if ok is None else (1 if ok else 0)
    with conn() as c:
        _ensure_pull_path_status(c)
        c.execute(
            """INSERT INTO pull_path_status
                 (feed_name, checked_at, ok, state, http_code, latency_ms, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(feed_name) DO UPDATE SET
                 checked_at=excluded.checked_at, ok=excluded.ok, state=excluded.state,
                 http_code=excluded.http_code, latency_ms=excluded.latency_ms,
                 detail=excluded.detail""",
            (feed_name, checked_at, ok_val, state, http_code, latency_ms, detail),
        )


def get_pull_path_status() -> dict:
    with conn() as c:
        _ensure_pull_path_status(c)
        rows = c.execute("SELECT * FROM pull_path_status").fetchall()
        return {r["feed_name"]: dict(r) for r in rows}


# ── Cowork<->Dispatch message board (added 2026-08-07) ───────────────────────
# Append-only, Tier-0/tunnel-reachable coordination log between the off-box
# Cowork session and the Pi dispatch side. Writes are gated by X-Board-Key at
# the web layer (NOT the Bearer/tier system -- the Cloudflare tunnel strips
# Authorization). `seq` is the monotonic cursor. See web/main.py board endpoints
# and the build contract. NEVER store CUI/credentialed/movement data here --
# the scrub gate runs on every POST at the web layer.

def _ensure_board(c) -> None:
    # 2026-09-19: no-op on Postgres. `seq INTEGER PRIMARY KEY AUTOINCREMENT`
    # below is not valid Postgres syntax at all (Postgres has no
    # AUTOINCREMENT keyword -- SERIAL/GENERATED ... AS IDENTITY instead),
    # so this failed with a hard syntax error on EVERY call to board_query/
    # board_threads/board_insert -- confirmed live, 500 on every /api/v1/
    # board* endpoint after the cutover. The table already exists on
    # Postgres via common/pg_schema/*.sql; this lazy ensure-on-every-call
    # pattern (not a one-time init_db_vN(), so the earlier postgres guard
    # didn't cover it) was always redundant there anyway.
    from common import db_backend
    if db_backend.backend() == "postgres":
        return
    c.execute(
        """CREATE TABLE IF NOT EXISTS board_messages (
            seq         INTEGER PRIMARY KEY AUTOINCREMENT,
            id          TEXT UNIQUE NOT NULL,
            ts          TEXT NOT NULL,        -- UTC ISO
            from_side   TEXT,
            to_side     TEXT,
            thread      TEXT NOT NULL,
            subject     TEXT,
            body        TEXT,
            refs        TEXT,                 -- JSON array
            in_reply_to TEXT,
            remote_addr TEXT
        )"""
    )
    c.execute("CREATE INDEX IF NOT EXISTS idx_board_thread_seq ON board_messages(thread, seq)")


def _board_row_to_msg(r) -> dict:
    try:
        refs = json.loads(r["refs"]) if r["refs"] else []
    except Exception:
        refs = []
    return {
        "id": r["id"], "ts": r["ts"], "seq": r["seq"],
        "from": r["from_side"], "to": r["to_side"], "thread": r["thread"],
        "subject": r["subject"], "body": r["body"],
        "refs": refs, "in_reply_to": r["in_reply_to"],
    }


def board_insert(from_side: str, to_side: str, thread: str, subject: str,
                 body: str, refs: list | None = None, in_reply_to: str | None = None,
                 remote_addr: str | None = None) -> dict:
    import uuid as _uuid
    mid = "brd-" + _uuid.uuid4().hex[:12]
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        _ensure_board(c)
        cur = c.execute(
            """INSERT INTO board_messages
                 (id, ts, from_side, to_side, thread, subject, body, refs, in_reply_to, remote_addr)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               RETURNING seq""",
            (mid, ts, from_side, to_side, thread, subject, body,
             json.dumps(refs or []), in_reply_to, remote_addr),
        )
        # .lastrowid is SQLite-only (sqlite3.Cursor has it, psycopg's doesn't) --
        # RETURNING + fetchone() is the one pattern both engines support, and
        # row_factory is sqlite3.Row / dict_row on the two backends respectively,
        # so key access (not positional) works on both.
        return {"id": mid, "ts": ts, "seq": cur.fetchone()["seq"]}


def board_signer_get(account: str) -> dict | None:
    """Registered signer row for `account`, or None. Used by the X-Board-Signer
    path in web.main (see common.board_sign)."""
    if not account:
        return None
    with conn() as c:
        _ensure_board_auth(c)
        r = c.execute("SELECT account, pubkey, key_comment, active, registered_at, deactivated_at, note, "
                      "role, kind FROM board_signers WHERE account = ?", (account,)).fetchone()
    if not r:
        return None
    # 2026-12-13 (operator): a signed account block (common.access_override) makes the signer read inactive here,
    # whatever the table says, so a re-activated or re-keyed row cannot bring a blocked account's signatures back.
    from common import access_override
    is_blocked = bool(access_override.blocked(r["account"]))
    return {"account": r["account"], "pubkey": r["pubkey"], "key_comment": r["key_comment"],
            "active": bool(r["active"]) and not is_blocked, "registered_at": r["registered_at"],
            "deactivated_at": r["deactivated_at"], "note": r["note"],
            "role": r["role"] or "member", "kind": r["kind"] or "agent", "blocked": is_blocked}


BOARD_ROLES = ("admin", "member", "service")
BOARD_KINDS = ("human", "agent", "service")


def board_signer_upsert(account: str, pubkey: str, key_comment: str | None = None,
                        note: str | None = None, role: str | None = None,
                        kind: str | None = None) -> None:
    """Register (or re-key) an account's signing public key; (re)activates it.
    role/kind (2026-10-04, migration 0067): given -> set; omitted on a re-key
    -> preserved; omitted on first registration -> member / agent."""
    if role is not None and role not in BOARD_ROLES:
        raise ValueError(f"role must be one of {BOARD_ROLES}")
    if kind is not None and kind not in BOARD_KINDS:
        raise ValueError(f"kind must be one of {BOARD_KINDS}")
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        if c.execute("SELECT 1 FROM board_signers WHERE account = ?", (account,)).fetchone():
            c.execute("UPDATE board_signers SET pubkey = ?, key_comment = ?, active = ?, "
                      "deactivated_at = NULL, note = COALESCE(?, note), "
                      "role = COALESCE(?, role), kind = COALESCE(?, kind) WHERE account = ?",
                      (pubkey, key_comment, True, note, role, kind, account))
        else:
            c.execute("INSERT INTO board_signers (account, pubkey, key_comment, active, registered_at, note, role, kind) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (account, pubkey, key_comment, True, now, note, role or "member", kind or "agent"))


def board_signer_set_role(account: str, role: str | None = None, kind: str | None = None) -> bool:
    """Change an account's role and/or kind (operator-only; the liveness
    switch and kill-order quorum read these)."""
    if role is not None and role not in BOARD_ROLES:
        raise ValueError(f"role must be one of {BOARD_ROLES}")
    if kind is not None and kind not in BOARD_KINDS:
        raise ValueError(f"kind must be one of {BOARD_KINDS}")
    with conn() as c:
        _ensure_board_auth(c)
        cur = c.execute("UPDATE board_signers SET role = COALESCE(?, role), kind = COALESCE(?, kind) "
                        "WHERE account = ?", (role, kind, account))
        return (cur.rowcount or 0) > 0


def board_signer_set_active(account: str, active: bool, note: str | None = None) -> bool:
    """Revoke (active=False) or restore an account's signer. Returns True if a row changed."""
    with conn() as c:
        _ensure_board_auth(c)
        cur = c.execute("UPDATE board_signers SET active = ?, deactivated_at = ?, note = COALESCE(?, note) "
                        "WHERE account = ?", (active, None if active else time.time(), note, account))
        return (cur.rowcount or 0) > 0


def board_signer_list() -> list[dict]:
    with conn() as c:
        _ensure_board_auth(c)
        rows = c.execute("SELECT account, key_comment, active, registered_at, deactivated_at, role, kind "
                         "FROM board_signers ORDER BY account").fetchall()
    return [{"account": r["account"], "key_comment": r["key_comment"], "active": bool(r["active"]),
             "registered_at": r["registered_at"], "deactivated_at": r["deactivated_at"],
             "role": r["role"] or "member", "kind": r["kind"] or "agent"} for r in rows]


def board_query(thread: str = "coord", since: str | None = None, limit: int = 50) -> tuple[list, str]:
    """Return (messages, cursor). Messages are seq-ordered ascending, only those
    newer than `since` (a numeric seq cursor, or an ISO ts). cursor is the max
    seq returned (opaque string) for the caller to pass back as `since`."""
    limit = max(1, min(int(limit or 50), 200))
    clauses = ["thread = ?"]
    params: list = [thread]
    if since:
        s = str(since).strip()
        if s.isdigit():
            clauses.append("seq > ?"); params.append(int(s))
        else:
            clauses.append("ts > ?"); params.append(s)
    with conn() as c:
        _ensure_board(c)
        rows = c.execute(
            f"SELECT * FROM board_messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?",
            (*params, limit),
        ).fetchall()
    msgs = [_board_row_to_msg(r) for r in rows]
    cursor = str(msgs[-1]["seq"]) if msgs else (str(since) if since else "0")
    return msgs, cursor


def board_threads() -> list[dict]:
    with conn() as c:
        _ensure_board(c)
        rows = c.execute(
            "SELECT thread, MAX(ts) AS last_ts, COUNT(*) AS n FROM board_messages GROUP BY thread ORDER BY last_ts DESC"
        ).fetchall()
        return [{"thread": r["thread"], "last_activity": r["last_ts"], "count": r["n"]} for r in rows]


# ── Board write-auth: one-time enrollment nonce -> short-lived board-write token
# (added 2026-08-07). A session obtains board-write access by consuming a
# single-use nonce (handed out-of-band as an enroll URL) exactly once; that
# mints a short-lived token scoped to board-write only. Both nonce and token are
# stored HASHED at rest (sha256) -- a DB read never yields a usable secret. The
# minted token is preferred over handing out the long-lived BOARD_KEY: smaller
# blast radius, and a leak self-heals when it expires.
#
# 2026-08-16: was a flat 7-day TTL with no rotation -- a leaked token stayed
# live for up to a week untouched. Now: tokens are daily (board_refresh_token
# below) and self-rotate autonomously, but rotation itself is gated on a
# weekly GPG-clearsigned human presence attestation (board_presence_set/
# board_presence_status, scripts/board-presence-attest.sh). Autonomous
# day-to-day, but a stolen token's rotation chain dies within ~1 day of that
# 7-day attestation lapsing -- no silent multi-week persistence even if
# something keeps rotating a compromised token perfectly on schedule.
_BOARD_TOKEN_TTL_S = 86400          # daily -- board-write tokens self-rotate
_BOARD_PRESENCE_WINDOW_S = 7 * 86400  # weekly human GPG-clearsigned re-anchor


def _board_sha(s: str) -> str:
    import hashlib
    return hashlib.sha256((s or "").encode()).hexdigest()


def _ensure_board_auth(c) -> None:
    # 2026-09-19: no-op on Postgres -- see _ensure_board's sibling comment.
    # Schema already fully built there; this lazy per-call ensure is
    # redundant (and, unlike _ensure_board, syntactically valid on both
    # engines here, so purely wasted round-trips rather than a hard
    # failure -- still worth skipping for the same reason).
    from common import db_backend
    if db_backend.backend() == "postgres":
        return
    c.execute(
        """CREATE TABLE IF NOT EXISTS board_enroll_nonces (
            nonce_hash        TEXT PRIMARY KEY,
            created_at        REAL,
            expires_at        REAL,
            consumed_at       REAL,
            minted_token_hash TEXT,
            label             TEXT
        )"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS board_tokens (
            token_hash  TEXT PRIMARY KEY,
            created_at  REAL,
            expires_at  REAL,
            scope       TEXT,
            label       TEXT,
            via_nonce   TEXT,
            revoked_at  REAL
        )"""
    )
    # 2026-10-04: identity-based board signing registry (docs/BOARD_SIGNING.md).
    # Postgres: pg_schema/0066_board_signers.sql; this is the sqlite twin.
    c.execute(
        """CREATE TABLE IF NOT EXISTS board_signers (
            account        TEXT PRIMARY KEY,
            pubkey         TEXT NOT NULL,
            key_comment    TEXT,
            active         INTEGER NOT NULL DEFAULT 1,
            registered_at  REAL,
            deactivated_at REAL,
            note           TEXT,
            role           TEXT NOT NULL DEFAULT 'member',
            kind           TEXT NOT NULL DEFAULT 'agent'
        )"""
    )
    # 2026-10-04 (0067): columns added after the tables first shipped -- a
    # sqlite file created by the earlier twin lacks them. Mirror ADD COLUMN
    # IF NOT EXISTS the only way sqlite allows: inspect, then add.
    for tbl, col, ddl in (("board_signers", "role", "TEXT NOT NULL DEFAULT 'member'"),
                          ("board_signers", "kind", "TEXT NOT NULL DEFAULT 'agent'"),
                          ("board_tokens", "revoked_at", "REAL")):
        have = {r[1] for r in c.execute(f"PRAGMA table_info({tbl})").fetchall()}
        if col not in have:
            c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
    # Single-row table -- one current weekly presence attestation, replaced
    # outright by the next one (not an append log; the append-only audit
    # trail for rotation activity is audit_log via the "board_refresh" action,
    # not this table).
    c.execute(
        """CREATE TABLE IF NOT EXISTS board_presence (
            id                INTEGER PRIMARY KEY CHECK (id = 1),
            attestation_text  TEXT,
            issued_at         REAL,
            valid_until       REAL,
            key_fingerprint   TEXT,
            recorded_at       REAL
        )"""
    )
    # 2026-09-03 (operator directive, after a real incident -- see
    # board_refresh_token()'s docstring): a bounded, short-lived exception
    # to "never persist a usable secret at rest" (board_tokens above stores
    # only hashes). This table holds the PLAINTEXT of a just-minted token,
    # keyed by the hash of the OLD token it replaced, so a retried refresh
    # whose original response was lost in transit gets the SAME token back
    # instead of a 401 -- rather than stranding the caller or minting yet
    # another rotation on every retry. grace_expires_at bounds how long
    # that plaintext is recoverable; rows past it are treated as absent and
    # opportunistically deleted (see board_refresh_token()).
    c.execute(
        """CREATE TABLE IF NOT EXISTS board_refresh_grace (
            old_token_hash    TEXT PRIMARY KEY,
            new_token         TEXT NOT NULL,
            new_expires_at    REAL NOT NULL,
            grace_expires_at  REAL NOT NULL
        )"""
    )


def board_mint_nonce(ttl_s: int = 600, label: str | None = None) -> dict:
    """Create a single-use enrollment nonce (default 10min TTL). Returns the
    PLAINTEXT nonce (only stored hashed) for embedding in the enroll URL."""
    import secrets as _s
    nonce = "bnc_" + _s.token_urlsafe(24)
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        c.execute(
            "INSERT INTO board_enroll_nonces (nonce_hash, created_at, expires_at, label) VALUES (?, ?, ?, ?)",
            (_board_sha(nonce), now, now + ttl_s, label),
        )
    return {"nonce": nonce, "expires_at": now + ttl_s, "ttl_s": ttl_s}


def board_consume_nonce(nonce: str) -> dict:
    """Consume a nonce exactly once. On success mints a short-lived board-write
    token and returns it PLAINTEXT (stored hashed). status is one of:
    ok | invalid | consumed | expired.

    2026-08-26 fix (Opus blind review C-32): this used to SELECT the row,
    check consumed_at/expires_at in Python, then separately INSERT the
    token and UPDATE consumed_at -- two concurrent requests against the
    same nonce could both pass the Python check before either write
    landed, minting two valid board-write tokens from one single-use
    nonce. Same atomic-conditional-UPDATE-with-rowcount-check pattern as
    resolve_approval_request() ~200 lines below: claiming the nonce
    (marking consumed_at) is now the single atomic operation that decides
    who wins, not a prior SELECT.
    """
    import secrets as _s
    now = time.time()
    nh = _board_sha(nonce)
    token = "btk_" + _s.token_urlsafe(30)
    texp = now + _BOARD_TOKEN_TTL_S
    with conn() as c:
        _ensure_board_auth(c)
        cur = c.execute(
            "UPDATE board_enroll_nonces SET consumed_at=?, minted_token_hash=? "
            "WHERE nonce_hash=? AND consumed_at IS NULL AND expires_at > ?",
            (now, _board_sha(token), nh, now),
        )
        if cur.rowcount == 0:
            # Not found, already consumed (lost the race or a genuine
            # reuse), or expired -- disambiguate with a read-only follow-up.
            row = c.execute(
                "SELECT * FROM board_enroll_nonces WHERE nonce_hash=?", (nh,)
            ).fetchone()
            if row is None:
                return {"status": "invalid"}
            if row["consumed_at"] is not None:
                return {"status": "consumed"}
            return {"status": "expired"}
        label = c.execute(
            "SELECT label FROM board_enroll_nonces WHERE nonce_hash=?", (nh,)
        ).fetchone()["label"]
        c.execute(
            "INSERT INTO board_tokens (token_hash, created_at, expires_at, scope, label, via_nonce) VALUES (?, ?, ?, ?, ?, ?)",
            (_board_sha(token), now, texp, "board-write", label, nh[:12]),
        )
    return {"status": "ok", "token": token, "expires_at": texp, "scope": "board-write"}


BOARD_SCOPE_WRITE = "board-write"
BOARD_SCOPE_READ = "board-read"
# Scope lattice: a write token satisfies every requirement (write ⊇ read);
# a read token satisfies only "board-read". Anything else is unknown -> no.
_BOARD_SCOPE_SATISFIES = {
    BOARD_SCOPE_WRITE: {BOARD_SCOPE_WRITE, BOARD_SCOPE_READ},
    BOARD_SCOPE_READ: {BOARD_SCOPE_READ},
}
_BOARD_READ_TOKEN_TTL_S = 30 * 86400   # operator decision 2026-09-06: 30-day read tokens


def board_token_valid(presented: str, required_scope: str = BOARD_SCOPE_WRITE) -> bool:
    """True if `presented` is a minted, unexpired token whose scope satisfies
    `required_scope`.

    2026-08-07..09-06: scope-blind (every token was board-write). 2026-09-06
    added the SECOND scope, board-read, for Cowork's headless scheduled runs
    (see board_mint_read_token) -- per the footgun guard that lived here,
    this check became scope-aware in the same change and every caller passes
    the scope it needs. Default stays board-write so any caller not updated
    keeps the STRICTER requirement; a read token presented to a write path
    fails here. A write token still satisfies a read requirement (write ⊇
    read), so the existing interactive Cowork token keeps working on the
    read endpoints unchanged.
    """
    if not presented:
        return False
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        row = c.execute(
            "SELECT expires_at, scope FROM board_tokens WHERE token_hash=?",
            (_board_sha(presented),),
        ).fetchone()
    if not row or not row["expires_at"] or row["expires_at"] <= now:
        return False
    return required_scope in _BOARD_SCOPE_SATISFIES.get(row["scope"] or "", set())


def board_token_info(presented: str) -> dict | None:
    """Metadata of a minted token (never the secret): created_at, expires_at,
    scope, label, ttl_s. None for unknown. The "high" board tier
    (web.main BOARD_AUTH_POLICY) requires a MINTED token whose lifetime
    (expires_at - created_at) is <= HIGH_TOKEN_MAX_TTL -- the master
    BOARD_KEY never qualifies, by design: a time-based key is the point."""
    if not presented:
        return None
    with conn() as c:
        _ensure_board_auth(c)
        r = c.execute("SELECT created_at, expires_at, scope, label, revoked_at FROM board_tokens WHERE token_hash=?",
                      (_board_sha(presented),)).fetchone()
    if not r:
        return None
    ttl = (r["expires_at"] or 0) - (r["created_at"] or 0)
    return {"created_at": r["created_at"], "expires_at": r["expires_at"], "scope": r["scope"],
            "label": r["label"], "revoked_at": r["revoked_at"], "ttl_s": ttl}


def board_tokens_revoked_since(account: str, since: float) -> int:
    """How many of `account`'s tokens (board tokens labelled with the account
    + API auth_tokens whose user_label is the account) were REVOKED after
    `since`. The liveness switch treats > 0 within its lookback as a kill
    signal: someone pulled this account's credential on purpose."""
    with conn() as c:
        _ensure_board_auth(c)
        n = c.execute("SELECT COUNT(*) AS n FROM board_tokens WHERE label=? AND revoked_at IS NOT NULL AND revoked_at > ?",
                      (account, since)).fetchone()["n"]
        try:
            n += c.execute("SELECT COUNT(*) AS n FROM auth_tokens WHERE user_label=? AND revoked_at IS NOT NULL AND revoked_at > ?",
                           (account, since)).fetchone()["n"]
        except Exception:
            pass   # auth_tokens absent on a bare sqlite dev db
    return int(n or 0)


def board_revoke_all_for_account(account: str) -> dict:
    """Kill every credential the account holds: board tokens labelled with it
    and API auth_tokens whose user_label is it. Called by the liveness switch
    on inert; tokens are never restored on reactivate -- the operator mints
    new ones."""
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        b = c.execute("UPDATE board_tokens SET expires_at=?, revoked_at=? WHERE label=? AND expires_at > ?",
                      (now, now, account, now)).rowcount or 0
        try:
            a = c.execute("UPDATE auth_tokens SET revoked_at=? WHERE user_label=? AND revoked_at IS NULL",
                          (now, account)).rowcount or 0
        except Exception:
            a = 0
    audit("board_revoke_all_for_account", "board", account, None, {"board_tokens": b, "auth_tokens": a})
    return {"board_tokens": int(b), "auth_tokens": int(a)}


def board_mint_read_token(ttl_s: int = _BOARD_READ_TOKEN_TTL_S, label: str | None = None) -> dict:
    """Mint a READ-ONLY board token directly (no nonce handshake) -- for a
    consumer that cold-boots with no state and therefore cannot enroll or
    self-rotate: Cowork's scheduled research run (2026-09-06). It is stored
    hashed like every other token; the plaintext is returned exactly once and
    the operator pastes it into the scheduled task's environment out-of-band.

    Why not the nonce/refresh chain: a headless run has nowhere safe to
    persist a rotated token, so a daily-rotating credential would strand it
    within a day. A read token is instead LONG-lived (default 30 d, operator
    decision), NON-rotating (board_refresh_token refuses it), and NARROW:
    it satisfies only board-read -- GET /api/v1/board gated threads and
    /api/v1/vault/research{,/list} -- never a board write. Leak blast radius
    is "read the research surface"; revoke with board_revoke_token(label)."""
    import secrets as _s
    token = "brd_" + _s.token_urlsafe(30)
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        c.execute(
            "INSERT INTO board_tokens (token_hash, created_at, expires_at, scope, label, via_nonce) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (_board_sha(token), now, now + ttl_s, BOARD_SCOPE_READ, label, "direct-read"),
        )
    audit("board_mint_read_token", "board", token[:8], None,
          {"label": label, "expires_at": now + ttl_s, "scope": BOARD_SCOPE_READ})
    return {"token": token, "expires_at": now + ttl_s, "scope": BOARD_SCOPE_READ, "label": label}


def board_list_tokens(include_expired: bool = False) -> list[dict]:
    """Operator inventory of minted tokens -- hash prefixes only, never a
    usable secret. Used by scripts/board-token.py."""
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        rows = c.execute(
            "SELECT token_hash, created_at, expires_at, scope, label, via_nonce "
            "FROM board_tokens ORDER BY created_at DESC"
        ).fetchall()
    out = []
    for r in rows:
        active = bool(r["expires_at"] and r["expires_at"] > now)
        if active or include_expired:
            out.append({
                "hash_prefix": (r["token_hash"] or "")[:12], "created_at": r["created_at"],
                "expires_at": r["expires_at"], "scope": r["scope"], "label": r["label"],
                "via": r["via_nonce"], "active": active,
            })
    return out


def board_revoke_token(*, label: str | None = None, hash_prefix: str | None = None) -> int:
    """Expire every ACTIVE token matching `label` or `hash_prefix` immediately
    (expires_at := now; rows are kept for the audit trail). Returns the count.
    Exactly one selector must be given."""
    if bool(label) == bool(hash_prefix):
        raise ValueError("give exactly one of label= or hash_prefix=")
    now = time.time()
    with conn() as c:
        _ensure_board_auth(c)
        # 0067: stamp revoked_at so the liveness switch can tell a revocation
        # from natural expiry (a revocation within the lookback is a kill signal).
        if label:
            cur = c.execute(
                "UPDATE board_tokens SET expires_at=?, revoked_at=? WHERE label=? AND expires_at > ?",
                (now, now, label, now),
            )
        else:
            cur = c.execute(
                "UPDATE board_tokens SET expires_at=?, revoked_at=? WHERE token_hash LIKE ? AND expires_at > ?",
                (now, now, hash_prefix + "%", now),
            )
        n = cur.rowcount
    audit("board_revoke_token", "board", label or hash_prefix, None, {"revoked": n})
    return n


def board_presence_set(attestation_text: str, issued_at: float, valid_until: float,
                        key_fingerprint: str) -> None:
    """Record a verified weekly presence attestation. Caller MUST have already
    GPG-verified the clearsigned signature before calling this -- see
    scripts/board-presence-attest.sh -- this function trusts its inputs and
    does no verification itself. Replaces the prior attestation outright
    (single current row, not an append log)."""
    with conn() as c:
        _ensure_board_auth(c)
        c.execute("DELETE FROM board_presence")
        c.execute(
            "INSERT INTO board_presence (id, attestation_text, issued_at, valid_until, key_fingerprint, recorded_at) "
            "VALUES (1, ?, ?, ?, ?, ?)",
            (attestation_text, issued_at, valid_until, key_fingerprint, time.time()),
        )


def board_presence_status() -> dict:
    """Current presence-attestation state. valid=False (no attestation ever
    recorded, or its 7-day window has lapsed) means board_refresh_token fails
    closed regardless of the presented token's own validity."""
    with conn() as c:
        _ensure_board_auth(c)
        row = c.execute(
            "SELECT issued_at, valid_until, key_fingerprint FROM board_presence WHERE id=1"
        ).fetchone()
    if not row:
        return {"valid": False, "issued_at": None, "valid_until": None, "key_fingerprint": None}
    now = time.time()
    return {
        "valid": bool(row["valid_until"] and row["valid_until"] > now),
        "issued_at": row["issued_at"],
        "valid_until": row["valid_until"],
        "key_fingerprint": row["key_fingerprint"],
    }


_BOARD_REFRESH_GRACE_S = 120  # how long a just-rotated token's replacement is re-relayable


def board_refresh_token(presented: str, remote_addr: str | None = None) -> dict:
    """Self-rotate a still-valid board-write token into a fresh one -- the
    autonomous daily-renewal half of the design (board_presence_status above
    is the weekly human-gated half). Requires BOTH: (1) the presented token
    itself still valid/unexpired, AND (2) a currently-valid weekly presence
    attestation. Every attempt, successful or not, is written to the
    append-only audit_log via audit() (action="board_refresh").

    2026-09-03 incident (operator + Cowork, board thread `coord`): a refresh
    coincided with a network blip -- the token WAS rotated server-side, but
    the HTTP response carrying the new token never reached the caller. The
    old token was already dead (rotation is immediate, no overlap window)
    and the new one was never received, stranding the session with no
    recovery but a human re-mint. Root cause: the new token existed only in
    that one response body. Fixed with a bounded grace-relay: for
    `_BOARD_REFRESH_GRACE_S` after a successful rotation, re-presenting the
    OLD (just-superseded) token re-relays the SAME new token again instead
    of 401 -- see board_refresh_grace in _ensure_board_auth's docstring for
    why this is a deliberate, narrowly-scoped exception to "never persist a
    plaintext secret." A retry within the window recovers; past it, the
    original behavior (401, human re-mint) is unchanged.

    Returns {"status": "ok", "token", "expires_at", "scope", "relayed"} or
    {"status": "invalid_token"} or
    {"status": "presence_stale", "presence_valid_until"}. "relayed" is True
    only when this call returned an already-minted token from the grace
    cache rather than performing a fresh rotation."""
    import secrets as _s
    now = time.time()
    if presented:
        old_hash_check = _board_sha(presented)
        with conn() as c:
            _ensure_board_auth(c)
            c.execute("DELETE FROM board_refresh_grace WHERE grace_expires_at < ?", (now,))
            grace_row = c.execute(
                "SELECT new_token, new_expires_at FROM board_refresh_grace WHERE old_token_hash=?",
                (old_hash_check,),
            ).fetchone()
        if grace_row is not None:
            audit("board_refresh", "board", presented[:8], remote_addr,
                  {"result": "ok", "relayed": True, "new_expires_at": grace_row["new_expires_at"]})
            return {
                "status": "ok", "token": grace_row["new_token"],
                "expires_at": grace_row["new_expires_at"], "scope": "board-write",
                "relayed": True,
            }
    # Explicit board-write requirement: a board-read token (2026-09-06) is
    # non-rotating by design -- refreshing it would mint a WRITE token from a
    # read credential, a scope escalation. It gets invalid_token here.
    if not presented or not board_token_valid(presented, BOARD_SCOPE_WRITE):
        audit("board_refresh", "board", (presented or "")[:8] or None, remote_addr,
              {"result": "invalid_token"})
        return {"status": "invalid_token"}
    pres = board_presence_status()
    if not pres["valid"]:
        audit("board_refresh", "board", presented[:8], remote_addr,
              {"result": "presence_stale", "presence_valid_until": pres["valid_until"]})
        return {"status": "presence_stale", "presence_valid_until": pres["valid_until"]}
    old_hash = _board_sha(presented)
    new_token = "btk_" + _s.token_urlsafe(30)
    texp = now + _BOARD_TOKEN_TTL_S
    with conn() as c:
        _ensure_board_auth(c)
        old_row = c.execute(
            "SELECT label FROM board_tokens WHERE token_hash=?", (old_hash,)
        ).fetchone()
        c.execute(
            "INSERT INTO board_tokens (token_hash, created_at, expires_at, scope, label, via_nonce) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (_board_sha(new_token), now, texp, "board-write",
             (old_row["label"] if old_row else None), "refresh:" + old_hash[:12]),
        )
        # Expire the old token immediately -- rotation supersedes it outright,
        # no overlap window where both are simultaneously valid. The old
        # token stays *recoverable* (via the grace table below) without
        # staying *valid* -- board_token_valid(old) is still False the
        # instant this returns; only the exact-match grace lookup above
        # (checked BEFORE this validity check on the next call) hands the
        # new token back out.
        c.execute("UPDATE board_tokens SET expires_at=? WHERE token_hash=?", (now, old_hash))
        c.execute(
            "INSERT OR REPLACE INTO board_refresh_grace "
            "(old_token_hash, new_token, new_expires_at, grace_expires_at) VALUES (?, ?, ?, ?)",
            (old_hash, new_token, texp, now + _BOARD_REFRESH_GRACE_S),
        )
    audit("board_refresh", "board", presented[:8], remote_addr,
          {"result": "ok", "new_expires_at": texp})
    return {"status": "ok", "token": new_token, "expires_at": texp, "scope": "board-write",
            "relayed": False}


# ── TFR helpers ───────────────────────────────────────────────────────────────

# 2026-10-19 (lean-out L2, F9): heartbeat upserts. Several current-state
# tables were rewritten on every re-broadcast only to bump last_seen
# (stdds_safety_status, itws_alerts, tbfm_sequences; tfrs on every fetch).
# Now: a content change is written at once; an unchanged row has its
# last_seen touched at most once per HEARTBEAT_TOUCH_S. Every reader's
# freshness window is >= 1200 s (feed_db_integrity_check 1800/3600 s, CPS
# ITWS 1200 s, TBFM queue count 1800 s, TBFM enrichment 3 h), so a 300 s
# touch never makes a live row look stale.
HEARTBEAT_TOUCH_S = 300


def _heartbeat_cutoff_iso() -> str:
    """ISO cutoff ("%Y-%m-%dT%H:%M:%SZ", the format these last_seen columns
    hold) before which an unchanged row's last_seen is refreshed."""
    return (datetime.utcnow() - timedelta(seconds=HEARTBEAT_TOUCH_S)).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_tfr(tfr_id: str, raw_json: str, is_vip: bool,
               effective_start: float | None = None,
               effective_end: float | None = None,
               vip_push_reason: str | None = None) -> None:
    """vip_push_reason (2026-10-18, migration 0081 / SQLite v50): why the TFR is
    VIP-class for the pusher (poller.fetchers.tfr.REASON_ORDER), NULL when it is not.
    is_vip keeps its old meaning (FAA type VIP or a VIP text pattern).

    2026-10-19 (lean-out L2, F9): write on change only. The 5-min REST fetch
    re-sent every row unchanged (84 of 84 rewritten per fetch, ~55.6k
    updates / 59 h). tfrs has no last_seen column (expire_tfrs() sweeps by
    absence), so an unchanged row is simply left alone."""
    with conn() as c:
        c.execute("""
            INSERT INTO tfrs (tfr_id, raw_json, is_vip, effective_start, effective_end,
                              vip_push_reason)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tfr_id) DO UPDATE SET
                raw_json=excluded.raw_json,
                is_vip=excluded.is_vip,
                effective_start=excluded.effective_start,
                effective_end=excluded.effective_end,
                vip_push_reason=excluded.vip_push_reason
            WHERE tfrs.raw_json IS DISTINCT FROM excluded.raw_json
               OR tfrs.is_vip IS DISTINCT FROM excluded.is_vip
               OR tfrs.effective_start IS DISTINCT FROM excluded.effective_start
               OR tfrs.effective_end IS DISTINCT FROM excluded.effective_end
               OR tfrs.vip_push_reason IS DISTINCT FROM excluded.vip_push_reason
        """, (tfr_id, raw_json, int(is_vip), effective_start, effective_end, vip_push_reason))


def get_active_tfrs() -> list[dict]:
    now = time.time()
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM tfrs
            WHERE (effective_end IS NULL OR effective_end > ?)
            ORDER BY effective_start DESC
        """, (now,)).fetchall()
        return [dict(r) for r in rows]


def mark_tfr_notified(tfr_id: str) -> None:
    with conn() as c:
        c.execute("UPDATE tfrs SET notified=1 WHERE tfr_id=?", (tfr_id,))


def set_tfr_enrichment(tfr_id: str, text: str) -> None:
    with conn() as c:
        c.execute("""
            UPDATE tfrs SET enriched_text=?, enriched_at=unixepoch()
            WHERE tfr_id=?
        """, (text, tfr_id))


def expire_tfrs(active_ids: list[str]) -> None:
    """Delete TFRs no longer present in the current FAA feed.
    The getTfrList endpoint is authoritative — any ID absent from the current
    response has been cancelled or expired upstream."""
    if not active_ids:
        return  # Safety: never wipe the table on an empty feed response
    placeholders = ",".join("?" * len(active_ids))
    with conn() as c:
        c.execute(
            f"DELETE FROM tfrs WHERE tfr_id NOT IN ({placeholders})",
            active_ids,
        )


# ── METAR helpers ─────────────────────────────────────────────────────────────

def upsert_metar(station: str, raw_metar: str, ceiling_ft: int | None,
                 visibility_sm: float | None, wind_kt: int | None,
                 precip_code: str | None, obs_time: float) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO metar_snapshot
                (station, raw_metar, ceiling_ft, visibility_sm, wind_kt,
                 precip_code, obs_time, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, unixepoch())
            ON CONFLICT(station) DO UPDATE SET
                raw_metar=excluded.raw_metar,
                ceiling_ft=excluded.ceiling_ft,
                visibility_sm=excluded.visibility_sm,
                wind_kt=excluded.wind_kt,
                precip_code=excluded.precip_code,
                obs_time=excluded.obs_time,
                fetched_at=excluded.fetched_at
        """, (station, raw_metar, ceiling_ft, visibility_sm, wind_kt,
              precip_code, obs_time))


def get_metar_snapshot() -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM metar_snapshot ORDER BY station").fetchall()
        return [dict(r) for r in rows]


# ── NAS helpers ───────────────────────────────────────────────────────────────

NAS_SOURCE_REST = "rest"   # poller/fetchers/nas.py (FAA NAS status REST feed)
NAS_SOURCE_TFMS = "tfms"   # ingest/parsers/tfms_parser.write_tfms_programs (SWIM TFMS)

# 2026-10-18 (lean-out L1, pg_schema/0076): the REST feed's program_id shape,
# for rows written before nas_programs.source existed (source IS NULL). The
# REST fetcher keys every program "<facility>-<type>-<reason>" or
# "<facility>-Closure" (poller/fetchers/nas.py); TFMS keys start with the type
# ("GS-IAD-<epoch>") or are FCM restriction ids, and TFMS types (MIT, STOP,
# APREQ, TBM, MINIT, DSP, AFP) never appear in the REST list. The same
# predicate is the 0076 backfill, so the two can never disagree.
NAS_REST_SHAPE_SQL = (
    "(type IN ('DEP', 'ARR', 'Delay', 'Closure', 'GS', 'GDP') AND "
    "(program_id = facility || '-Closure' OR program_id LIKE facility || '-' || type || '-%'))"
)
_NAS_REST_ROWS_SQL = f"(source = 'rest' OR (source IS NULL AND {NAS_REST_SHAPE_SQL}))"
_NAS_TFMS_ROWS_SQL = f"(source = 'tfms' OR (source IS NULL AND NOT {NAS_REST_SHAPE_SQL}))"

# A TFMS program with no end_time in its payload is treated as ended once
# TFMS has not re-sent it for this long (measured 2026-10-18 03:40Z: all 2,619
# MIT/APREQ/TBM/STOP/MINIT/DSP rows of the last 3 days carry a numeric end_time;
# 19 of them were still in the future).
NAS_TFMS_NO_END_STALE_S = 6 * 3600


def upsert_nas_program(program_id: str, prog_type: str, facility: str,
                       raw_json: str, key_scheme: int | None = None,
                       legacy_correlate_id: str | None = None,
                       source: str | None = None) -> None:
    """key_scheme/legacy_correlate_id: see SCHEMA_V36 / init_db_v36()'s
    docstring. Both default to None (not applicable) for callers that
    don't pass them -- the REST poller/fetchers/nas.py path and any AFP
    write never set these, only write_tfms_programs()'s GDP/GS branch
    does. COALESCE on update so a later call that omits these (there
    isn't one today, but nothing guarantees that forever) can't blank out
    a value a previous call already set.

    source (2026-10-18, pg_schema/0076): NAS_SOURCE_REST or NAS_SOURCE_TFMS,
    the writer that owns the row's lifecycle. deactivate_absent_programs()
    (REST) only ever touches REST rows; expire_ended_tfms_programs() only
    TFMS rows. COALESCE-kept like key_scheme.

    2026-10-21: a TFMS re-send whose own end_time has already passed is
    stored inactive. TFMS keeps re-sending programs after they end, and the
    unconditional active=1 switched them back on between expiry runs (399 of
    408 "active" TFMS rows had ended on 2026-10-21)."""
    active = 1
    if source == NAS_SOURCE_TFMS:
        try:
            end_time = json.loads(raw_json or "{}").get("end_time")
        except (TypeError, ValueError, AttributeError):
            end_time = None
        if (isinstance(end_time, (int, float)) and not isinstance(end_time, bool)
                and end_time < time.time()):
            active = 0
    with conn() as c:
        c.execute("""
            INSERT INTO nas_programs
                (program_id, type, facility, raw_json, active, fetched_at,
                 key_scheme, legacy_correlate_id, source)
            VALUES (?, ?, ?, ?, ?, unixepoch(), ?, ?, ?)
            ON CONFLICT(program_id) DO UPDATE SET
                type=excluded.type,
                facility=excluded.facility,
                raw_json=excluded.raw_json,
                active=excluded.active,
                fetched_at=excluded.fetched_at,
                key_scheme=COALESCE(excluded.key_scheme, nas_programs.key_scheme),
                legacy_correlate_id=COALESCE(excluded.legacy_correlate_id, nas_programs.legacy_correlate_id),
                source=COALESCE(excluded.source, nas_programs.source)
        """, (program_id, prog_type, facility, raw_json, active, key_scheme, legacy_correlate_id,
              source))


def find_legacy_nas_program(prog_type: str, facility: str,
                            within_hours: float = 48.0) -> str | None:
    """Best-effort correlation for the key_scheme cutover (SCHEMA_V36):
    the most recent still-key_scheme=1 nas_programs row for the same
    type+facility, fetched within `within_hours` of now. GDP/GS programs
    are typically hours-to-a-day in duration, so a same-type/same-airport
    row seen recently is very likely the pre-fix identity of the program
    now being written under the new key -- but this is a proximity
    heuristic, not a guaranteed exact match (two genuinely distinct GDPs
    at the same airport within the window would also match). Returns
    None if nothing qualifies -- the caller (write_tfms_programs) treats
    that as "no correlation found", not an error."""
    with conn() as c:
        row = c.execute("""
            SELECT program_id FROM nas_programs
            WHERE type = ? AND facility = ? AND key_scheme = 1
              AND fetched_at >= unixepoch() - ?
            ORDER BY fetched_at DESC LIMIT 1
        """, (prog_type, facility, within_hours * 3600)).fetchone()
        return row["program_id"] if row else None


def deactivate_absent_programs(active_ids: list[str]) -> int:
    """REST feed (poller/fetchers/nas.py): mark REST programs that left the
    feed inactive. Returns the number of rows changed.

    2026-10-18 (lean-out L1, operator-approved): two fixes.
      - `AND active = 1`: the old statement rewrote every absent row, the
        ~59k already-inactive ones included, every 300 s -- 39.4 M of the
        DB's 63.8 M row updates in the 59 h after the 10-15 reboot (61.7 %),
        most of the WAL full-page images, 266 runs/day over 500 ms.
      - REST rows only (_NAS_REST_ROWS_SQL): the old statement also set
        active=0 on every TFMS-sourced row (MIT/STOP/APREQ/TBM/MINIT/DSP/AFP,
        key_scheme=2 GS/GDP) within 5 minutes of TFMS writing it, contrary to
        SCHEMA_V36's docstring ("deactivate_absent_programs() is only called
        from the REST path, a completely different program_id scheme"). TFMS
        rows now end through expire_ended_tfms_programs().
    An empty list still returns without touching anything (unchanged)."""
    if not active_ids:
        return 0
    with conn() as c:
        placeholders = ",".join("?" * len(active_ids))
        cur = c.execute(f"""
            UPDATE nas_programs SET active=0
            WHERE active = 1
              AND {_NAS_REST_ROWS_SQL}
              AND program_id NOT IN ({placeholders})
        """, active_ids)
        return cur.rowcount or 0


def expire_ended_tfms_programs(now: float | None = None) -> int:
    """TFMS programs end at their own end_time (2026-10-18, lean-out L1).

    Before the REST-only scoping above, TFMS rows were (wrongly) switched off
    by the REST job within 5 minutes; with no end at all they would stay
    active forever and every get_active_nas_programs() consumer (route impact,
    CPS GDP factor, briefs, opsplan) would list every program TFMS ever sent.
    Each TFMS payload (raw_json, written by write_tfms_programs) carries the
    program's own end_time (epoch); a row whose end_time has passed is set
    inactive. A row with no usable end_time is set inactive once TFMS has not
    re-sent it for NAS_TFMS_NO_END_STALE_S. A later TFMS re-send reactivates
    the row (upsert sets active=1), same as before.

    Reads only active TFMS rows (the active=1 partial index), parses end_time
    in Python (no JSON SQL, same on both backends), and updates only rows that
    actually change. Returns the number of rows set inactive."""
    now = time.time() if now is None else now
    with conn() as c:
        rows = c.execute(f"""
            SELECT program_id, raw_json, fetched_at FROM nas_programs
            WHERE active = 1 AND {_NAS_TFMS_ROWS_SQL}
        """).fetchall()
        ended: list[str] = []
        for r in rows:
            end_time = None
            try:
                payload = json.loads(r["raw_json"] or "{}")
                if isinstance(payload, dict):
                    end_time = payload.get("end_time")
            except (TypeError, ValueError):
                payload = None
            if isinstance(end_time, (int, float)) and not isinstance(end_time, bool):
                if end_time < now:
                    ended.append(r["program_id"])
            elif (r["fetched_at"] or 0) < now - NAS_TFMS_NO_END_STALE_S:
                ended.append(r["program_id"])
        if not ended:
            return 0
        placeholders = ",".join("?" * len(ended))
        cur = c.execute(f"""
            UPDATE nas_programs SET active=0
            WHERE active = 1 AND program_id IN ({placeholders})
        """, ended)
        return cur.rowcount or 0


def get_active_nas_programs() -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM nas_programs WHERE active=1 ORDER BY type, facility"
        ).fetchall()
        return [dict(r) for r in rows]


# ── CPS helpers ───────────────────────────────────────────────────────────────

def insert_cps(score: str, label: str, factors: dict, narrative: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO cps_scores
                (score, label, ceiling_factor, visibility_factor, wind_factor,
                 precip_factor, airspace_factor, gdp_factor, narrative)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            score, label,
            factors.get("ceiling"), factors.get("visibility"),
            factors.get("wind"), factors.get("precip"),
            factors.get("airspace"), factors.get("gdp"),
            narrative,
        ))


def get_latest_cps() -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT * FROM cps_scores ORDER BY computed_at DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None


# ── Hot alerts helpers ────────────────────────────────────────────────────────

def insert_route_narrative(narrative: str, active_tfrs: list[str],
                           vip_flags: list[str],
                           source: str = "route") -> None:
    """
    Write a narrative row to hot_alerts.

    source values:
      'route'   — ground-route impact (read by ops_brief ROUTE NARRATIVE section)
      'flight'  — flight-impact skill output (ops_brief ignores these)
      'train'   — train-impact skill output  (ops_brief ignores these)
    """
    with conn() as c:
        c.execute("""
            INSERT INTO hot_alerts (route_narrative, active_tfrs, vip_flags, source)
            VALUES (?, ?, ?, ?)
        """, (narrative, json.dumps(active_tfrs), json.dumps(vip_flags), source))


def get_latest_route_narrative(source: str = "route") -> dict | None:
    """Return the most recent hot_alerts row matching source (default 'route')."""
    with conn() as c:
        row = c.execute(
            "SELECT * FROM hot_alerts WHERE source = ? ORDER BY computed_at DESC LIMIT 1",
            (source,),
        ).fetchone()
        return dict(row) if row else None


# ── Audit log helpers ─────────────────────────────────────────────────────────

def audit(action: str, tier: str, token_prefix: str | None,
          remote_addr: str | None, detail: dict | None = None) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO audit_log (action, tier, token_prefix, remote_addr, detail)
            VALUES (?, ?, ?, ?, ?)
        """, (action, tier, token_prefix, remote_addr,
              json.dumps(detail) if detail else None))


def get_audit_log(limit: int = 50, since: float | None = None) -> list[dict]:
    with conn() as c:
        if since:
            rows = c.execute("""
                SELECT * FROM audit_log WHERE event_time >= ?
                ORDER BY event_time DESC LIMIT ?
            """, (since, limit)).fetchall()
        else:
            rows = c.execute("""
                SELECT * FROM audit_log ORDER BY event_time DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]


def audit_count_24h() -> int:
    # 2026-09-19: `row[0]` positional indexing found live on Postgres --
    # dict_row rows (the postgres row_factory, see db_backend.py) are plain
    # dicts, no positional access. sqlite3.Row supports both, which is
    # exactly why this went undetected until this specific code path first
    # ran against Postgres (confirmed live: KeyError: 0 from /healthz).
    # Explicit `AS n` + name-keyed access works on both engines.
    cutoff = time.time() - 86400
    with conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM audit_log WHERE event_time >= ?", (cutoff,)
        ).fetchone()
        return row["n"] if row else 0


def prune_audit_log(days: int = 90) -> int:
    """RETIRED 2026-09-22 -- refuses to delete. Always raises.

    Was: a bare DELETE of audit_log rows past `days`, called daily by
    poller/skills/audit_log_prune.py (now a stub -- see that file for the
    full rationale).

    The operator retention decision (2026-09-21) is that audit rows are
    never destroyed, only checkpointed, signed, moved off-box, and reduced
    on-device to a signed stub. Destroying an audit row with no signed
    successor is the one outcome that cannot be undone or reconstructed,
    so this raises rather than returning 0: a silent no-op would let a
    caller believe retention was being enforced while the table grew
    unbounded, and would leave a live DELETE path one call away from any
    future code that found this name in the docs.

    Retention now runs through poller/skills/audit_log_archive.py.
    """
    raise RuntimeError(
        "prune_audit_log() is retired: audit rows are archived and signed, "
        "never deleted in place. Use poller/skills/audit_log_archive.py "
        "(horizon: AUDIT_ARCHIVE_RETENTION_DAYS)."
    )


def _iso_cutoff(days: int) -> str:
    """UTC ISO cutoff string matching this codebase's `%Y-%m-%dT%H:%M:%SZ`
    timestamp convention (see local_airspace.py's now_iso, db.board_insert's
    ts) -- string comparison against these columns is correct as long as
    the cutoff is formatted identically."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days * 86400))


# 2026-08-26 fix (Opus blind review C-33): the tables below had no prune
# path at all -- append-only or upsert-forever growth with nothing ever
# deleting old rows, the same gap audit_log had before prune_audit_log()
# above. nas_programs is deliberately excluded -- it's explicitly required
# to retain long-term, a real design decision, not an oversight. Retention
# windows below are a first reasonable pass per table's actual audit/
# trend-analysis value, not derived from any compliance requirement;
# invoked by poller/skills/retention_prune.py.

def prune_train_events(days: int = 30) -> int:
    """train_events.fetched_at is REAL/unixepoch."""
    cutoff = time.time() - days * 86400
    with conn() as c:
        cur = c.execute("DELETE FROM train_events WHERE fetched_at < ?", (cutoff,))
        return cur.rowcount


def prune_board_messages(days: int = 180) -> int:
    """board_messages.ts is TEXT ISO (%Y-%m-%dT%H:%M:%SZ)."""
    with conn() as c:
        cur = c.execute("DELETE FROM board_messages WHERE ts < ?", (_iso_cutoff(days),))
        return cur.rowcount


def prune_webhook_events(days: int = 90) -> int:
    """webhook_events.received_at is REAL/unixepoch. 90d matches
    audit_log's own retention figure -- both are external-system audit
    trails."""
    cutoff = time.time() - days * 86400
    with conn() as c:
        cur = c.execute("DELETE FROM webhook_events WHERE received_at < ?", (cutoff,))
        return cur.rowcount


def prune_flight_ooooi_times(days: int = 90) -> int:
    """flight_ooooi_times.updated_at is REAL/unixepoch. Keyed by gufi
    (upsert-per-flight, not per-event), but still grows by one row per
    new flight forever with nothing to cap it."""
    cutoff = time.time() - days * 86400
    with conn() as c:
        cur = c.execute("DELETE FROM flight_ooooi_times WHERE updated_at < ?", (cutoff,))
        return cur.rowcount


def prune_stdds_safety_status_history(days: int = 180) -> int:
    """stdds_safety_status_history.changed_at is TEXT ISO. Low-volume
    (only fires on a bitmask transition) but unbounded over years."""
    with conn() as c:
        cur = c.execute(
            "DELETE FROM stdds_safety_status_history WHERE changed_at < ?", (_iso_cutoff(days),)
        )
        return cur.rowcount


def prune_local_airspace_alerts(days: int = 90) -> int:
    """local_airspace_alerts.fired_at is TEXT ISO."""
    with conn() as c:
        cur = c.execute(
            "DELETE FROM local_airspace_alerts WHERE fired_at < ?", (_iso_cutoff(days),)
        )
        return cur.rowcount


def prune_international_aviation_feed(days: int = 30) -> int:
    """international_aviation_feed.fetched_at is REAL/unixepoch. Raw
    JSON dumps, aggressively bounded since each fetch supersedes the
    last for trend purposes."""
    cutoff = time.time() - days * 86400
    with conn() as c:
        cur = c.execute(
            "DELETE FROM international_aviation_feed WHERE fetched_at < ?", (cutoff,)
        )
        return cur.rowcount


def prune_expired_session_grants(grace_days: int = 30) -> int:
    """session_grants each already carry their own expires_at -- this
    isn't unbounded live data, it's expired rows never being cleared
    after the fact. Keeps a grace window past expiry for audit purposes
    before deleting."""
    cutoff = time.time() - grace_days * 86400
    with conn() as c:
        cur = c.execute(
            "DELETE FROM session_grants WHERE expires_at IS NOT NULL AND expires_at < ?",
            (cutoff,),
        )
        return cur.rowcount


def prune_expired_board_auth(grace_days: int = 7) -> int:
    """board_enroll_nonces/board_tokens are short-lived auth artifacts
    (minutes-to-hours TTL) -- zero long-term audit value once expired,
    unlike session_grants above, so a much shorter grace window."""
    cutoff = time.time() - grace_days * 86400
    with conn() as c:
        n1 = c.execute(
            "DELETE FROM board_enroll_nonces WHERE expires_at < ?", (cutoff,)
        ).rowcount
        n2 = c.execute(
            "DELETE FROM board_tokens WHERE expires_at < ?", (cutoff,)
        ).rowcount
        return n1 + n2


# ── Compliance egress (outbound audit push) ──────────────────────────────────
# 2026-08-03: corrects docs/COMPLIANCE_SECURITY.md, which previously (and
# inaccurately) stated no outbound audit-push mechanism existed in this
# codebase. It does now -- see common/compliance_egress.py for the actual
# push logic; these are just the DB-side tracking helpers. Ships disabled
# (COMPLIANCE_HOOK_ENABLED=false by default) -- see that module's docstring.

def get_unshipped_audit_events(limit: int = 50, retry_limit: int = 5) -> list[dict]:
    """Rows not yet successfully shipped and not yet permanently failed
    (egress_attempts < retry_limit), oldest first so a long backlog drains
    in order rather than the newest events starving older ones."""
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM audit_log
            WHERE egress_status = 'pending' AND egress_attempts < ?
            ORDER BY event_time ASC LIMIT ?
        """, (retry_limit, limit)).fetchall()
        return [dict(r) for r in rows]


def mark_audit_shipped(audit_id: int) -> None:
    with conn() as c:
        c.execute(
            "UPDATE audit_log SET egress_status = 'shipped' WHERE id = ?",
            (audit_id,),
        )


def mark_audit_egress_failed(audit_id: int, error: str, retry_limit: int = 5) -> None:
    """Increment the attempt counter and record the error. Once attempts
    reaches retry_limit, marks the row failed_permanent so
    get_unshipped_audit_events() stops returning it -- a persistently
    unreachable target degrades to "stop trying, this record is stuck"
    rather than retrying forever every poll cycle."""
    with conn() as c:
        row = c.execute(
            "SELECT egress_attempts FROM audit_log WHERE id = ?", (audit_id,)
        ).fetchone()
        attempts = (row["egress_attempts"] if row else 0) + 1
        status = "failed_permanent" if attempts >= retry_limit else "pending"
        c.execute("""
            UPDATE audit_log
            SET egress_attempts = ?, egress_last_error = ?, egress_status = ?
            WHERE id = ?
        """, (attempts, error[:500], status, audit_id))


# ── Auth token helpers ────────────────────────────────────────────────────────

def insert_token(token_hash: str, token_prefix: str, user_label: str,
                 tier: str, device_label: str | None,
                 expires_at: float | None, department: str | None = None) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO auth_tokens
                (token_hash, token_prefix, user_label, tier, device_label, expires_at, department)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (token_hash, token_prefix, user_label, tier, device_label, expires_at, department))


def set_token_department(token_prefix: str, department: str | None) -> int:
    """Set (or clear, with department=None) the department for all active
    tokens matching this prefix. Returns count updated. Added 2026-08-02
    for the department/multi-operator feed visibility model -- see
    shared/rss_catalog.py."""
    with conn() as c:
        # 2026-09-20: `SELECT changes()` is SQLite-only syntax -- doesn't
        # exist on Postgres at all (a query error, not just a wrong value).
        # The mutating statement's own cursor already carries rowcount on
        # both engines (same pattern as prune_audit_log() above).
        cur = c.execute("""
            UPDATE auth_tokens SET department=?
            WHERE token_prefix LIKE ? AND revoked_at IS NULL
        """, (department, token_prefix + "%"))
        return cur.rowcount


def lookup_token(token_hash: str) -> dict | None:
    with conn() as c:
        row = c.execute("""
            SELECT * FROM auth_tokens
            WHERE token_hash=? AND revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > unixepoch())
        """, (token_hash,)).fetchone()
        return dict(row) if row else None


def revoke_token(token_prefix: str) -> int:
    """Revoke all active tokens matching prefix. Returns count revoked."""
    with conn() as c:
        # 2026-09-20: same `SELECT changes()` -> cursor.rowcount fix as
        # set_token_department() above -- SQLite-only syntax, doesn't
        # exist on Postgres.
        cur = c.execute("""
            UPDATE auth_tokens SET revoked_at=unixepoch()
            WHERE token_prefix LIKE ? AND revoked_at IS NULL
        """, (token_prefix + "%",))
        return cur.rowcount


def list_tokens(active_only: bool = True) -> list[dict]:
    with conn() as c:
        if active_only:
            rows = c.execute("""
                SELECT * FROM auth_tokens
                WHERE revoked_at IS NULL
                  AND (expires_at IS NULL OR expires_at > unixepoch())
                ORDER BY created_at DESC
            """).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM auth_tokens ORDER BY created_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def active_token_count() -> int:
    with conn() as c:
        row = c.execute("""
            SELECT COUNT(*) AS n FROM auth_tokens
            WHERE revoked_at IS NULL
              AND (expires_at IS NULL OR expires_at > unixepoch())
        """).fetchone()
        return row["n"] if row else 0


# ── Trigger log helpers ───────────────────────────────────────────────────────

def insert_trigger(trigger_id: str, trigger_type: str,
                   payload: dict | None) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO trigger_log (id, trigger_type, payload)
            VALUES (?, ?, ?)
        """, (trigger_id, trigger_type, json.dumps(payload) if payload else None))


def resolve_trigger(trigger_id: str, outcome: str,
                    error_msg: str | None = None) -> None:
    with conn() as c:
        c.execute("""
            UPDATE trigger_log
            SET outcome=?, resolved_at=unixepoch(), error_msg=?
            WHERE id=?
        """, (outcome, error_msg, trigger_id))


def get_triggers(outcome: str | None = None, limit: int = 20) -> list[dict]:
    with conn() as c:
        if outcome == "in_flight":
            rows = c.execute("""
                SELECT * FROM trigger_log WHERE outcome='in_flight'
                ORDER BY queued_at DESC LIMIT ?
            """, (limit,)).fetchall()
        elif outcome:
            rows = c.execute("""
                SELECT * FROM trigger_log WHERE outcome=?
                ORDER BY resolved_at DESC LIMIT ?
            """, (outcome, limit)).fetchall()
        else:
            rows = c.execute("""
                SELECT * FROM trigger_log ORDER BY queued_at DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]


# ── Schema additions for new feeds ────────────────────────────────────────────

SCHEMA_V2 = """
-- FAA NOTAMs
CREATE TABLE IF NOT EXISTS notams (
    notam_id        TEXT PRIMARY KEY,
    raw_json        TEXT NOT NULL,
    facility        TEXT,
    classification  TEXT,           -- NOTAM-D, FDC, POINTER, etc.
    effective_start REAL,
    effective_end   REAL,
    text_body       TEXT,
    inserted_at     REAL DEFAULT (unixepoch())
);

-- NWS active hazardous weather alerts (DC/MD/VA)
CREATE TABLE IF NOT EXISTS nws_alerts (
    alert_id        TEXT PRIMARY KEY,
    event_type      TEXT,           -- Winter Storm Warning, Tornado Watch, etc.
    area_desc       TEXT,
    severity        TEXT,           -- Extreme / Severe / Moderate / Minor
    certainty       TEXT,
    effective       REAL,
    expires         REAL,
    headline        TEXT,
    description     TEXT,
    fetched_at      REAL DEFAULT (unixepoch())
);

-- NWS zone forecast (latest only per zone)
CREATE TABLE IF NOT EXISTS nws_forecast (
    zone            TEXT PRIMARY KEY,
    forecast_json   TEXT,
    fetched_at      REAL DEFAULT (unixepoch())
);

-- Amtrak status for DC-area trains
CREATE TABLE IF NOT EXISTS amtrak_status (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at      REAL DEFAULT (unixepoch()),
    trains_json     TEXT,           -- JSON array of train status objects
    delay_summary   TEXT            -- Human-readable delay summary
);

-- Ops plan (operator-populated scheduled trips)
CREATE TABLE IF NOT EXISTS ops_plan (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_date       TEXT,           -- YYYY-MM-DD
    raw_json        TEXT,           -- Full plan JSON
    trip_count      INTEGER,
    loaded_at       REAL DEFAULT (unixepoch())
);
"""


def init_db_v2() -> None:
    """Apply v2 schema additions. Called alongside init_db() at startup."""
    with conn() as c:
        c.executescript(SCHEMA_V2)


# ── NOTAM helpers ─────────────────────────────────────────────────────────────

def upsert_notam(notam_id: str, raw_json: str, facility: str,
                 classification: str, effective_start: float | None,
                 effective_end: float | None, text_body: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO notams
                (notam_id, raw_json, facility, classification,
                 effective_start, effective_end, text_body, last_seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, unixepoch())
            ON CONFLICT(notam_id) DO UPDATE SET
                raw_json=excluded.raw_json,
                facility=excluded.facility,
                classification=excluded.classification,
                effective_start=excluded.effective_start,
                effective_end=excluded.effective_end,
                text_body=excluded.text_body,
                last_seen_at=unixepoch()
        """, (notam_id, raw_json, facility, classification,
              effective_start, effective_end, text_body))


def delete_notam_event_aliases(facility: str, number: str, issued: str) -> int:
    """Delete GML-id ("Event_...") copies of the NOTAM identified by facility +
    number + issued (aim_parser writes raw_json with json.dumps, so the field
    text is exact). 2026-10-20: FNS NOTAMs with an empty year were keyed by
    their GML id and later stored again under LOC/YEAR/NUMBER."""
    with conn() as c:
        cur = c.execute(
            "DELETE FROM notams WHERE notam_id LIKE 'Event%' AND facility = ? "
            "AND raw_json LIKE ? AND raw_json LIKE ?",
            (facility, f'%"number": {json.dumps(number)}%', f'%"issued": {json.dumps(issued)}%'),
        )
        return cur.rowcount or 0


def get_active_notams() -> list[dict]:
    now = time.time()
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM notams
            WHERE effective_end IS NULL OR effective_end > ?
            ORDER BY effective_start DESC
        """, (now,)).fetchall()
        return [dict(r) for r in rows]


# ── NWS helpers ───────────────────────────────────────────────────────────────

def upsert_nws_alert(alert_id: str, event_type: str, area_desc: str,
                     severity: str, certainty: str, effective: float,
                     expires: float, headline: str, description: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO nws_alerts
                (alert_id, event_type, area_desc, severity, certainty,
                 effective, expires, headline, description)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(alert_id) DO UPDATE SET
                event_type=excluded.event_type,
                area_desc=excluded.area_desc,
                severity=excluded.severity,
                certainty=excluded.certainty,
                effective=excluded.effective,
                expires=excluded.expires,
                headline=excluded.headline,
                description=excluded.description,
                fetched_at=unixepoch()
        """, (alert_id, event_type, area_desc, severity, certainty,
              effective, expires, headline, description))


def cleanup_expired_notams() -> int:
    """Delete NOTAMs whose effective_end has passed (1-hour grace period).
    Also prunes NULL-end NOTAMs not re-seen on the wire in 30 days (stale
    permanent-duration entries). last_seen_at refreshes on every upsert, so a
    NOTAM still being rebroadcast never ages out -- only ones that have
    actually dropped off the feed do. Falls back to inserted_at for rows
    written before the last_seen_at column existed.
    Returns the number of rows removed."""
    now = time.time()
    cutoff = now - 3600           # 1-hour grace window
    stale  = now - (30 * 86400)  # 30-day stale window for NULL-end entries
    with conn() as c:
        r1 = c.execute(
            "DELETE FROM notams WHERE effective_end IS NOT NULL AND effective_end < ?",
            (cutoff,),
        )
        r2 = c.execute(
            "DELETE FROM notams WHERE effective_end IS NULL "
            "AND COALESCE(last_seen_at, inserted_at) < ?",
            (stale,),
        )
        return (r1.rowcount or 0) + (r2.rowcount or 0)


def expire_nws_alerts(active_ids: list[str]) -> None:
    """Remove REST-sourced alerts no longer in the feed.

    2026-08-25 fix (Opus blind review C-14): the only caller
    (fetchers/nws.py's REST poller) always passes REST-sourced alert_ids
    here -- it can never include a push-sourced `nwws:*` id, since those
    come from a completely separate ingest path (ingest/nwws.py). The old
    unscoped `WHERE alert_id NOT IN (active_ids)` deleted every
    push-sourced row too, on every single REST poll -- confirmed live: 22
    real push-sourced rows were wiped on the first REST poll after a
    push-to-REST failover, exactly the incident window they matter most
    in. Now scoped to only ever remove REST-sourced rows; a push-sourced
    row's own time-based expiry (get_active_nws_alerts()'s
    `WHERE expires > ?` filter) is unaffected and still applies.
    """
    if not active_ids:
        return
    with conn() as c:
        placeholders = ",".join("?" * len(active_ids))
        c.execute(
            f"DELETE FROM nws_alerts WHERE alert_id NOT IN ({placeholders}) "
            f"AND alert_id NOT LIKE 'nwws:%'",
            active_ids,
        )


def get_active_nws_alerts() -> list[dict]:
    now = time.time()
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM nws_alerts
            WHERE expires > ?
            ORDER BY severity DESC, effective DESC
        """, (now,)).fetchall()
        return [dict(r) for r in rows]


# ── Amtrak helpers ────────────────────────────────────────────────────────────

def insert_amtrak_status(trains_json: str, delay_summary: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO amtrak_status (trains_json, delay_summary)
            VALUES (?, ?)
        """, (trains_json, delay_summary))
        # 2026-07-28 (train_events parity with flight_events): also unpack
        # this same payload into structured rows so it becomes mineable the
        # same way flight_events is, instead of sitting as an opaque JSON
        # blob only ever read back whole. Best-effort -- a parse issue here
        # must never break the primary blob insert above, which every
        # existing caller (poller fetcher, ingest push path, amtrak_tracker)
        # depends on unconditionally succeeding.
        try:
            for row in _parse_trains_json_to_rows(trains_json):
                c.execute("""
                    INSERT INTO train_events
                    (train_number, train_name, route_name, direction,
                     origin, destination, station_code, station_name,
                     scheduled_time, estimated_time, status, delay_minutes, platform)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, row)
        except Exception:
            pass


def get_latest_amtrak_status() -> dict | None:
    with conn() as c:
        row = c.execute("""
            SELECT * FROM amtrak_status ORDER BY fetched_at DESC LIMIT 1
        """).fetchone()
        return dict(row) if row else None


# ── Ops plan helpers ──────────────────────────────────────────────────────────

def upsert_ops_plan(plan_date: str, raw_json: str, trip_count: int) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO ops_plan (plan_date, raw_json, trip_count)
            VALUES (?, ?, ?)
        """, (plan_date, raw_json, trip_count))


def get_ops_plan(plan_date: str | None = None) -> dict | None:
    with conn() as c:
        if plan_date:
            row = c.execute("""
                SELECT * FROM ops_plan WHERE plan_date=?
                ORDER BY loaded_at DESC LIMIT 1
            """, (plan_date,)).fetchone()
        else:
            row = c.execute("""
                SELECT * FROM ops_plan ORDER BY loaded_at DESC LIMIT 1
            """).fetchone()
        return dict(row) if row else None


# ── Runsheet + Watchlist schema ────────────────────────────────────────────────

SCHEMA_V3 = """
-- Daily runsheet (scheduled trips for a given calendar day)
CREATE TABLE IF NOT EXISTS runsheet (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date        TEXT NOT NULL,      -- YYYY-MM-DD
    scheduled_trips TEXT,               -- JSON array of trip objects
    trip_count      INTEGER DEFAULT 0,
    loaded_at       REAL DEFAULT (unixepoch())
);

-- Watchlist sessions — flight, train, or custom subject monitoring
-- Active sessions are polled each cycle; terminated sessions write summary to runsheet
CREATE TABLE IF NOT EXISTS watchlist_sessions (
    id              TEXT PRIMARY KEY,   -- UUID
    session_type    TEXT NOT NULL,      -- 'flight' | 'train' | 'custom'
    subject         TEXT NOT NULL,      -- Flight number, train ID, tail number, etc.
    run_date        TEXT NOT NULL,      -- YYYY-MM-DD — links to runsheet
    status          TEXT DEFAULT 'active',  -- 'active' | 'terminated'
    started_at      REAL DEFAULT (unixepoch()),
    terminated_at   REAL,
    session_data    TEXT,               -- JSON — accumulated poll results
    terminal_summary TEXT              -- Plain text summary written on termination
);

-- ATCSCC daily ops plan snapshot (kept indefinitely — pattern analysis)
CREATE TABLE IF NOT EXISTS atcscc_opsplan (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_date       TEXT NOT NULL,      -- YYYY-MM-DD
    nas_programs    TEXT,               -- JSON — GDP/GS/AAR snapshot for the day
    notam_count     INTEGER DEFAULT 0,
    active_airports TEXT,               -- JSON array of affected airports
    pattern_tags    TEXT,               -- JSON array: ['weather-gdp','volume-delay',...]
    weather_summary TEXT,               -- Brief METAR summary at time of snapshot
    fetched_at      REAL DEFAULT (unixepoch())
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_atcscc_opsplan_date
    ON atcscc_opsplan(plan_date);
"""


def init_db_v3() -> None:
    """Apply v3 schema. Called at startup alongside v1 and v2."""
    with conn() as c:
        c.executescript(SCHEMA_V3)


# ── Runsheet helpers ──────────────────────────────────────────────────────────

def upsert_runsheet(run_date: str, scheduled_trips: list,
                    trip_count: int) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO runsheet (run_date, scheduled_trips, trip_count)
            VALUES (?, ?, ?)
        """, (run_date, json.dumps(scheduled_trips), trip_count))


def get_runsheet(run_date: str | None = None) -> dict | None:
    with conn() as c:
        if run_date:
            row = c.execute("""
                SELECT * FROM runsheet WHERE run_date=?
                ORDER BY loaded_at DESC LIMIT 1
            """, (run_date,)).fetchone()
        else:
            row = c.execute("""
                SELECT * FROM runsheet ORDER BY run_date DESC, loaded_at DESC LIMIT 1
            """).fetchone()
        return dict(row) if row else None


# ── Watchlist session helpers ──────────────────────────────────────────────────

def create_watchlist_session(session_id: str, session_type: str,
                             subject: str, run_date: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO watchlist_sessions (id, session_type, subject, run_date)
            VALUES (?, ?, ?, ?)
        """, (session_id, session_type, subject, run_date))


def update_watchlist_session_data(session_id: str,
                                  session_data: dict) -> None:
    with conn() as c:
        c.execute("""
            UPDATE watchlist_sessions SET session_data=? WHERE id=?
        """, (json.dumps(session_data), session_id))


def terminate_watchlist_session(session_id: str,
                                terminal_summary: str) -> None:
    with conn() as c:
        c.execute("""
            UPDATE watchlist_sessions
            SET status='terminated',
                terminated_at=unixepoch(),
                terminal_summary=?
            WHERE id=?
        """, (terminal_summary, session_id))


def get_active_watchlists(run_date: str | None = None) -> list[dict]:
    with conn() as c:
        if run_date:
            rows = c.execute("""
                SELECT * FROM watchlist_sessions
                WHERE status='active' AND run_date=?
                ORDER BY started_at DESC
            """, (run_date,)).fetchall()
        else:
            rows = c.execute("""
                SELECT * FROM watchlist_sessions
                WHERE status='active'
                ORDER BY started_at DESC
            """).fetchall()
        return [dict(r) for r in rows]


def get_watchlist_session(session_id: str) -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT * FROM watchlist_sessions WHERE id=?", (session_id,)
        ).fetchone()
        return dict(row) if row else None


def get_terminated_watchlists(run_date: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM watchlist_sessions
            WHERE status='terminated' AND run_date=?
            ORDER BY terminated_at DESC
        """, (run_date,)).fetchall()
        return [dict(r) for r in rows]


# ── ATCSCC ops plan helpers ───────────────────────────────────────────────────

def upsert_atcscc_opsplan(plan_date: str, nas_programs: list,
                          notam_count: int, active_airports: list,
                          pattern_tags: list,
                          weather_summary: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO atcscc_opsplan
                (plan_date, nas_programs, notam_count, active_airports,
                 pattern_tags, weather_summary)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(plan_date) DO UPDATE SET
                nas_programs=excluded.nas_programs,
                notam_count=excluded.notam_count,
                active_airports=excluded.active_airports,
                pattern_tags=excluded.pattern_tags,
                weather_summary=excluded.weather_summary,
                fetched_at=unixepoch()
        """, (plan_date, json.dumps(nas_programs), notam_count,
              json.dumps(active_airports), json.dumps(pattern_tags),
              weather_summary))


def get_atcscc_opsplan(plan_date: str | None = None) -> dict | None:
    with conn() as c:
        if plan_date:
            row = c.execute("""
                SELECT * FROM atcscc_opsplan WHERE plan_date=?
            """, (plan_date,)).fetchone()
        else:
            row = c.execute("""
                SELECT * FROM atcscc_opsplan ORDER BY plan_date DESC LIMIT 1
            """).fetchone()
        return dict(row) if row else None


def get_atcscc_opsplan_range(start_date: str,
                             end_date: str) -> list[dict]:
    # LIMIT 400 added 2026-08-26 (Opus blind review C-20): this had no cap
    # at all -- an arbitrarily wide start/end range dumped the whole
    # table. 400 rows covers more than a year of daily plans, well past
    # any real pattern-analysis window this endpoint is used for.
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM atcscc_opsplan
            WHERE plan_date BETWEEN ? AND ?
            ORDER BY plan_date DESC
            LIMIT 400
        """, (start_date, end_date)).fetchall()
        return [dict(r) for r in rows]


# ── Schema V4 — train and flight event tables ─────────────────────────────────

SCHEMA_V4 = """
-- US Train departures snapshot (findtrain.com / ustrains fetcher)
-- One row per train_id per fetch; latest fetch replaces previous rows.
CREATE TABLE IF NOT EXISTS ustrains_departures (
    train_id        TEXT NOT NULL,
    station_id      TEXT NOT NULL,
    destination     TEXT,
    scheduled       TEXT,           -- ISO-8601 departure time
    platform        TEXT,
    status          TEXT,           -- "On time", "15 min late", etc.
    fetched_at      REAL DEFAULT (unixepoch()),
    PRIMARY KEY (train_id, station_id)
);

-- Flight events from FAA SWIM / SFDPS push feed
-- One row per flight (ACID). Updated in-place as push messages arrive.
-- Parser is a stub until a real SFDPS sample is captured.
CREATE TABLE IF NOT EXISTS flight_events (
    flight_id       TEXT PRIMARY KEY,   -- FAA ACID (e.g. AAL123)
    airline         TEXT,
    flight_num      TEXT,
    origin          TEXT,               -- ICAO
    destination     TEXT,               -- ICAO
    aircraft_type   TEXT,
    departure_time  REAL,               -- unix epoch
    arrival_time    REAL,               -- unix epoch (estimated)
    status          TEXT,               -- "active","landed","cancelled", etc.
    position_lat    REAL,
    position_lon    REAL,
    altitude_ft     INTEGER,
    ground_speed_kt INTEGER,
    raw_json        TEXT,
    updated_at      REAL DEFAULT (unixepoch()),
    first_seen_at   REAL,                -- 2026-11-18: set on insert only (pg 0088)
    first_seen_centre TEXT,
    first_seen_source TEXT
);
CREATE INDEX IF NOT EXISTS idx_flight_events_dest
    ON flight_events(destination);
CREATE INDEX IF NOT EXISTS idx_flight_events_origin
    ON flight_events(origin);
"""


def init_db_v4() -> None:
    """Apply v4 schema. Called at startup alongside v1/v2/v3."""
    with conn() as c:
        c.executescript(SCHEMA_V4)


# ── Schema V5 — NMS SWIM tracks, POTUS alerts, watchlist ─────────────────────

SCHEMA_V5 = """
-- ASDE-X surface movement tracks from SMES (STDDS)
CREATE TABLE IF NOT EXISTS surface_tracks (
    track_id        TEXT NOT NULL,
    airport         TEXT NOT NULL,
    callsign        TEXT,
    squawk          TEXT,
    aircraft_type   TEXT,
    target_type     TEXT,
    latitude        REAL NOT NULL,
    longitude       REAL NOT NULL,
    altitude_ft     REAL,
    speed_kts       INTEGER,
    heading_deg     REAL,
    eram_gufi       TEXT,
    last_seen       TEXT NOT NULL,
    PRIMARY KEY (airport, track_id)
);

-- Terminal radar tracks from TAIS (PCT TRACON via STDDS)
CREATE TABLE IF NOT EXISTS terminal_tracks (
    track_id        TEXT NOT NULL,
    facility        TEXT NOT NULL,
    callsign        TEXT,
    squawk          TEXT,
    mode_s          TEXT,
    latitude        REAL,
    longitude       REAL,
    altitude_ft     REAL,
    ground_speed    INTEGER,
    last_seen       TEXT NOT NULL,
    PRIMARY KEY (facility, track_id)
);

-- SWIM POTUS/VIP hot alerts from FDPS Marine One detection
-- alert_type is PRIMARY KEY: INSERT OR REPLACE keeps only the latest per type.
CREATE TABLE IF NOT EXISTS swim_alerts (
    alert_type      TEXT PRIMARY KEY,
    payload         TEXT,           -- JSON
    expires_at      TEXT NOT NULL   -- ISO 8601
);

-- Active watchlist entries (permanent + transient, both live here)
CREATE TABLE IF NOT EXISTS watchlist_entries (
    id                  TEXT PRIMARY KEY,
    entry_type          TEXT NOT NULL,   -- "flight" | "train"
    tier                TEXT NOT NULL,   -- "permanent" | "transient"
    identifier          TEXT NOT NULL,
    origin              TEXT,
    destination         TEXT,
    route_name          TEXT,
    scheduled_departure TEXT,
    scheduled_arrival   TEXT,
    auto_remove_at      TEXT,            -- NULL for permanent
    added_at            TEXT NOT NULL,
    added_by            TEXT NOT NULL,
    notes               TEXT,
    last_event_at       TEXT,
    last_event_summary  TEXT
);
CREATE INDEX IF NOT EXISTS idx_watchlist_entries_type
    ON watchlist_entries(entry_type);
CREATE INDEX IF NOT EXISTS idx_watchlist_entries_ident
    ON watchlist_entries(identifier);

-- Event log: alert_fired, auto_expired, manual_removed, permanent_removed
CREATE TABLE IF NOT EXISTS watchlist_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id        TEXT NOT NULL,
    entry_type      TEXT NOT NULL,
    identifier      TEXT NOT NULL,
    event_type      TEXT NOT NULL,
    event_summary   TEXT,
    event_detail    TEXT,           -- JSON
    fired_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_watchlist_history_entry
    ON watchlist_history(entry_id);
"""


def init_db_v5() -> None:
    """Apply v5 schema. Called at startup alongside v1–v4."""
    with conn() as c:
        c.executescript(SCHEMA_V5)


# ── Surface track helpers ─────────────────────────────────────────────────────

def upsert_surface_track(track_id: str, airport: str, callsign: str | None,
                         squawk: str | None, aircraft_type: str | None,
                         target_type: str | None, latitude: float,
                         longitude: float, altitude_ft: float | None,
                         speed_kts: int | None, heading_deg: float | None,
                         eram_gufi: str | None, last_seen: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO surface_tracks
                (track_id, airport, callsign, squawk, aircraft_type, target_type,
                 latitude, longitude, altitude_ft, speed_kts, heading_deg,
                 eram_gufi, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(airport, track_id) DO UPDATE SET
                callsign=excluded.callsign,
                squawk=excluded.squawk,
                aircraft_type=excluded.aircraft_type,
                target_type=excluded.target_type,
                latitude=excluded.latitude,
                longitude=excluded.longitude,
                altitude_ft=excluded.altitude_ft,
                speed_kts=excluded.speed_kts,
                heading_deg=excluded.heading_deg,
                eram_gufi=excluded.eram_gufi,
                last_seen=excluded.last_seen
        """, (track_id, airport, callsign, squawk, aircraft_type, target_type,
              latitude, longitude, altitude_ft, speed_kts, heading_deg,
              eram_gufi, last_seen))


def get_surface_tracks(airport: str | None = None) -> list[dict]:
    with conn() as c:
        if airport:
            rows = c.execute(
                "SELECT * FROM surface_tracks WHERE airport=? ORDER BY callsign",
                (airport,)
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM surface_tracks ORDER BY airport, callsign"
            ).fetchall()
        return [dict(r) for r in rows]


# ── Terminal track helpers ────────────────────────────────────────────────────

def upsert_terminal_track(track_id: str, facility: str, callsign: str | None,
                          squawk: str | None, mode_s: str | None,
                          latitude: float | None, longitude: float | None,
                          altitude_ft: float | None, ground_speed: int | None,
                          last_seen: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO terminal_tracks
                (track_id, facility, callsign, squawk, mode_s,
                 latitude, longitude, altitude_ft, ground_speed, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(facility, track_id) DO UPDATE SET
                callsign=excluded.callsign,
                squawk=excluded.squawk,
                mode_s=excluded.mode_s,
                latitude=excluded.latitude,
                longitude=excluded.longitude,
                altitude_ft=excluded.altitude_ft,
                ground_speed=excluded.ground_speed,
                last_seen=excluded.last_seen
        """, (track_id, facility, callsign, squawk, mode_s,
              latitude, longitude, altitude_ft, ground_speed, last_seen))


# ── SWIM alert helpers ────────────────────────────────────────────────────────


SCHEMA_USAGE = """
CREATE TABLE IF NOT EXISTS feed_data_usage (
    feed_name        TEXT PRIMARY KEY,
    bytes_in         INTEGER DEFAULT 0,   -- raw bytes from source (pre-filter)
    records_in       INTEGER DEFAULT 0,   -- messages/records received
    records_accepted INTEGER DEFAULT 0,   -- records that passed filter and were stored
    window_start     REAL,               -- unix epoch when window opened (reset on restart)
    updated_at       REAL DEFAULT (unixepoch())
);
"""


def get_protected_flight_ids() -> set[str]:
    """flight_events.flight_id (GUFI) values that must be retained regardless
    of age because they belong to a flight currently on the active watchlist.

    2026-07-27: the original purge_old_flight_events compared flight_id (a
    GUFI/UUID) directly against watchlist identifiers (ICAO callsigns like
    "UAL2670") in a NOT IN clause -- the same class of mismatch as the
    original _check_flight_fdps_cache bug fixed earlier the same day. A GUFI
    is never equal to a callsign, so that exclusion was always a silent
    no-op. This version matches correctly by splitting each watched
    identifier into airline+flight_num (same split as
    get_flight_plan_by_callsign) and looking up the matching flight_events
    rows by those columns instead.
    """
    import re
    with conn() as c:
        idents: set[str] = {
            row["identifier"] for row in c.execute(
                "SELECT identifier FROM watchlist_entries WHERE entry_type='flight'"
            ).fetchall()
        }
        idents |= {
            row["subject"] for row in c.execute(
                "SELECT subject FROM watchlist_sessions WHERE status='active'"
            ).fetchall()
        }
        protected: set[str] = set()
        for ident in idents:
            m = re.match(r"^([A-Za-z]{2,3})(\d+[A-Za-z]?)$", (ident or "").strip())
            if not m:
                continue
            airline, flight_num = m.group(1).upper(), m.group(2)
            rows = c.execute(
                "SELECT flight_id FROM flight_events WHERE airline=? AND flight_num=?",
                (airline, flight_num),
            ).fetchall()
            protected |= {r["flight_id"] for r in rows}
        return protected


def export_old_flight_events(cutoff_days: int = 30, limit: int = 1000) -> list[dict]:
    """Return up to `limit` flight_events rows older than cutoff_days that
    are NOT protected by an active watchlist entry (see
    get_protected_flight_ids), oldest first. Read-only -- does not delete
    anything. Pair with delete_flight_events_by_id() using this exact same
    row set, only after the export has been successfully archived
    elsewhere (see poller/skills/flight_events_cleanup.py).

    2026-07-27: bounded by `limit` after a live test with cutoff_days=0
    (deliberately matching the whole table) OOM-killed the poller
    container -- SELECT * over 220k+ rows of raw_json, fully materialized
    into Python dicts, blew past the container's 448m memory cap. The
    caller (flight_events_cleanup.run()) loops in batches of `limit`
    instead of pulling everything in one shot; a batch smaller than
    `limit` means there's nothing left to archive. The exclusion is done
    in SQL now (flight_id NOT IN protected-GUFIs) rather than as a
    Python-side post-filter, so LIMIT and the protected-set exclusion
    don't fight each other -- a short batch is always genuinely the end.
    """
    cutoff = time.time() - cutoff_days * 86400
    protected = get_protected_flight_ids()
    with conn() as c:
        if protected:
            placeholders = ",".join("?" * len(protected))
            rows = c.execute(
                f"SELECT * FROM flight_events WHERE updated_at < ? "
                f"AND flight_id NOT IN ({placeholders}) "
                f"ORDER BY updated_at ASC LIMIT ?",
                [cutoff] + list(protected) + [limit],
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM flight_events WHERE updated_at < ? "
                "ORDER BY updated_at ASC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
        return [dict(r) for r in rows]


def export_old_surface_movement_events(cutoff_days: int = 30,
                                       limit: int = 1000) -> list[dict]:
    """Return up to `limit` surface_movement_events rows older than
    cutoff_days, oldest first. Read-only. Pair with
    delete_surface_movement_events_by_key() using this exact row set, only
    after the export has been archived -- same contract as
    export_old_flight_events / delete_flight_events_by_id.

    2026-09-23. This table had NO retention path of any kind: it is absent
    from retention_prune.py's _PRUNE_JOBS, flight_events_cleanup covers only
    flight_events, and rows had been accumulating since 2026-08-03.

    ARCHIVE RATHER THAN PRUNE, deliberately. surface_movement_events is the
    ONLY correlation substrate for the SMES safety-bitmask decoding work
    (bit-flip timelines correlated against runway assignments). A plain
    DELETE would permanently destroy the dataset that analysis depends on --
    so this mirrors flight_events_cleanup's archive-to-vault-then-delete
    instead, and the history stays queryable off-box.

    NOTE ON WHAT IS BEING AGED OUT: the primary key is (airport, track_id),
    and track_id comes from the FAA ASDE-X 12-bit pool (1..4095) which the
    sensor recycles. So a row is 'the last aircraft to occupy that track
    slot', not an aircraft. Old rows here are already a thin survivorship
    sample -- measured 2026-09-23, days older than ~4 retain only 10-15% of
    their events because their slots were overwritten. Archiving preserves
    what survived; it cannot recover what upsert already overwrote."""
    cutoff = _iso_cutoff(cutoff_days)
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM surface_movement_events WHERE last_seen < ? "
            "ORDER BY last_seen ASC LIMIT ?", (cutoff, limit)
        ).fetchall()
        return [dict(r) for r in rows]


def delete_surface_movement_events_by_key(keys: list[tuple[str, str]]) -> int:
    """Delete specific surface_movement_events rows by (airport, track_id).

    Takes the composite primary key because that is what identifies a row
    here -- there is no single-column id. Callers pass the same set returned
    by export_old_surface_movement_events(), never a freshly re-run query,
    so there is no gap between what was archived and what is deleted."""
    if not keys:
        return 0
    deleted = 0
    with conn() as c:
        for airport, track_id in keys:
            cur = c.execute(
                "DELETE FROM surface_movement_events WHERE airport=? AND track_id=?",
                (airport, track_id))
            deleted += cur.rowcount or 0
    return deleted


def delete_flight_events_by_id(flight_ids: list[str]) -> int:
    """Delete specific flight_events rows by flight_id (GUFI). Deletes
    exactly the row set passed in -- callers should pass the same list
    returned by export_old_flight_events(), not a freshly re-run query, so
    there's no gap between "what we archived" and "what we deleted".
    Returns the number of rows actually deleted."""
    if not flight_ids:
        return 0
    with conn() as c:
        placeholders = ",".join("?" * len(flight_ids))
        result = c.execute(
            f"DELETE FROM flight_events WHERE flight_id IN ({placeholders})",
            flight_ids,
        )
        return result.rowcount


def init_feed_usage(feed_name: str) -> None:
    """Open a fresh usage window for a feed (called at ingest/poller startup)."""
    import time as _time
    with conn() as c:
        c.execute("""
            INSERT INTO feed_data_usage
                (feed_name, bytes_in, records_in, records_accepted, window_start, updated_at)
            VALUES (?, 0, 0, 0, ?, unixepoch())
            ON CONFLICT(feed_name) DO UPDATE SET
                bytes_in=0, records_in=0, records_accepted=0,
                window_start=excluded.window_start, updated_at=unixepoch()
        """, (feed_name, _time.time()))


def record_feed_bytes(feed_name: str, bytes_in: int,
                      records_in: int = 1, records_accepted: int = 0) -> None:
    """Increment usage counters for a feed. Thread-safe via SQLite WAL."""
    with conn() as c:
        c.execute("""
            INSERT INTO feed_data_usage
                (feed_name, bytes_in, records_in, records_accepted,
                 window_start, updated_at)
            VALUES (?, ?, ?, ?, unixepoch(), unixepoch())
            ON CONFLICT(feed_name) DO UPDATE SET
                bytes_in = feed_data_usage.bytes_in + excluded.bytes_in,
                records_in = feed_data_usage.records_in + excluded.records_in,
                records_accepted = feed_data_usage.records_accepted + excluded.records_accepted,
                updated_at = unixepoch()
        """, (feed_name, bytes_in, records_in, records_accepted))


_SWIM_CENSUS_DDL = """
CREATE TABLE IF NOT EXISTS swim_message_census (
    hour_start  DOUBLE PRECISION NOT NULL,
    feed        TEXT NOT NULL,
    msg_type    TEXT NOT NULL,
    handled     INTEGER NOT NULL,
    n           INTEGER NOT NULL DEFAULT 0,
    updated_at  DOUBLE PRECISION,
    PRIMARY KEY (hour_start, feed, msg_type, handled)
)"""


def add_swim_message_census(rows: list[tuple[int, str, str, int, int]]) -> None:
    """2026-11-19 (ingest/census.py): add per-hour message-type counts in ONE batched write.
    rows = (hour_start, feed, msg_type, handled 0/1, n). Postgres table: pg_schema/0089."""
    if not rows:
        return
    from common import db_backend
    now = time.time()
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_SWIM_CENSUS_DDL)
        for h, feed, mt, handled, n in rows:
            c.execute("""
                INSERT INTO swim_message_census (hour_start, feed, msg_type, handled, n, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (hour_start, feed, msg_type, handled) DO UPDATE SET
                    n = swim_message_census.n + excluded.n, updated_at = excluded.updated_at
            """, (h, feed, mt, int(handled), int(n), now))


def get_swim_message_census(since: float) -> list[dict]:
    """Counts since `since` (epoch), newest hour first."""
    from common import db_backend
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_SWIM_CENSUS_DDL)
        rows = c.execute("""
            SELECT hour_start, feed, msg_type, handled, n FROM swim_message_census
            WHERE hour_start >= ? ORDER BY hour_start DESC, n DESC
        """, (since,)).fetchall()
    return [dict(r) for r in rows]


_TFMS_DEICING_DDL = """
CREATE TABLE IF NOT EXISTS tfms_deicing_status (
    airport          TEXT PRIMARY KEY,
    status           TEXT,
    facility         TEXT,
    event_time       TEXT,
    entry_time       TEXT,
    remarks          TEXT,
    source_facility  TEXT,
    changed_at       DOUBLE PRECISION,
    seen_at          DOUBLE PRECISION
)"""

_TFMS_RAPT_DDL = """
CREATE TABLE IF NOT EXISTS tfms_rapt_route_status (
    metroplex        TEXT NOT NULL,
    route_name       TEXT NOT NULL,
    worst_status     TEXT,
    summary_json     TEXT,
    product_time     TEXT,
    changed_at       DOUBLE PRECISION,
    seen_at          DOUBLE PRECISION,
    PRIMARY KEY (metroplex, route_name)
)"""


def upsert_tfms_deicing_status(airport: str, status: str | None, facility: str | None,
                               event_time: str | None, entry_time: str | None,
                               remarks: str | None, source_facility: str | None) -> None:
    """2026-11-27 (SWIM parser spec, TFMS fi/DICE): one row per airport, the latest de-icing status.
    The caller writes only when the status, facility or remarks changed (ingest keeps the last value in
    memory), so this is a write-on-change table. Postgres table: pg_schema/0091_tfms_parsers.sql."""
    from common import db_backend
    now = time.time()
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_TFMS_DEICING_DDL)
        c.execute("""
            INSERT INTO tfms_deicing_status
                (airport, status, facility, event_time, entry_time, remarks, source_facility, changed_at, seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (airport) DO UPDATE SET
                status = excluded.status, facility = excluded.facility, event_time = excluded.event_time,
                entry_time = excluded.entry_time, remarks = excluded.remarks,
                source_facility = excluded.source_facility, changed_at = excluded.changed_at,
                seen_at = excluded.seen_at
        """, (airport, status, facility, event_time, entry_time, remarks, source_facility, now, now))


def get_tfms_deicing_status(airport: str | None = None) -> list[dict]:
    """Latest de-icing status rows (one airport, or all), newest change first."""
    from common import db_backend
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_TFMS_DEICING_DDL)
        if airport:
            rows = c.execute("SELECT * FROM tfms_deicing_status WHERE airport = ?", (airport,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM tfms_deicing_status ORDER BY changed_at DESC").fetchall()
    return [dict(r) for r in rows]


def upsert_tfms_rapt_route_status(metroplex: str, route_name: str, worst_status: str | None,
                                  summary_json: str, product_time: str | None) -> None:
    """2026-11-27 (SWIM parser spec, TFMS fi/RAPT): the latest blockage summary per metroplex and route,
    an aggregate (no per-flight data). The caller writes only when the summary changed. Postgres table:
    pg_schema/0091_tfms_parsers.sql."""
    from common import db_backend
    now = time.time()
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_TFMS_RAPT_DDL)
        c.execute("""
            INSERT INTO tfms_rapt_route_status
                (metroplex, route_name, worst_status, summary_json, product_time, changed_at, seen_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (metroplex, route_name) DO UPDATE SET
                worst_status = excluded.worst_status, summary_json = excluded.summary_json,
                product_time = excluded.product_time, changed_at = excluded.changed_at,
                seen_at = excluded.seen_at
        """, (metroplex, route_name, worst_status, summary_json, product_time, now, now))


def get_tfms_rapt_route_status(metroplex: str | None = None) -> list[dict]:
    """Latest RAPT route summaries (one metroplex, or all)."""
    from common import db_backend
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_TFMS_RAPT_DDL)
        if metroplex:
            rows = c.execute("SELECT * FROM tfms_rapt_route_status WHERE metroplex = ? ORDER BY route_name",
                             (metroplex,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM tfms_rapt_route_status ORDER BY metroplex, route_name").fetchall()
    return [dict(r) for r in rows]


def get_feed_data_usage() -> list[dict]:
    """Return per-feed data usage snapshot."""
    with conn() as c:
        rows = c.execute("""
            SELECT feed_name, bytes_in, records_in, records_accepted,
                   window_start, updated_at
            FROM feed_data_usage
            ORDER BY bytes_in DESC
        """).fetchall()
    return [
        {
            "feed_name": r["feed_name"],
            "bytes_in": r["bytes_in"],
            "records_in": r["records_in"],
            "records_accepted": r["records_accepted"],
            "records_dropped": max(0, r["records_in"] - r["records_accepted"]),
            "filter_pass_pct": round(100 * r["records_accepted"] / r["records_in"], 1) if r["records_in"] else None,
            "window_start": r["window_start"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def upsert_swim_alert(alert_type: str, payload: dict, expires_at: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO swim_alerts (alert_type, payload, expires_at)
            VALUES (?, ?, ?)
            ON CONFLICT(alert_type) DO UPDATE SET
                payload=excluded.payload,
                expires_at=excluded.expires_at
        """, (alert_type, json.dumps(payload), expires_at))


def get_active_swim_alerts() -> list[dict]:
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM swim_alerts WHERE expires_at > ?
        """, (now_iso,)).fetchall()
        return [dict(r) for r in rows]


# ── Watchlist entry helpers ───────────────────────────────────────────────────

def upsert_watchlist_entry(entry: dict) -> None:
    # 2026-10-20 (bellwether batch, pg_schema/0082): alert_topic is owned by the
    # permanent file watcher; a transient upsert of the same id never clears it.
    # days_active arrives as a python list (or None) from callers -- encode
    # to JSON text since SQLite has no native array column type. Decoded
    # back to a list in get_watchlist_entries() below.
    days_active = entry.get("days_active")
    days_active_json = json.dumps(days_active) if days_active is not None else None

    show_national = entry.get("show_national")
    show_regional = entry.get("show_regional")

    with conn() as c:
        c.execute("""
            INSERT INTO watchlist_entries
                (id, entry_type, tier, identifier, origin, destination,
                 route_name, scheduled_departure, scheduled_arrival,
                 auto_remove_at, added_at, added_by, notes,
                 last_event_at, last_event_summary, hex_id, registration,
                 subsection, show_national, show_regional, days_active,
                 sister_flight, alert_topic, milestone_sources)
            VALUES (:id, :entry_type, :tier, :identifier, :origin,
                    :destination, :route_name, :scheduled_departure,
                    :scheduled_arrival, :auto_remove_at, :added_at,
                    :added_by, :notes, :last_event_at, :last_event_summary,
                    :hex_id, :registration, :subsection, :show_national,
                    :show_regional, :days_active, :sister_flight, :alert_topic,
                    :milestone_sources)
            ON CONFLICT(id) DO UPDATE SET
                identifier=excluded.identifier,
                origin=excluded.origin,
                destination=excluded.destination,
                route_name=excluded.route_name,
                scheduled_departure=excluded.scheduled_departure,
                scheduled_arrival=excluded.scheduled_arrival,
                auto_remove_at=excluded.auto_remove_at,
                notes=excluded.notes,
                hex_id=COALESCE(excluded.hex_id, watchlist_entries.hex_id),
                registration=COALESCE(excluded.registration, watchlist_entries.registration),
                subsection=excluded.subsection,
                show_national=excluded.show_national,
                show_regional=excluded.show_regional,
                days_active=excluded.days_active,
                sister_flight=excluded.sister_flight,
                alert_topic=CASE WHEN excluded.tier = 'permanent' THEN excluded.alert_topic
                                 ELSE watchlist_entries.alert_topic END,
                milestone_sources=COALESCE(excluded.milestone_sources,
                                           watchlist_entries.milestone_sources)
        """, {
            "id": entry["id"],
            "entry_type": entry["entry_type"],
            "tier": entry["tier"],
            "identifier": entry["identifier"],
            "origin": entry.get("origin"),
            "destination": entry.get("destination"),
            "route_name": entry.get("route_name"),
            "scheduled_departure": entry.get("scheduled_departure"),
            "scheduled_arrival": entry.get("scheduled_arrival"),
            "auto_remove_at": entry.get("auto_remove_at"),
            "added_at": entry.get("added_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
            "added_by": entry.get("added_by", "system"),
            "notes": entry.get("notes"),
            "last_event_at": entry.get("last_event_at"),
            "last_event_summary": entry.get("last_event_summary"),
            "hex_id": (entry.get("hex_id") or "").lower().strip() or None,
            "registration": entry.get("registration"),
            "subsection": entry.get("subsection"),
            "show_national": None if show_national is None else int(bool(show_national)),
            "show_regional": None if show_regional is None else int(bool(show_regional)),
            "days_active": days_active_json,
            "sister_flight": entry.get("sister_flight"),
            "alert_topic": entry.get("alert_topic"),
            # 2026-12-21 (pg_schema/0108): per-watch milestone source filter, stored as
            # common.milestone_sources.encode() text ("tbfm,tfms" or "all"). None = not given:
            # a refresh (same id, no value) keeps the stored filter; "all" resets it.
            "milestone_sources": _encode_milestone_sources(entry.get("milestone_sources")),
        })


def _encode_milestone_sources(value) -> str | None:
    """None stays None (keep what is stored); a list or text is validated and encoded."""
    if value is None:
        return None
    from common import milestone_sources
    return milestone_sources.encode(milestone_sources.normalize(value))


def set_watchlist_identity(entry_id: str, hex_id: str | None = None,
                           registration: str | None = None,
                           source: str = "adsb") -> None:
    """Directly set/backfill hex_id and/or registration on an existing
    entry without touching any other field. Used by the one-time notes-hex
    backfill and by any future admin "confirm identity" action.

    2026-08-28: `source` ("adsb" | "fdps" | "operator") records provenance
    in hex_source, and stamps hex_updated_at -- see SCHEMA_V39's own
    docstring for the incident this closes (an operator-entered hex was
    indistinguishable from a locally-corroborated one, so it could never
    be independently re-verified or flagged as stale). Callers setting an
    operator-confirmed value should use
    set_watchlist_identity_operator_confirmed() instead of calling this
    directly with source="operator", so the intent is unambiguous at the
    call site."""
    sets, params = [], {}
    if hex_id is not None:
        sets.append("hex_id=:hex_id")
        params["hex_id"] = hex_id.lower().strip() or None
    if registration is not None:
        sets.append("registration=:registration")
        params["registration"] = registration.upper().strip() or None
    if not sets:
        return
    sets.append("hex_source=:hex_source")
    sets.append("hex_updated_at=:hex_updated_at")
    params["hex_source"] = source
    params["hex_updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    params["id"] = entry_id
    with conn() as c:
        c.execute(f"UPDATE watchlist_entries SET {', '.join(sets)} WHERE id=:id", params)


def set_watchlist_identity_operator_confirmed(entry_id: str, hex_id: str,
                                              registration: str | None = None) -> None:
    """The sanctioned way to record an operator-supplied hex/tail (e.g.
    cross-checked against FlightAware or another external display by the
    human, NOT this codebase -- see common/llm.py-adjacent standing rule:
    no third-party API calls from this codebase's own code, but a human
    relaying what they personally looked up is not that).

    2026-08-28: added after UA1453's SFO-IAD leg needed exactly this --
    operator had a tail (Q5C64) from FlightAware, this codebase's own
    local FDPS/ADS-B had nothing yet. Before this function existed, the
    only way to record that was direct SQL against hex_id/registration
    with no provenance trail -- indistinguishable from a real local
    sighting, and (see SCHEMA_V39's docstring) permanently unable to be
    corroborated or contradicted by a later real local sighting once set.
    Marks hex_corroborated_at NULL (unconfirmed) on purpose -- see
    shared.watchlist.resolve_flight_identity()'s corroboration pass, which
    specifically looks for hex_source="operator" entries with no
    corroboration yet and still tries a callsign-based (not hex-based)
    local lookup to confirm or flag a mismatch."""
    set_watchlist_identity(entry_id, hex_id=hex_id, registration=registration, source="operator")


def extend_watchlist_auto_remove_for_delay(entry_id: str, new_auto_remove_at: str,
                                           delay_min: int,
                                           scheduled_departure: str | None = None,
                                           scheduled_arrival: str | None = None) -> bool:
    """Extends (and, if the entry started on the added-time fallback
    because scheduled_arrival wasn't known yet, first corrects onto the
    real schedule) a transient flight watchlist entry's auto_remove_at
    once it's gone airborne -- see
    shared.watchlist.extend_auto_remove_for_delay() for the full
    rationale. `WHERE departure_delay_min IS NULL` is the once-only
    guard (SCHEMA_V37) -- TFMS can resend the same airlineOffTime on a
    later message, and delay_min may legitimately be 0 (on-time/early
    departure); either way this only ever applies once per entry.
    scheduled_departure/scheduled_arrival are COALESCEd, not overwritten
    -- never clobber a real value the entry already had. Returns True if
    the row was actually updated (False if already applied)."""
    with conn() as c:
        cur = c.execute("""
            UPDATE watchlist_entries
            SET auto_remove_at = :new_auto_remove_at,
                departure_delay_min = :delay_min,
                scheduled_departure = COALESCE(scheduled_departure, :scheduled_departure),
                scheduled_arrival = COALESCE(scheduled_arrival, :scheduled_arrival)
            WHERE id = :id AND departure_delay_min IS NULL
        """, {
            "id": entry_id,
            "new_auto_remove_at": new_auto_remove_at,
            "delay_min": delay_min,
            "scheduled_departure": scheduled_departure,
            "scheduled_arrival": scheduled_arrival,
        })
        return cur.rowcount > 0


def get_watchlist_entries(entry_type: str | None = None,
                          tier: str | None = None) -> list[dict]:
    """Return active watchlist entries (not yet auto_remove_at expired)."""
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        # FIX (2026-07-28): same datetime()-normalization fix as
        # sweep_expired_watchlist_entries() -- see that function's
        # docstring for the full root cause (raw TEXT comparison between
        # two different timestamp formats, space-vs-'T' separator sorting
        # incorrectly in ASCII).
        base = """
            SELECT * FROM watchlist_entries
            WHERE (auto_remove_at IS NULL OR datetime(auto_remove_at) > datetime(?))
        """
        params: list = [now_iso]
        if entry_type:
            base += " AND entry_type=?"
            params.append(entry_type)
        if tier:
            base += " AND tier=?"
            params.append(tier)
        base += " ORDER BY added_at DESC"
        rows = c.execute(base, params).fetchall()
        entries = [dict(r) for r in rows]
        for e in entries:
            # days_active is stored as JSON text (see upsert_watchlist_entry) --
            # decode back to a list for consumers (frontend roster panel,
            # day-pattern flight logic).
            raw_days = e.get("days_active")
            if raw_days:
                try:
                    e["days_active"] = json.loads(raw_days)
                except (TypeError, ValueError):
                    e["days_active"] = None
            if "show_national" in e and e["show_national"] is not None:
                e["show_national"] = bool(e["show_national"])
            if "show_regional" in e and e["show_regional"] is not None:
                e["show_regional"] = bool(e["show_regional"])
            # 2026-12-21: the milestone source filter reads back as a list, or None for every source.
            if "milestone_sources" in e:
                from common import milestone_sources as _ms
                e["milestone_sources"] = _ms.decode(e["milestone_sources"])
        return entries


# ── Watchlist read cache (2026-10-18, lean-out L1; operator D2: TTL 3 s) ────
# get_watchlist_entries() ran once per FDPS FH/TH/CL message and once per SMES
# surface event (ingest/parsers/fdps_parser.check_fdps_watchlist,
# smes_parser._match_watchlist_flight): 22.4 M index scans of watchlist_entries
# in 59 h, ~105 transactions/s, each casting every row's auto_remove_at. Those
# two hot paths read get_watchlist_entries_cached() instead: one DB read per
# entry_type per process per WATCHLIST_CACHE_TTL_S. Every db.py function that
# writes watchlist_entries drops this process's cache (_WATCHLIST_WRITERS,
# wrapped at the bottom of this module; tests/common/test_watchlist_read_cache.py
# fails if a new writer is missing from the list), so a process sees its own
# writes at once. A watch added, changed or removed by another process (web,
# poller) reaches these two paths at most WATCHLIST_CACHE_TTL_S late.
WATCHLIST_CACHE_TTL_S = 3.0
_watchlist_cache: dict = {}            # (entry_type, database) -> (monotonic stamp, generation, entries)
_watchlist_cache_lock = threading.Lock()
_watchlist_cache_gen = 0
_watchlist_clock = time.monotonic      # test hook


def invalidate_watchlist_cache() -> None:
    """Drop this process's cached watchlist reads (any watchlist write)."""
    global _watchlist_cache_gen
    with _watchlist_cache_lock:
        _watchlist_cache_gen += 1
        _watchlist_cache.clear()


def get_watchlist_entries_cached(entry_type: str | None = None,
                                 ttl: float = WATCHLIST_CACHE_TTL_S) -> list[dict]:
    """get_watchlist_entries(entry_type) through a per-process TTL cache.
    Returns fresh shallow copies of the entry dicts, so a caller that edits
    one cannot change what the next caller sees. A read that races a write
    in this process is not stored (generation check)."""
    from common import db_backend
    # Keyed by database too: a test that swaps db._db_path never sees another
    # database's cached rows.
    key = (entry_type, "postgres" if db_backend.backend() == "postgres" else str(_db_path()))
    now = _watchlist_clock()
    with _watchlist_cache_lock:
        hit = _watchlist_cache.get(key)
        gen = _watchlist_cache_gen
        if hit is not None and now - hit[0] < ttl and hit[1] == gen:
            return [dict(e) for e in hit[2]]
    entries = get_watchlist_entries(entry_type=entry_type)
    with _watchlist_cache_lock:
        if gen == _watchlist_cache_gen:
            _watchlist_cache[key] = (now, gen, entries)
    return [dict(e) for e in entries]


def delete_watchlist_entry(entry_id: str) -> dict | None:
    with conn() as c:
        row = c.execute(
            "SELECT * FROM watchlist_entries WHERE id=?", (entry_id,)
        ).fetchone()
        if not row:
            return None
        entry = dict(row)
        c.execute("DELETE FROM watchlist_entries WHERE id=?", (entry_id,))
        return entry


def update_watchlist_last_event(entry_id: str, summary: str,
                                event_at: str) -> None:
    with conn() as c:
        c.execute("""
            UPDATE watchlist_entries
            SET last_event_at=?, last_event_summary=?
            WHERE id=?
        """, (event_at, summary, entry_id))


def update_watchlist_fdps_confirmation(entry_id: str, status: str | None,
                                       updated_at: str) -> None:
    """Persist FDPS flight-plan status onto a watchlist entry at add-time.

    2026-07-28: added_at-time FDPS resolution was previously response-only
    (see web/routes/watchlist.py add_flight_watchlist's transient
    "fdps_confirmed" response block) -- it was never written to the
    last_fdps_status/last_fdps_updated_at columns, so a fresh GET on the
    same entry a minute later showed no trace of what FDPS said at add
    time. Operator request: "for FDPS departures with tail numbers let's
    always resolve it and then have a FDPS yes/no confirmation in the
    watchlist when it's added" -- this makes that confirmation durable,
    not just a one-shot response field.
    """
    with conn() as c:
        c.execute("""
            UPDATE watchlist_entries
            SET last_fdps_status=?, last_fdps_updated_at=?
            WHERE id=?
        """, (status, updated_at, entry_id))


def sweep_expired_watchlist_entries() -> list[dict]:
    """Remove transient entries past auto_remove_at. Returns removed entries.

    FIX (2026-07-28): auto_remove_at is stored in whatever format the caller
    supplied ("YYYY-MM-DD HH:MM:SS", space-separated, no zone) while now_iso
    here is ISO8601 ("YYYY-MM-DDTHH:MM:SSZ"). SQLite has no native datetime
    type, so this was a plain TEXT comparison -- and since ' ' (0x20) sorts
    before 'T' (0x54) in ASCII, any auto_remove_at on the *same calendar
    date* as now always compared as "less than" now_iso, REGARDLESS of the
    actual hour. Result: every same-day transient entry expired on the very
    next sweep tick after insertion (observed: two live client flights
    wiped within seconds/hours of being added, nowhere near their real
    auto_remove_at). Root-caused via direct DB inspection + operator
    noticing a "4 hours off" pattern in the push text (a real, separate
    UTC/local labeling issue -- see the watchlist add-flight route -- but
    NOT what was actually deleting these rows; that was this format
    mismatch, which fired within seconds regardless of hour).

    Fix: wrap both sides in SQLite's datetime() so the comparison happens
    on normalized values instead of raw text -- datetime() accepts both
    "YYYY-MM-DD HH:MM:SS" and "YYYY-MM-DDTHH:MM:SSZ" and returns the same
    canonical form for both, so a real chronological comparison happens
    instead of an accidental ASCII one.
    """
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM watchlist_entries
            WHERE tier='transient' AND auto_remove_at IS NOT NULL
              AND datetime(auto_remove_at) <= datetime(?)
        """, (now_iso,)).fetchall()
        expired = [dict(r) for r in rows]
        if expired:
            ids = [e["id"] for e in expired]
            c.execute(
                f"DELETE FROM watchlist_entries WHERE id IN ({','.join('?'*len(ids))})",
                ids
            )
        return expired


# ── Watchlist history helpers ─────────────────────────────────────────────────

def insert_watchlist_history(entry_id: str, entry_type: str, identifier: str,
                             event_type: str, event_summary: str | None,
                             event_detail: dict | None, fired_at: str,
                             ntfy_fired: int = 1, ntfy_priority: int | None = None) -> None:
    """ntfy_fired (2026-11-04, push parity lock): 1 = pushed, 0 = push pending
    (the pusher's 15-minute retry sweep resends these), 2 = SUPPRESSED by
    common.push_policy -- history only, deliberately never 0 so the retry sweep
    cannot resend a push the policy withheld. ntfy_priority = the priority the
    policy decided (None keeps the column default)."""
    with conn() as c:
        c.execute("""
            INSERT INTO watchlist_history
                (entry_id, entry_type, identifier, event_type,
                 event_summary, event_detail, fired_at, ntfy_fired, ntfy_priority)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (entry_id, entry_type, identifier, event_type, event_summary,
              json.dumps(event_detail) if event_detail else None, fired_at,
              int(ntfy_fired), 3 if ntfy_priority is None else int(ntfy_priority)))


def get_watchlist_history(entry_id: str | None = None,
                          limit: int = 50) -> list[dict]:
    with conn() as c:
        if entry_id:
            rows = c.execute("""
                SELECT * FROM watchlist_history
                WHERE entry_id=?
                ORDER BY fired_at DESC LIMIT ?
            """, (entry_id, limit)).fetchall()
        else:
            rows = c.execute("""
                SELECT * FROM watchlist_history
                ORDER BY fired_at DESC LIMIT ?
            """, (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_watchlist_history_unfired(max_age_seconds: int = 900) -> list[dict]:
    cutoff = time.time() - max_age_seconds
    cutoff_iso = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(cutoff))
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM watchlist_history
            WHERE ntfy_fired=0 AND fired_at >= ?
            ORDER BY fired_at ASC
        """, (cutoff_iso,)).fetchall()
        return [dict(r) for r in rows]


def mark_watchlist_history_fired(row_id: int) -> None:
    with conn() as c:
        c.execute("UPDATE watchlist_history SET ntfy_fired=1 WHERE id=?", (row_id,))


# ── UStrains departure helpers ────────────────────────────────────────────────

def upsert_ustrains_departure(train_id: str, station_id: str,
                              destination: str | None, scheduled: str | None,
                              platform: str | None, status: str | None,
                              fetched_at: float) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO ustrains_departures
                (train_id, station_id, destination, scheduled,
                 platform, status, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(train_id, station_id) DO UPDATE SET
                destination=excluded.destination,
                scheduled=excluded.scheduled,
                platform=excluded.platform,
                status=excluded.status,
                fetched_at=excluded.fetched_at
        """, (train_id, station_id, destination, scheduled,
              platform, status, fetched_at))


def get_ustrains_departures(station_id: str | None = None) -> list[dict]:
    """Return current departure snapshot, optionally filtered by station."""
    with conn() as c:
        if station_id:
            rows = c.execute("""
                SELECT * FROM ustrains_departures
                WHERE station_id=?
                ORDER BY scheduled ASC
            """, (station_id,)).fetchall()
        else:
            rows = c.execute("""
                SELECT * FROM ustrains_departures
                ORDER BY station_id, scheduled ASC
            """).fetchall()
        return [dict(r) for r in rows]


def clear_ustrains_departures(station_id: str) -> None:
    """Purge stale rows before re-inserting a fresh snapshot."""
    with conn() as c:
        c.execute("DELETE FROM ustrains_departures WHERE station_id=?",
                  (station_id,))


# ── Flight event helpers ──────────────────────────────────────────────────────

_FIRST_SEEN_RE = None


def _first_seen_attrs(raw_json: str | None) -> tuple:
    """(centre, source) of the FDPS message that created a flight_events row, read from the
    flight element's attributes (centre="ZDC" source="TH"). Stored on INSERT only
    (2026-11-18: the per-ARTCC sentinel asks which centres deliver a flight's FIRST message,
    and whether it is a filed plan (FH) or something later). None when absent."""
    global _FIRST_SEEN_RE
    import re as _re
    if _FIRST_SEEN_RE is None:
        _FIRST_SEEN_RE = (_re.compile(r'\bcentre="([A-Z0-9]{2,5})"'), _re.compile(r'\bsource="([A-Z]{1,4})"'))
    head = (raw_json or "")[:600]
    c = _FIRST_SEEN_RE[0].search(head)
    src = _FIRST_SEEN_RE[1].search(head)
    return (c.group(1) if c else None, src.group(1) if src else None)


def upsert_flight_event(flight_id: str, airline: str | None,
                        flight_num: str | None, origin: str | None,
                        destination: str | None, aircraft_type: str | None,
                        departure_time: float | None, arrival_time: float | None,
                        status: str | None, position_lat: float | None,
                        position_lon: float | None, altitude_ft: int | None,
                        ground_speed_kt: int | None, raw_json: str,
                        message_time: float | None = None,
                        keep_position: bool = False) -> None:
    """Upsert one FDPS flight_events row.

    keep_position (2026-12-06, operator): a CL record carries no position; with this set a NULL
    position, altitude or ground speed keeps the stored value instead of erasing it (the
    fdps_parser passes it for CL only).

    departure_time (2026-10-23): was COALESCE(existing, new) -- first filing
    ever stored won. Rows are keyed by callsign when FDPS sends no gufi, so
    one row is reused across days and departure_time could be days old while
    the row itself was fresh (updated_at). Now a non-NULL incoming
    departure_time replaces the stored one when the incoming record is newer
    than the stored row: always when `message_time` is None (the record is
    being processed now, and updated_at is stamped now), else only when
    message_time >= the stored updated_at (an out-of-order/replayed older
    message cannot roll it back). A NULL incoming value keeps the stored one
    (the COALESCE behaviour, kept for e.g. TH position messages that carry
    no departure time)."""
    if message_time is None:
        dep_newer = "1=1"
        extra: tuple = ()
    else:
        dep_newer = "? >= COALESCE(flight_events.updated_at, 0)"
        extra = (float(message_time),)
    if keep_position:
        pos = ("position_lat=COALESCE(excluded.position_lat, flight_events.position_lat),\n"
               "                position_lon=COALESCE(excluded.position_lon, flight_events.position_lon),\n"
               "                altitude_ft=COALESCE(excluded.altitude_ft, flight_events.altitude_ft),\n"
               "                ground_speed_kt=COALESCE(excluded.ground_speed_kt, flight_events.ground_speed_kt),")
    else:
        pos = ("position_lat=excluded.position_lat,\n"
               "                position_lon=excluded.position_lon,\n"
               "                altitude_ft=excluded.altitude_ft,\n"
               "                ground_speed_kt=excluded.ground_speed_kt,")
    with conn() as c:
        c.execute("""
            INSERT INTO flight_events
                (flight_id, airline, flight_num, origin, destination,
                 aircraft_type, departure_time, arrival_time, status,
                 position_lat, position_lon, altitude_ft, ground_speed_kt,
                 raw_json, updated_at, first_seen_at, first_seen_centre, first_seen_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch(), unixepoch(), ?, ?)
            ON CONFLICT(flight_id) DO UPDATE SET
                airline=excluded.airline,
                flight_num=excluded.flight_num,
                origin=excluded.origin,
                destination=excluded.destination,
                aircraft_type=excluded.aircraft_type,
                departure_time=CASE
                    WHEN excluded.departure_time IS NULL THEN flight_events.departure_time
                    WHEN flight_events.departure_time IS NULL THEN excluded.departure_time
                    WHEN """ + dep_newer + """ THEN excluded.departure_time
                    ELSE flight_events.departure_time END,
                arrival_time=excluded.arrival_time,
                status=excluded.status,
                """ + pos + """
                raw_json=excluded.raw_json,
                updated_at=unixepoch()
        """, (flight_id, airline, flight_num, origin, destination,
              aircraft_type, departure_time, arrival_time, status,
              position_lat, position_lon, altitude_ft, ground_speed_kt,
              raw_json) + _first_seen_attrs(raw_json) + extra)


def enrich_flight_arrival_times(updates: list[tuple[float, str]]) -> int:
    """Bulk-set flight_events.arrival_time for existing rows, by flight_id
    (GUFI) primary key. `updates` is a list of (arrival_time, flight_id)
    tuples (executemany parameter order). Deliberately does NOT touch
    updated_at -- that column is what feed_db_integrity_check.py reads as
    "FDPS is actively writing"; bumping it here would make a silently-dead
    FDPS feed look alive just because enrichment is still running against
    old rows. Returns the number of rows actually updated (excludes
    flight_ids that no longer exist, e.g. aged out of the retention
    window between the enrichment query and this write)."""
    if not updates:
        return 0
    with conn() as c:
        cur = c.executemany(
            "UPDATE flight_events SET arrival_time = ? WHERE flight_id = ?",
            updates,
        )
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


SCHEMA_V6 = """
CREATE TABLE IF NOT EXISTS tbfm_sequences (
    meter_fix       TEXT NOT NULL,
    facility        TEXT NOT NULL,
    flight_id       TEXT NOT NULL,
    eta             TEXT NOT NULL,          -- ISO 8601
    sequence_num    INTEGER,
    assigned_speed  INTEGER,
    last_seen       TEXT NOT NULL,
    PRIMARY KEY (meter_fix, flight_id)
);

CREATE TABLE IF NOT EXISTS itws_alerts (
    airport         TEXT NOT NULL,
    product_type    TEXT NOT NULL,          -- PRECIP | WIND_SHEAR | MICROBURST | LIGHTNING
    severity        INTEGER,                -- 1-6 scale; NULL if n/a
    detail          TEXT,
    valid_time      TEXT NOT NULL,
    expires_time    TEXT,
    raw_json        TEXT,
    last_seen       TEXT NOT NULL,
    PRIMARY KEY (airport, product_type)
);
"""


def init_db_v6() -> None:
    """Apply v6 schema. Called at startup alongside v1–v5."""
    with conn() as c:
        c.executescript(SCHEMA_V6)


def get_tbfm_sequence_for_flight(flight_id: str, max_age_seconds: float = 1800) -> dict | None:
    """Freshest tbfm_sequences row for one flight (TBFM's own `aid`
    ACID/callsign key -- NOT an FDPS GUFI, see fdps_parser.py's
    write_flight_event() for the join, which correctly uses callsign, not
    its own flight_events.flight_id, since TBFM never carries a GUFI).
    None if no row, or the freshest row's last_seen is older than
    max_age_seconds (same 1800s/30min staleness bar as
    get_active_tbfm_sequence_count() -- a flight that's left the metering
    queue shouldn't keep contributing a now-stale ETA)."""
    flight_id = (flight_id or "").strip().upper()
    if not flight_id:
        return None
    with conn() as c:
        row = c.execute(
            """SELECT * FROM tbfm_sequences WHERE flight_id=?
               ORDER BY last_seen DESC LIMIT 1""",
            (flight_id,),
        ).fetchone()
    if row is None:
        return None
    row = dict(row)
    try:
        age = (datetime.utcnow()
               - datetime.strptime(row["last_seen"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds()
    except ValueError:
        return None
    if age > max_age_seconds:
        return None
    return row


def get_tbfm_sequences_for_flight(flight_id: str,
                                  max_age_seconds: float = 1800) -> list[dict]:
    """ALL fresh tbfm_sequences rows for one flight, freshest first.

    2026-09-05: added because get_tbfm_sequence_for_flight()'s LIMIT 1 is
    actively wrong for the arrival_time enrichment. A single flight
    routinely carries MANY concurrent sequence rows (UAL1635 had 42), and
    TBFM mixes real fixes (CAVLR, MULRR, BILIT, HVQ, ...) with
    facility/meter-point PSEUDO-LABELS (ZDC, DC_MET, IAD_MP, HVQ_BKW,
    J48_J75, ZID-E, ...) that have no coordinates anywhere. Taking simply
    the freshest row means a pseudo-label usually wins, resolve_fix()
    returns None, and the enrichment silently produces nothing -- which is
    exactly what happened in production (0 populated rows; the freshest
    row for UAL1635 was the pseudo-label 'ZDC').

    Callers needing real geometry should walk this list and take the first
    entry whose meter_fix actually resolves, rather than assuming the
    newest row is usable. Same 1800s staleness bar as the singular
    version."""
    flight_id = (flight_id or "").strip().upper()
    if not flight_id:
        return []
    with conn() as c:
        rows = c.execute(
            """SELECT * FROM tbfm_sequences WHERE flight_id=?
               ORDER BY last_seen DESC""",
            (flight_id,),
        ).fetchall()
    out = []
    for row in rows:
        row = dict(row)
        try:
            age = (datetime.utcnow()
                   - datetime.strptime(row["last_seen"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds()
        except ValueError:
            continue
        if age <= max_age_seconds:
            out.append(row)
    return out


def upsert_tbfm_sequence(meter_fix: str, facility: str, flight_id: str,
                         eta: str, sequence_num: int | None,
                         assigned_speed: int | None,
                         eta_kind: str | None = None) -> None:
    """eta_kind (v46, 2026-09-05): which arc the ETA came from --
    "rwy"/"mfx"/"dfx"/"sfx", or None when unknown. Keyword-with-default so
    existing callers and tests keep working; a None here means UNKNOWN and
    must never be inferred as "mfx" downstream. See init_db_v46().

    2026-10-19 (lean-out L2, F9): TBFM re-sends the same sequence/ETA while a
    flight sits in the queue; an unchanged row now only has last_seen touched
    once it is HEARTBEAT_TOUCH_S old (see _heartbeat_cutoff_iso). Any change
    is written at once. Readers' windows (1800 s queue count, 3 h enrichment,
    1800 s integrity) are all >= 6x the touch interval."""
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        c.execute("""
            INSERT INTO tbfm_sequences
                (meter_fix, facility, flight_id, eta, sequence_num, assigned_speed,
                 last_seen, eta_kind)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(meter_fix, flight_id) DO UPDATE SET
                facility=excluded.facility,
                eta=excluded.eta,
                sequence_num=excluded.sequence_num,
                assigned_speed=excluded.assigned_speed,
                last_seen=excluded.last_seen,
                eta_kind=excluded.eta_kind
            WHERE tbfm_sequences.facility IS DISTINCT FROM excluded.facility
               OR tbfm_sequences.eta IS DISTINCT FROM excluded.eta
               OR tbfm_sequences.sequence_num IS DISTINCT FROM excluded.sequence_num
               OR tbfm_sequences.assigned_speed IS DISTINCT FROM excluded.assigned_speed
               OR tbfm_sequences.eta_kind IS DISTINCT FROM excluded.eta_kind
               OR tbfm_sequences.last_seen IS NULL
               OR tbfm_sequences.last_seen < ?
        """, (meter_fix, facility, flight_id, eta, sequence_num, assigned_speed,
              now, eta_kind, _heartbeat_cutoff_iso()))


def get_surface_movement_count(airport: str, max_age_seconds: float = 3600) -> int:
    """STDDS/ASDE-X surface movement events at `airport` in the last max_age_seconds (2026-11-01).
    The live measure behind the asdex_movements_hour escalation baseline
    (scripts/build-escalation-baseline.py counts the same events per hour). event_time is ISO
    8601 UTC, so a plain string comparison against an ISO cutoff is correct."""
    cutoff = (datetime.utcnow() - timedelta(seconds=max_age_seconds)).strftime("%Y-%m-%dT%H:%M:%S")
    with conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM surface_movement_events WHERE airport=? AND event_time > ?",
            (airport, cutoff),
        ).fetchone()
    return row["n"] if row else 0


def get_active_tbfm_sequence_count(meter_fix: str, max_age_seconds: float = 1800) -> int:
    """Count of flights CURRENTLY sequenced at meter_fix -- last_seen within
    max_age_seconds (default 1800s/30min, matching the queue-dwell
    assumption already baked into ingest/parsers/tbfm_parser.py's own
    _TBFM_WATCHLIST_DEDUP comment: "TBFM re-sends the same sequence/ETA on
    a short cadence while a flight sits in the metering queue").

    Added 2026-08-30 (real bug found live): check_tbfm_alerts() was
    comparing its _MIN_SEQ_FOR_ALERT (5) floor against len(sequences) from
    a SINGLE incoming SWIM message, not the fix's actual current queue --
    TBFM sends incremental per-flight updates, so a real 40+-aircraft
    queue at one fix (confirmed live: ZDC had 57, DC_MET 43) never
    produced a batch anywhere near 5 in one message, permanently
    suppressing every TBFM alert regardless of real congestion. This is
    the live-queue-size query the threshold should have been checking
    against all along.

    tbfm_sequences.last_seen is stored as an ISO 8601 UTC string
    ("%Y-%m-%dT%H:%M:%SZ", see upsert_tbfm_sequence() above) -- plain
    string comparison against another ISO-formatted cutoff works correctly
    here since both sides share that exact format (no timezone-offset
    variants to normalize)."""
    cutoff = (datetime.utcnow() - timedelta(seconds=max_age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        row = c.execute(
            "SELECT COUNT(*) AS n FROM tbfm_sequences WHERE meter_fix=? AND last_seen > ?",
            (meter_fix, cutoff),
        ).fetchone()
    return row["n"] if row else 0


SCHEMA_V7 = """
-- Aircraft seen by local UltraFeeder ADS-B receiver.
-- One row per ICAO hex, updated in-place on each position report.
CREATE TABLE IF NOT EXISTS local_aircraft (
    icao_hex        TEXT PRIMARY KEY,
    callsign        TEXT,
    registration    TEXT,
    aircraft_type   TEXT,
    operator        TEXT,
    latitude        REAL,
    longitude       REAL,
    altitude_ft     INTEGER,
    ground_speed    INTEGER,
    track_deg       REAL,
    squawk          TEXT,
    on_ground       INTEGER DEFAULT 0,
    rssi            REAL,
    distance_nm     REAL,
    last_seen       TEXT NOT NULL,
    first_seen      TEXT NOT NULL,
    source          TEXT DEFAULT 'ultrafeeder'
);

-- ACARS messages decoded by acarsdec and routed through acarsrouter.
CREATE TABLE IF NOT EXISTS acars_messages (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at         TEXT NOT NULL,
    freq_mhz            REAL,
    icao_hex            TEXT,
    tail                TEXT,
    flight              TEXT,
    msg_type            TEXT,
    label               TEXT,
    block_id            TEXT,
    ack                 TEXT,
    mode                TEXT,
    msg_text            TEXT,
    raw                 TEXT,
    watchlist_hit       INTEGER DEFAULT 0,
    watchlist_entry_id  TEXT
);

-- Local airspace proximity and emergency alerts (separate from watchlist_history).
CREATE TABLE IF NOT EXISTS local_airspace_alerts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    fired_at            TEXT NOT NULL,
    alert_type          TEXT NOT NULL,
    icao_hex            TEXT,
    callsign            TEXT,
    registration        TEXT,
    distance_nm         REAL,
    altitude_ft         INTEGER,
    squawk              TEXT,
    watchlist_entry_id  TEXT,
    payload             TEXT,
    ntfy_fired          INTEGER DEFAULT 0
);
"""


def init_db_v7() -> None:
    """Apply v7 schema (local ADS-B + ACARS tables). Called at startup."""
    with conn() as c:
        c.executescript(SCHEMA_V7)


SCHEMA_V8 = """
ALTER TABLE watchlist_history ADD COLUMN ntfy_fired   INTEGER DEFAULT 1;
ALTER TABLE watchlist_history ADD COLUMN ntfy_priority INTEGER DEFAULT 3;
"""


def init_db_v8() -> None:
    """Apply v8 schema — adds ntfy_fired/ntfy_priority to watchlist_history."""
    with conn() as c:
        for stmt in SCHEMA_V8.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    c.execute(stmt)
                except Exception:
                    pass  # column already exists on subsequent startups



def upsert_local_aircraft(icao_hex: str, callsign: str | None,
                          registration: str | None, aircraft_type: str | None,
                          latitude: float | None, longitude: float | None,
                          altitude_ft: int | None, ground_speed: int | None,
                          track_deg: float | None, squawk: str | None,
                          on_ground: int, rssi: float | None,
                          distance_nm: float | None, last_seen: str,
                          source: str = "ultrafeeder") -> None:
    now = last_seen
    with conn() as c:
        c.execute("""
            INSERT INTO local_aircraft
                (icao_hex, callsign, registration, aircraft_type, latitude,
                 longitude, altitude_ft, ground_speed, track_deg, squawk,
                 on_ground, rssi, distance_nm, last_seen, first_seen, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(icao_hex) DO UPDATE SET
                callsign=excluded.callsign,
                registration=excluded.registration,
                aircraft_type=excluded.aircraft_type,
                latitude=excluded.latitude,
                longitude=excluded.longitude,
                altitude_ft=excluded.altitude_ft,
                ground_speed=excluded.ground_speed,
                track_deg=excluded.track_deg,
                squawk=excluded.squawk,
                on_ground=excluded.on_ground,
                rssi=excluded.rssi,
                distance_nm=excluded.distance_nm,
                last_seen=excluded.last_seen,
                source=excluded.source
        """, (icao_hex, callsign, registration, aircraft_type, latitude,
              longitude, altitude_ft, ground_speed, track_deg, squawk,
              on_ground, rssi, distance_nm, last_seen, now, source))


def get_local_aircraft(max_age_seconds: int = 120) -> list[dict]:
    """Return aircraft seen within max_age_seconds."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
              ).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM local_aircraft
            WHERE last_seen >= ?
            ORDER BY distance_nm ASC
        """, (cutoff,)).fetchall()
        return [dict(r) for r in rows]


def insert_acars_message(received_at: str, freq_mhz: float | None,
                         icao_hex: str | None, tail: str | None,
                         flight: str | None, msg_type: str | None,
                         label: str | None, block_id: str | None,
                         ack: str | None, mode: str | None,
                         msg_text: str | None, raw: str | None,
                         watchlist_hit: int = 0,
                         watchlist_entry_id: str | None = None,
                         acars_flags: str | None = None) -> None:
    """acars_flags (2026-10-18, migration 0081 / SQLite v50): comma-joined type
    flags from common.acars_flags.to_column(), NULL when none."""
    with conn() as c:
        c.execute("""
            INSERT INTO acars_messages
                (received_at, freq_mhz, icao_hex, tail, flight, msg_type,
                 label, block_id, ack, mode, msg_text, raw,
                 watchlist_hit, watchlist_entry_id, acars_flags)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (received_at, freq_mhz, icao_hex, tail, flight, msg_type,
              label, block_id, ack, mode, msg_text, raw,
              watchlist_hit, watchlist_entry_id, acars_flags))



def insert_local_airspace_alert(fired_at: str, alert_type: str,
                                icao_hex: str | None, callsign: str | None,
                                registration: str | None,
                                distance_nm: float | None,
                                altitude_ft: int | None, squawk: str | None,
                                watchlist_entry_id: str | None,
                                payload: dict | None,
                                ntfy_fired: int = 0) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO local_airspace_alerts
                (fired_at, alert_type, icao_hex, callsign, registration,
                 distance_nm, altitude_ft, squawk, watchlist_entry_id,
                 payload, ntfy_fired)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (fired_at, alert_type, icao_hex, callsign, registration,
              distance_nm, altitude_ft, squawk, watchlist_entry_id,
              json.dumps(payload) if payload else None, ntfy_fired))


def get_local_airspace_alerts_recent(entry_id: str, alert_type: str,
                                     max_age_seconds: int = 300) -> list[dict]:
    """Check if an alert fired recently (for deduplication)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=max_age_seconds)
              ).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        rows = c.execute("""
            SELECT * FROM local_airspace_alerts
            WHERE watchlist_entry_id=? AND alert_type=? AND fired_at >= ?
        """, (entry_id, alert_type, cutoff)).fetchall()
        return [dict(r) for r in rows]


def upsert_itws_alert(airport: str, product_type: str, severity: int | None,
                      detail: str | None, valid_time: str,
                      expires_time: str | None, raw_json: str) -> None:
    """2026-10-19 (lean-out L2, F9): ITWS re-broadcasts its current product
    state on nearly every SWIM message. Content = severity, detail,
    expires_time: a change is written at once. valid_time (stamped "now" by
    most handlers), raw_json (the payload incl. valid_time) and last_seen are
    heartbeat fields: refreshed with any change, otherwise only once
    last_seen is HEARTBEAT_TOUCH_S old. Readers: integrity check on
    valid_time (3600 s), CPS freshness on last_seen (1200 s)."""
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        c.execute("""
            INSERT INTO itws_alerts
                (airport, product_type, severity, detail, valid_time,
                 expires_time, raw_json, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(airport, product_type) DO UPDATE SET
                severity=excluded.severity,
                detail=excluded.detail,
                valid_time=excluded.valid_time,
                expires_time=excluded.expires_time,
                raw_json=excluded.raw_json,
                last_seen=excluded.last_seen
            WHERE itws_alerts.severity IS DISTINCT FROM excluded.severity
               OR itws_alerts.detail IS DISTINCT FROM excluded.detail
               OR itws_alerts.expires_time IS DISTINCT FROM excluded.expires_time
               OR itws_alerts.last_seen IS NULL
               OR itws_alerts.last_seen < ?
        """, (airport, product_type, severity, detail, valid_time,
              expires_time, raw_json, now, _heartbeat_cutoff_iso()))


# 2026-11-27 (docs/SWIM_PARSER_SPEC.md, ITWS): the recorded products' tables. Postgres: pg_schema
# 0090_itws_products.sql; this is its SQLite twin, created lazily as for swim_message_census.
_ITWS_PRODUCTS_DDL = (
    """CREATE TABLE IF NOT EXISTS itws_forecast_accuracy (
        airport TEXT NOT NULL, generation_time TEXT NOT NULL,
        sa30 DOUBLE PRECISION, sa60 DOUBLE PRECISION, sr30 DOUBLE PRECISION, sr60 DOUBLE PRECISION,
        wa30 DOUBLE PRECISION, wa60 DOUBLE PRECISION, wr30 DOUBLE PRECISION, wr60 DOUBLE PRECISION,
        received_at TEXT NOT NULL,
        PRIMARY KEY (airport, generation_time))""",
    """CREATE TABLE IF NOT EXISTS itws_runway_alerts (
        airport TEXT NOT NULL, region_id TEXT NOT NULL, rwy_config TEXT, alert_type TEXT,
        value_kt DOUBLE PRECISION, first_loc TEXT, last_loc TEXT,
        llwas_dir DOUBLE PRECISION, llwas_kt DOUBLE PRECISION,
        radar_impaired INTEGER, llwas_impaired INTEGER,
        wind_dir DOUBLE PRECISION, wind_kt DOUBLE PRECISION, gust_kt DOUBLE PRECISION,
        alert_time TEXT, valid_until TEXT, changed_at TEXT NOT NULL, last_seen TEXT NOT NULL,
        PRIMARY KEY (airport, region_id))""",
    """CREATE TABLE IF NOT EXISTS itws_wx_hourly (
        airport TEXT NOT NULL, hour_start TEXT NOT NULL,
        max_level INTEGER NOT NULL, near_max_level INTEGER NOT NULL,
        max_heavy_cells INTEGER NOT NULL, samples INTEGER NOT NULL,
        last_generation TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY (airport, hour_start))""",
    """CREATE TABLE IF NOT EXISTS itws_wind_profiles (
        airport TEXT NOT NULL, location TEXT NOT NULL, generation_time TEXT NOT NULL,
        grid_row INTEGER, grid_col INTEGER, levels_json TEXT NOT NULL,
        changed_at TEXT NOT NULL, last_seen TEXT NOT NULL,
        PRIMARY KEY (airport, location))""",
    # 2026-12-26: TRACON hazard map detections (pg_schema/0113_itws_detections.sql)
    """CREATE TABLE IF NOT EXISTS itws_detections (
        site TEXT NOT NULL, product TEXT NOT NULL, generation_time TEXT NOT NULL,
        radar TEXT NOT NULL DEFAULT '', det_key TEXT NOT NULL, kind TEXT NOT NULL,
        value_kt DOUBLE PRECISION, radius_m DOUBLE PRECISION, range_nm DOUBLE PRECISION, forecasts INTEGER,
        fields_json TEXT NOT NULL, received_at TEXT NOT NULL,
        PRIMARY KEY (site, product, generation_time, radar, det_key))""",
)


def _itws_products_ddl(c) -> None:
    from common import db_backend
    if db_backend.backend() != "postgres":
        for ddl in _ITWS_PRODUCTS_DDL:
            c.execute(ddl)


def add_itws_forecast_accuracy(rows: list[dict]) -> None:
    """One row per (airport, generation_time); a re-delivered product is ignored (insert-once)."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        _itws_products_ddl(c)
        for r in rows:
            c.execute("""
                INSERT INTO itws_forecast_accuracy
                    (airport, generation_time, sa30, sa60, sr30, sr60, wa30, wa60, wr30, wr60, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (airport, generation_time) DO NOTHING
            """, (r["airport"], r["generation_time"], r.get("sa30"), r.get("sa60"), r.get("sr30"),
                  r.get("sr60"), r.get("wa30"), r.get("wa60"), r.get("wr30"), r.get("wr60"), now))


def add_itws_detections(rows: list[dict]) -> None:
    """2026-12-26: one row per (site, product, generation time, radar, detection); a re-delivered map is ignored
    (insert-once). Written only when a map holds a detection, so a quiet map costs nothing here."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        _itws_products_ddl(c)
        for r in rows:
            c.execute("""
                INSERT INTO itws_detections
                    (site, product, generation_time, radar, det_key, kind, value_kt, radius_m, range_nm, forecasts,
                     fields_json, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (site, product, generation_time, radar, det_key) DO NOTHING
            """, (r["site"], r["product"], r["generation_time"], r.get("radar") or "", r["det_key"], r["kind"],
                  r.get("value_kt"), r.get("radius_m"), r.get("range_nm"), r.get("forecasts"),
                  r.get("fields_json") or "{}", now))


def upsert_itws_runway_alerts(rows: list[dict]) -> None:
    """Latest state per (airport, alert region). Content = runway config, alert type and value, locations,
    impairment flags: a change is written at once (changed_at moves). Winds, alert/valid times and last_seen
    are heartbeat fields, refreshed with a change or once last_seen is HEARTBEAT_TOUCH_S old (same rule as
    upsert_itws_alert), so an unchanged quiet region costs no write per message."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff = _heartbeat_cutoff_iso()
    with conn() as c:
        _itws_products_ddl(c)
        for r in rows:
            c.execute("""
                INSERT INTO itws_runway_alerts
                    (airport, region_id, rwy_config, alert_type, value_kt, first_loc, last_loc,
                     llwas_dir, llwas_kt, radar_impaired, llwas_impaired, wind_dir, wind_kt, gust_kt,
                     alert_time, valid_until, changed_at, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (airport, region_id) DO UPDATE SET
                    rwy_config=excluded.rwy_config, alert_type=excluded.alert_type, value_kt=excluded.value_kt,
                    first_loc=excluded.first_loc, last_loc=excluded.last_loc,
                    llwas_dir=excluded.llwas_dir, llwas_kt=excluded.llwas_kt,
                    radar_impaired=excluded.radar_impaired, llwas_impaired=excluded.llwas_impaired,
                    wind_dir=excluded.wind_dir, wind_kt=excluded.wind_kt, gust_kt=excluded.gust_kt,
                    alert_time=excluded.alert_time, valid_until=excluded.valid_until,
                    changed_at=CASE WHEN itws_runway_alerts.rwy_config IS DISTINCT FROM excluded.rwy_config
                                      OR itws_runway_alerts.alert_type IS DISTINCT FROM excluded.alert_type
                                      OR itws_runway_alerts.value_kt IS DISTINCT FROM excluded.value_kt
                                      OR itws_runway_alerts.first_loc IS DISTINCT FROM excluded.first_loc
                                      OR itws_runway_alerts.last_loc IS DISTINCT FROM excluded.last_loc
                                      OR itws_runway_alerts.radar_impaired IS DISTINCT FROM excluded.radar_impaired
                                      OR itws_runway_alerts.llwas_impaired IS DISTINCT FROM excluded.llwas_impaired
                                    THEN excluded.changed_at ELSE itws_runway_alerts.changed_at END,
                    last_seen=excluded.last_seen
                WHERE itws_runway_alerts.rwy_config IS DISTINCT FROM excluded.rwy_config
                   OR itws_runway_alerts.alert_type IS DISTINCT FROM excluded.alert_type
                   OR itws_runway_alerts.value_kt IS DISTINCT FROM excluded.value_kt
                   OR itws_runway_alerts.first_loc IS DISTINCT FROM excluded.first_loc
                   OR itws_runway_alerts.last_loc IS DISTINCT FROM excluded.last_loc
                   OR itws_runway_alerts.radar_impaired IS DISTINCT FROM excluded.radar_impaired
                   OR itws_runway_alerts.llwas_impaired IS DISTINCT FROM excluded.llwas_impaired
                   OR itws_runway_alerts.last_seen < ?
            """, (r["airport"], r["region_id"], r.get("rwy_config"), r.get("alert_type"), r.get("value_kt"),
                  r.get("first_loc"), r.get("last_loc"), r.get("llwas_dir"), r.get("llwas_kt"),
                  r.get("radar_impaired"), r.get("llwas_impaired"), r.get("wind_dir"), r.get("wind_kt"),
                  r.get("gust_kt"), r.get("alert_time"), r.get("valid_until"), now, now, cutoff))


def add_itws_wx_hourly(rows: list[dict]) -> None:
    """Hourly precipitation maxima per airport from the decoded 5 nm grid (the grid itself is never stored).
    Keyed on the product's generation time: a re-delivered or second packet of the same generation changes
    nothing; a new generation raises the maxima and counts one sample."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        _itws_products_ddl(c)
        for r in rows:
            gen = r["generation_time"]
            c.execute("""
                INSERT INTO itws_wx_hourly
                    (airport, hour_start, max_level, near_max_level, max_heavy_cells, samples,
                     last_generation, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT (airport, hour_start) DO UPDATE SET
                    max_level=CASE WHEN excluded.max_level > itws_wx_hourly.max_level
                                   THEN excluded.max_level ELSE itws_wx_hourly.max_level END,
                    near_max_level=CASE WHEN excluded.near_max_level > itws_wx_hourly.near_max_level
                                        THEN excluded.near_max_level ELSE itws_wx_hourly.near_max_level END,
                    max_heavy_cells=CASE WHEN excluded.max_heavy_cells > itws_wx_hourly.max_heavy_cells
                                         THEN excluded.max_heavy_cells ELSE itws_wx_hourly.max_heavy_cells END,
                    samples=itws_wx_hourly.samples + 1,
                    last_generation=excluded.last_generation, updated_at=excluded.updated_at
                WHERE itws_wx_hourly.last_generation IS DISTINCT FROM excluded.last_generation
            """, (r["airport"], gen[:13] + ":00:00Z", int(r["max_level"]), int(r["near_max_level"]),
                  int(r["heavy_cells"]), gen, now))


def upsert_itws_wind_profiles(rows: list[dict]) -> None:
    """Latest wind profile per (airport, location); written when the levels change, otherwise only as a
    heartbeat (HEARTBEAT_TOUCH_S)."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cutoff = _heartbeat_cutoff_iso()
    with conn() as c:
        _itws_products_ddl(c)
        for r in rows:
            c.execute("""
                INSERT INTO itws_wind_profiles
                    (airport, location, generation_time, grid_row, grid_col, levels_json, changed_at, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (airport, location) DO UPDATE SET
                    generation_time=excluded.generation_time, grid_row=excluded.grid_row,
                    grid_col=excluded.grid_col, levels_json=excluded.levels_json,
                    changed_at=CASE WHEN itws_wind_profiles.levels_json IS DISTINCT FROM excluded.levels_json
                                    THEN excluded.changed_at ELSE itws_wind_profiles.changed_at END,
                    last_seen=excluded.last_seen
                WHERE itws_wind_profiles.levels_json IS DISTINCT FROM excluded.levels_json
                   OR itws_wind_profiles.last_seen < ?
            """, (r["airport"], r["location"], r["generation_time"], r.get("grid_row"), r.get("grid_col"),
                  r["levels_json"], now, now, cutoff))


def get_active_itws_alerts(airport: str | None = None) -> list[dict]:
    with conn() as c:
        if airport:
            rows = c.execute(
                "SELECT * FROM itws_alerts WHERE airport=? ORDER BY valid_time DESC",
                (airport,)).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM itws_alerts ORDER BY airport, valid_time DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def get_active_flight_events(airports: list[str] | None = None,
                             max_age_seconds: int = 3600) -> list[dict]:
    """Return flight events updated within max_age_seconds, optionally for given airports."""
    cutoff = time.time() - max_age_seconds
    with conn() as c:
        if airports:
            placeholders = ",".join("?" * len(airports))
            rows = c.execute(f"""
                SELECT * FROM flight_events
                WHERE updated_at > ?
                  AND (origin IN ({placeholders}) OR destination IN ({placeholders}))
                ORDER BY arrival_time ASC
            """, (cutoff, *airports, *airports)).fetchall()
        else:
            rows = c.execute("""
                SELECT * FROM flight_events
                WHERE updated_at > ?
                ORDER BY arrival_time ASC
            """, (cutoff,)).fetchall()
        return [dict(r) for r in rows]


# ── v9: brief_archive ─────────────────────────────────────────────────────────

SCHEMA_V9 = """
CREATE TABLE IF NOT EXISTS brief_archive (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at TEXT NOT NULL,          -- ISO-8601 UTC
    brief_type   TEXT NOT NULL DEFAULT 'ops',  -- 'ops' | 'daily'
    content      TEXT NOT NULL,
    source       TEXT NOT NULL DEFAULT 'skill'  -- 'skill' | 'manual'
);
CREATE INDEX IF NOT EXISTS idx_brief_archive_ts ON brief_archive (generated_at DESC);
"""


def init_db_v9() -> None:
    """Apply v9 schema — brief_archive table."""
    with conn() as c:
        c.executescript(SCHEMA_V9)


def archive_brief(content: str, brief_type: str = "ops",
                  source: str = "skill") -> None:
    """Store a brief in brief_archive. Called by ops_brief skill after write."""
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    with conn() as c:
        c.execute(
            "INSERT INTO brief_archive (generated_at, brief_type, content, source) VALUES (?,?,?,?)",
            (now, brief_type, content, source)
        )


def get_brief_history(limit: int = 7, brief_type: str | None = None) -> list[dict]:
    """Return the last `limit` briefs, newest first. Optional brief_type filter ('ops'|'weekly')."""
    with conn() as c:
        if brief_type:
            rows = c.execute(
                "SELECT id, generated_at, brief_type, source FROM brief_archive "
                "WHERE brief_type=? ORDER BY generated_at DESC LIMIT ?",
                (brief_type, limit)
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT id, generated_at, brief_type, source FROM brief_archive ORDER BY generated_at DESC LIMIT ?",
                (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


def get_brief_by_id(brief_id: int) -> dict | None:
    """Return a single archived brief by ID."""
    with conn() as c:
        row = c.execute(
            "SELECT * FROM brief_archive WHERE id=?", (brief_id,)
        ).fetchone()
        return dict(row) if row else None


# ── Schema V10 — OSINT scopes and items ───────────────────────────────────────

SCHEMA_V10 = """
CREATE TABLE IF NOT EXISTS osint_scopes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    label           TEXT    NOT NULL,
    scope_type      TEXT    NOT NULL DEFAULT 'keyword',
    query_terms     TEXT    NOT NULL,
    feed_urls       TEXT    NOT NULL DEFAULT '',
    push_threshold  TEXT    NOT NULL DEFAULT 'HIGH',
    enabled         INTEGER NOT NULL DEFAULT 1,
    created_at      REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS osint_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_id        INTEGER REFERENCES osint_scopes(id) ON DELETE CASCADE,
    title           TEXT    NOT NULL,
    url             TEXT    NOT NULL,
    source_name     TEXT,
    published_at    REAL,
    ingested_at     REAL    NOT NULL,
    score           INTEGER NOT NULL DEFAULT 0,
    score_label     TEXT    NOT NULL DEFAULT 'LOW',
    narrative       TEXT,
    pushed_at       REAL,
    content_hash    TEXT    UNIQUE NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_osint_items_scope
    ON osint_items(scope_id);
CREATE INDEX IF NOT EXISTS idx_osint_items_score
    ON osint_items(score DESC);
CREATE INDEX IF NOT EXISTS idx_osint_items_ingested
    ON osint_items(ingested_at DESC);
"""


def init_db_v10() -> None:
    """Apply v10 schema — OSINT scopes and items."""
    with conn() as c:
        c.executescript(SCHEMA_V10)


# ── OSINT scope helpers ────────────────────────────────────────────────────────

def osint_add_scope(label: str, scope_type: str, query_terms: str,
                    feed_urls: str = "", push_threshold: str = "HIGH",
                    event_name: str = "", audience: str = "", genre: str = "") -> int:
    """Create a new OSINT scope. Returns the new id.

    event_name/audience/genre (2026-08-12, SCHEMA_V32): optional structured
    metadata for scope_type="event" -- the specific named occurrence, who
    attends it, and what kind of event it is. Empty string (not NULL) when
    unused so existing callers/scope types are unaffected."""
    import time as _time
    with conn() as c:
        cur = c.execute(
            """INSERT INTO osint_scopes
               (label, scope_type, query_terms, feed_urls, push_threshold,
                event_name, audience, genre, enabled, created_at)
               VALUES (?,?,?,?,?,?,?,?,1,?)
               RETURNING id""",
            (label, scope_type, query_terms, feed_urls, push_threshold,
             event_name, audience, genre, _time.time()),
        )
        # .lastrowid is SQLite-only -- see board_insert()'s comment above.
        return cur.fetchone()["id"]


def osint_get_scopes(enabled_only: bool = True) -> list[dict]:
    with conn() as c:
        if enabled_only:
            rows = c.execute(
                "SELECT * FROM osint_scopes WHERE enabled=1 ORDER BY label"
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM osint_scopes ORDER BY label"
            ).fetchall()
    return [dict(r) for r in rows]


def osint_get_scope(scope_id: int) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM osint_scopes WHERE id=?", (scope_id,)).fetchone()
    return dict(row) if row else None


def osint_update_scope(scope_id: int, **kwargs) -> bool:
    """Update specific fields on a scope. Allowed: label, scope_type, query_terms,
    feed_urls, push_threshold, enabled, event_name, audience, genre."""
    allowed = {"label", "scope_type", "query_terms", "feed_urls", "push_threshold",
               "enabled", "event_name", "audience", "genre"}
    updates = {k: v for k, v in kwargs.items() if k in allowed}
    if not updates:
        return False
    set_clause = ", ".join(f"{k}=?" for k in updates)
    with conn() as c:
        c.execute(f"UPDATE osint_scopes SET {set_clause} WHERE id=?",
                  (*updates.values(), scope_id))
    return True


def osint_delete_scope(scope_id: int) -> bool:
    with conn() as c:
        c.execute("DELETE FROM osint_scopes WHERE id=?", (scope_id,))
    return True


# ── OSINT item helpers ─────────────────────────────────────────────────────────

def osint_save_item(scope_id: int, title: str, url: str, source_name: str | None,
                    published_at: float | None, score: int, score_label: str,
                    narrative: str | None, content_hash: str,
                    headline: str | None = None, outlet: str | None = None,
                    story_key: str | None = None) -> bool:
    """
    Persist one scored OSINT item. Returns True if new, False if already exists.
    Uses INSERT OR IGNORE so duplicate content_hash is a silent no-op.

    headline/outlet/story_key (2026-08-12, SCHEMA_V33): optional cross-outlet
    story-clustering fields -- see osint_monitor._split_headline_outlet /
    _story_key. Callers not aware of clustering can omit them.
    """
    import time as _time
    with conn() as c:
        cur = c.execute(
            """INSERT OR IGNORE INTO osint_items
               (scope_id, title, url, source_name, published_at,
                ingested_at, score, score_label, narrative, content_hash,
                headline, outlet, story_key)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (scope_id, title, url, source_name, published_at,
             _time.time(), score, score_label, narrative, content_hash,
             headline, outlet, story_key),
        )
        return cur.rowcount > 0


def osint_item_exists(content_hash: str) -> bool:
    """True when an OSINT item with this content_hash is already stored.

    2026-10-19 (lean-out L2, F7): osint_monitor asks this BEFORE it calls the
    model, so an already-stored HIGH item is never re-narrated (the narrative
    used to be generated and then thrown away by osint_save_item's INSERT OR
    IGNORE). content_hash is UNIQUE on osint_items, so this is one index probe.
    """
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM osint_items WHERE content_hash = ? LIMIT 1",
            (content_hash,),
        ).fetchone()
        return row is not None


def osint_get_feed(scope_id: int | None = None, min_score: int = 0,
                   limit: int = 50, scope_types: list[str] | None = None,
                   exclude_scope_types: list[str] | None = None,
                   max_age_s: float | None = None) -> list[dict]:
    """Return recent OSINT items, newest first. Optionally filtered by scope.

    2026-12-22: scope_types / exclude_scope_types filter on the scope's type, and
    max_age_s drops items published (else ingested) longer ago than that. The runner
    Events tile asks once per panel with these, so the two busy scopes no longer fill
    the one shared page and leave the events and market panels nearly empty."""
    import time as _time
    where = ["i.score>=?"]
    args: list = [min_score]
    if scope_id is not None:
        where.append("i.scope_id=?")
        args.append(scope_id)
    if scope_types:
        where.append("s.scope_type IN (" + ",".join("?" * len(scope_types)) + ")")
        args.extend(scope_types)
    if exclude_scope_types:
        where.append("s.scope_type NOT IN (" + ",".join("?" * len(exclude_scope_types)) + ")")
        args.extend(exclude_scope_types)
    if max_age_s is not None:
        where.append("COALESCE(i.published_at, i.ingested_at)>=?")
        args.append(_time.time() - max_age_s)
    args.append(limit)
    with conn() as c:
        rows = c.execute(
            "SELECT i.*, s.label AS scope_label, s.scope_type AS scope_type"
            " FROM osint_items i JOIN osint_scopes s ON s.id=i.scope_id"
            " WHERE " + " AND ".join(where) +
            " ORDER BY i.ingested_at DESC LIMIT ?",
            tuple(args),
        ).fetchall()
    return [dict(r) for r in rows]


def osint_get_unpushed(min_score: int = 7) -> list[dict]:
    """Items that have never been pushed and meet the score threshold."""
    with conn() as c:
        rows = c.execute(
            """SELECT i.*, s.label AS scope_label, s.push_threshold
               FROM osint_items i JOIN osint_scopes s ON s.id=i.scope_id
               WHERE i.pushed_at IS NULL
                 AND i.score >= ?
                 AND s.enabled = 1
               ORDER BY i.score DESC, i.ingested_at DESC""",
            (min_score,),
        ).fetchall()
    return [dict(r) for r in rows]


def osint_mark_pushed(item_id: int) -> None:
    import time as _time
    with conn() as c:
        c.execute("UPDATE osint_items SET pushed_at=? WHERE id=?",
                  (_time.time(), item_id))


def osint_delete_items_by_outlet(outlets: list[str], host_parts: tuple[str, ...] = ()) -> int:
    """2026-12-26: delete stored items whose outlet (case ignored) is in `outlets`, or whose URL holds one of
    `host_parts`. Returns count deleted. Used for the osint drop list (stock-content sites)."""
    names = [o.lower() for o in outlets if o]
    clauses, args = [], []
    if names:
        clauses.append(f"LOWER(COALESCE(outlet, '')) IN ({','.join('?' * len(names))})")
        args += names
    for part in host_parts:
        clauses.append("LOWER(COALESCE(url, '')) LIKE ?")
        args.append(f"%://%{part.lower()}%")
    if not clauses:
        return 0
    with conn() as c:
        cur = c.execute(f"DELETE FROM osint_items WHERE {' OR '.join(clauses)}", args)
    return cur.rowcount


def osint_prune_items(max_age_days: int = 30) -> int:
    """Delete items older than max_age_days. Returns count deleted."""
    import time as _time
    cutoff = _time.time() - (max_age_days * 86400)
    with conn() as c:
        cur = c.execute("DELETE FROM osint_items WHERE ingested_at < ?", (cutoff,))
    return cur.rowcount


# ── FAA Aircraft Registry (V11) ────────────────────────────────────────────────

SCHEMA_V11 = """
CREATE TABLE IF NOT EXISTS faa_aircraft_registry (
    n_number        TEXT    PRIMARY KEY,
    mode_s_hex      TEXT,
    serial_number   TEXT,
    mfr_mdl_code    TEXT,
    year_mfr        TEXT,
    registrant_name TEXT,
    city            TEXT,
    state           TEXT,
    status_code     TEXT,
    type_aircraft   TEXT,
    type_engine     TEXT,
    expiration_date TEXT,
    last_action_date TEXT,
    cert_issue_date TEXT,
    updated_at      REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_faa_reg_hex
    ON faa_aircraft_registry(mode_s_hex);
CREATE INDEX IF NOT EXISTS idx_faa_reg_status
    ON faa_aircraft_registry(status_code);

CREATE TABLE IF NOT EXISTS faa_ladd_aircraft (
    n_number        TEXT    PRIMARY KEY,
    updated_at      REAL    NOT NULL
);

CREATE TABLE IF NOT EXISTS faa_registry_meta (
    key             TEXT    PRIMARY KEY,
    value           TEXT    NOT NULL
);
"""


def init_db_v11() -> None:
    """Apply v11 schema — FAA aircraft registry + LADD list."""
    with conn() as c:
        c.executescript(SCHEMA_V11)


def faa_upsert_aircraft(records: list[dict]) -> int:
    """Bulk upsert FAA registry records. Returns count upserted."""
    import time as _time
    now = _time.time()
    sql = """
        INSERT INTO faa_aircraft_registry
            (n_number, mode_s_hex, serial_number, mfr_mdl_code, year_mfr,
             registrant_name, city, state, status_code, type_aircraft,
             type_engine, expiration_date, last_action_date, cert_issue_date,
             updated_at)
        VALUES
            (:n_number, :mode_s_hex, :serial_number, :mfr_mdl_code, :year_mfr,
             :registrant_name, :city, :state, :status_code, :type_aircraft,
             :type_engine, :expiration_date, :last_action_date, :cert_issue_date,
             :updated_at)
        ON CONFLICT(n_number) DO UPDATE SET
            mode_s_hex       = excluded.mode_s_hex,
            serial_number    = excluded.serial_number,
            mfr_mdl_code     = excluded.mfr_mdl_code,
            year_mfr         = excluded.year_mfr,
            registrant_name  = excluded.registrant_name,
            city             = excluded.city,
            state            = excluded.state,
            status_code      = excluded.status_code,
            type_aircraft    = excluded.type_aircraft,
            type_engine      = excluded.type_engine,
            expiration_date  = excluded.expiration_date,
            last_action_date = excluded.last_action_date,
            cert_issue_date  = excluded.cert_issue_date,
            updated_at       = excluded.updated_at
    """
    for r in records:
        r["updated_at"] = now
    with conn() as c:
        c.executemany(sql, records)
    return len(records)


def faa_upsert_ladd(n_numbers: list[str]) -> int:
    """ADD these identifiers to the LADD list; never delete one. Returns the final count.

    2026-12-01 (operator): "There should NEVER be a replace, only add / remove / check (validate)." Until today this
    was DELETE + re-insert (647d4369, 2026-06-15, written for the old automated full-file weekly fetch), and the
    manual import inherited it on 2026-08-31 (dced5986), so every import since dropped any listed entry that was
    absent from that day's file even when no removal file named it (2026-12-01: 100 of them). Now: an entry leaves
    the list ONLY through a removal file (scripts/import-ladd-filter.py --remove, faa_ladd_removals). An empty input
    adds nothing and is logged (the 2026-08-25 C-31 lesson: an empty parse is a failed fetch).
    """
    n_numbers = sorted({n.strip().upper() for n in n_numbers if n and n.strip()})
    if not n_numbers:
        log.error("faa_upsert_ladd: empty input -- nothing added; the existing %d entries stay", faa_ladd_count())
        return faa_ladd_count()
    import time as _time
    now = _time.time()
    with conn() as c:
        c.executemany(
            "INSERT OR IGNORE INTO faa_ladd_aircraft (n_number, updated_at) VALUES (?, ?)",
            [(n, now) for n in n_numbers],
        )
    return faa_ladd_count()


def faa_ladd_count() -> int:
    with conn() as c:
        row = c.execute("SELECT COUNT(*) AS n FROM faa_ladd_aircraft").fetchone()
        return row["n"] if row else 0


def _safe_mark_and_sweep(table: str, cutoff_epoch: float) -> int:
    """Shared guard for every mark-and-sweep registry prune (delete rows not
    touched since cutoff_epoch, meaning they dropped out of the latest
    full-reimport). Added 2026-08-26 (Opus blind review C-7, same bug class
    as C-31's faa_upsert_ladd() empty-replace guard, just a different shape
    of it): the per-caller comments claiming the try/except around the
    upsert loop already "guards" this were wrong -- an exception-free run
    that upserts ZERO rows (a 200-OK non-CSV response, an empty-but-valid
    parse, a silently-truncated body) never raises, so cutoff_epoch predates
    every existing row and this deleted the ENTIRE table -- confirmed live
    for both faa_aircraft_registry (316,222 rows) and
    opensky_aircraft_registry (519,991 rows). Building the guard here once,
    inside the sweep itself, means every current and future caller gets it
    for free instead of each fetcher needing to remember its own
    total_upserted-before-sweeping check (which is exactly what was missing
    here and is easy to forget again).

    Refuses the delete if it would remove every row in a non-empty table --
    that specific shape (survivors=0, existing>0) is what "this run upserted
    nothing" looks like, and a full-table wipe from a stale-data prune is
    never the intended outcome of an ordinary sweep."""
    with conn() as c:
        existing = c.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        if existing == 0:
            return 0
        survivors = c.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE updated_at >= ?", (cutoff_epoch,)
        ).fetchone()["n"]
        if survivors == 0:
            log.error(
                "%s: refusing mark-and-sweep -- this run's cutoff predates "
                "ALL %d existing rows, meaning the upsert step touched "
                "nothing (likely a bad/empty upstream response), not that "
                "every row genuinely dropped out of the source. Leaving the "
                "table untouched.",
                table, existing,
            )
            return 0
        cur = c.execute(f"DELETE FROM {table} WHERE updated_at < ?", (cutoff_epoch,))
        return cur.rowcount


def faa_registry_sweep_removed(cutoff_epoch: float) -> int:
    """Delete rows not touched since cutoff_epoch -- i.e. aircraft that no
    longer appear in the source file (deregistered/removed). cutoff_epoch
    should be captured BEFORE the import run starts, so every row upserted
    during the run has updated_at >= cutoff_epoch and survives; anything
    older is from a prior run and genuinely missing from this one.
    Added 2026-07-21 -- the upsert-only import never pruned stale records
    before this. See _safe_mark_and_sweep() for the 2026-08-26 empty-run
    guard shared with opensky_registry_sweep_removed()."""
    return _safe_mark_and_sweep("faa_aircraft_registry", cutoff_epoch)


def faa_lookup_by_n_number(n_number: str) -> dict | None:
    """Look up a single aircraft by N-number (with or without leading N)."""
    key = n_number.upper().lstrip("N") if n_number.upper().startswith("N") else n_number.upper()
    with conn() as c:
        row = c.execute(
            "SELECT * FROM faa_aircraft_registry WHERE n_number=?", (key,)
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["ladd"] = faa_is_ladd(key)
    return d


def faa_lookup_by_hex(hex_code: str) -> dict | None:
    """Look up a single aircraft by ICAO mode-S hex."""
    key = hex_code.lower()
    with conn() as c:
        row = c.execute(
            "SELECT * FROM faa_aircraft_registry WHERE LOWER(mode_s_hex)=?", (key,)
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["ladd"] = faa_is_ladd(d["n_number"])
    return d


def ladd_lookup_keys(identifier: str) -> list[str]:
    """Every stored form an identifier can take in faa_ladd_aircraft.

    2026-10-08: the CUI filter files list US registrations WITH the leading N
    ("N01AB") and the import stores them as given, while the FAA registry
    stores them WITHOUT it ("01AB"). The old lookup stripped the N and matched
    nothing: 0 of 200 sampled US entries were found (security review 06).
    A callsign-shaped entry that merely starts with N ("NQQ000") is never
    stripped -- only an N followed by a digit is a US registration."""
    raw = (identifier or "").strip().upper()
    if not raw:
        return []
    keys = [raw]
    if len(raw) > 1 and raw[0] == "N" and raw[1].isdigit():
        keys.append(raw[1:])                       # N01AB -> 01AB (older rows)
    elif raw[0].isdigit():
        keys.append("N" + raw)                     # registry form 01AB -> N01AB
    return keys


_LADD_BATCH_CHUNK = 500

# 2026-11-02 (operator): FAA Privacy ICAO Address (PIA) aircraft broadcast a temporary
# hex that is not in the registry and fly under a third-party call sign. The FAA allows
# four providers (faa.gov/air_traffic/technology/equipadsb/privacy; NBAA ADS-B Privacy
# FAQ): FltPlan.com DCM ("DOTCOM"), ForeFlight FFL, FlightAware FWR, ARINCDirect XAA
# ("ROCKFISH"). There is no published PIA list, so a call sign of that shape (designator
# + 1-4 character flight number, the ICAO 7-character maximum) is treated as LADD-listed
# everywhere this function is the gate: the live filters, the withheld categories, the
# third-party lookup guard, ACARS, gate records and the demo scrub. Over-withholding a
# non-PIA flight under one of these privacy-only call signs is the intended direction.
PIA_CALLSIGN_PREFIXES = ("DCM", "FFL", "FWR", "XAA")
_PIA_CALLSIGN_RE = re.compile(r"^(?:%s)[0-9][0-9A-Z]{0,3}$" % "|".join(PIA_CALLSIGN_PREFIXES))


# Prefixes added later by poller/skills/pia_designator_watch.py (a provider newly named
# on the FAA privacy page) live in pia_callsign_prefixes; they are added to the code
# floor above, re-read at most every 10 minutes. A read failure keeps the floor.
_pia_cache: dict = {"at": 0.0, "re": _PIA_CALLSIGN_RE}
_PIA_REFRESH_S = 600


def _pia_re():
    now = time.time()
    if now - _pia_cache["at"] >= _PIA_REFRESH_S:
        _pia_cache["at"] = now
        extra: set[str] = set()
        try:
            with conn() as c:
                rows = c.execute("SELECT prefix FROM pia_callsign_prefixes").fetchall()
            extra = {str(r["prefix"]).upper() for r in rows if re.fullmatch(r"[A-Za-z]{3}", str(r["prefix"] or ""))}
        except Exception:  # noqa: BLE001 -- table absent or unreadable: the code floor applies
            extra = set()
        prefixes = sorted(set(PIA_CALLSIGN_PREFIXES) | extra)
        _pia_cache["re"] = re.compile(r"^(?:%s)[0-9][0-9A-Z]{0,3}$" % "|".join(prefixes))
    return _pia_cache["re"]


def is_pia_callsign(identifier: str | None) -> bool:
    """True for a third-party PIA call sign shape (a PIA prefix followed by digits)."""
    return bool(_pia_re().match((identifier or "").strip().upper()))


def faa_ladd_listed_batch(identifiers: Iterable[str]) -> set[str]:
    """The subset of `identifiers` (registrations in either form, foreign
    marks, flight-ID/callsign strings) that are on the LADD privacy list --
    ONE code path for the live platform (faa_is_ladd / faa_lookup_by_hex /
    airplanes_live._ladd_listed) and for scripts/scrub-demo-source.py's
    per-row gate (2026-10-16, operator: reuse the production filter, do not
    build a second LADD mechanism). Same table (faa_ladd_aircraft), same key
    expansion (ladd_lookup_keys), chunked IN queries through conn().

    Returns the matching INPUT identifiers (normalised upper-case). Raises
    on any database error -- the scrub treats that as fatal (fail closed);
    the live callers already treat a lookup failure as "listed"."""
    wanted: dict[str, str] = {}
    hits: set[str] = set()
    for ident in identifiers:
        raw = (ident or "").strip().upper()
        if not raw:
            continue
        if is_pia_callsign(raw):                     # 2026-11-02: PIA third-party call signs
            hits.add(raw)
            continue
        for k in ladd_lookup_keys(raw):
            wanted.setdefault(k, raw)
    if not wanted:
        return hits
    keys = list(wanted)
    with conn() as c:
        for i in range(0, len(keys), _LADD_BATCH_CHUNK):
            chunk = keys[i:i + _LADD_BATCH_CHUNK]
            rows = c.execute(
                "SELECT n_number FROM faa_ladd_aircraft WHERE n_number IN ("
                + ",".join("?" * len(chunk)) + ")",
                tuple(chunk),
            ).fetchall()
            for r in rows:
                hits.add(wanted[r["n_number"]])
    return hits


def faa_ladd_hex_batch(hexes: Iterable[str]) -> set[str]:
    """The subset of `hexes` (24-bit Mode S, any case) whose registry entry is
    LADD-listed, in two chunked queries instead of one full-table scan per
    hex (2026-10-17: faa_lookup_by_hex's LOWER(mode_s_hex)=? per hex made the
    28-day demo backfill take ~8 h). Same tables and key expansion as
    faa_lookup_by_hex + faa_is_ladd. Returns lower-case input hexes. Raises
    on any database error (the scrub fails closed on it)."""
    wanted = sorted({(h or "").strip().lower() for h in hexes if (h or "").strip()})
    if not wanted:
        return set()
    n_by_hex: dict[str, str] = {}
    with conn() as c:
        for i in range(0, len(wanted), _LADD_BATCH_CHUNK):
            chunk = wanted[i:i + _LADD_BATCH_CHUNK]
            for r in c.execute(
                "SELECT LOWER(mode_s_hex) AS h, n_number FROM faa_aircraft_registry WHERE LOWER(mode_s_hex) IN ("
                + ",".join("?" * len(chunk)) + ")",
                tuple(chunk),
            ).fetchall():
                if r["n_number"]:
                    n_by_hex[r["h"]] = r["n_number"]
    if not n_by_hex:
        return set()
    listed = faa_ladd_listed_batch(n_by_hex.values())
    return {h for h, n in n_by_hex.items() if (n or "").strip().upper() in listed}


def faa_is_ladd(n_number: str) -> bool:
    """Return True if the identifier (registration in either form, or a
    flight-ID string) is on the LADD privacy list.
    SUPERSEDED 2026-10-08: key = n_number.upper().lstrip("N") ... WHERE n_number=key
    (stripped the N from every input, so US registrations never matched).
    2026-10-16: the single-identifier case of faa_ladd_listed_batch(), so
    the live lookup and the demo scrub's batch gate are literally one path."""
    if not ladd_lookup_keys(n_number):
        return False
    return bool(faa_ladd_listed_batch([n_number]))


def faa_registry_meta_set(key: str, value: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO faa_registry_meta (key, value) VALUES (?, ?)",
            (key, value),
        )


def faa_registry_meta_get(key: str) -> str | None:
    # 2026-09-20: `row[0]` positional access -- same dict_row-has-no-
    # positional-index bug as audit_count_24h() above. The queried column
    # is already named `value`, so name-keyed access needs no `AS` alias.
    with conn() as c:
        row = c.execute(
            "SELECT value FROM faa_registry_meta WHERE key=?", (key,)
        ).fetchone()
    return row["value"] if row else None


def faa_registry_count() -> dict:
    # 2026-09-20: same fix as faa_registry_meta_get() above -- `AS n` +
    # name-keyed access instead of positional `[0]`.
    with conn() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM faa_aircraft_registry").fetchone()["n"]
        valid = c.execute(
            "SELECT COUNT(*) AS n FROM faa_aircraft_registry WHERE status_code='V'"
        ).fetchone()["n"]
        ladd  = c.execute("SELECT COUNT(*) AS n FROM faa_ladd_aircraft").fetchone()["n"]
        last_updated = faa_registry_meta_get("last_full_import")
    return {"total": total, "valid": valid, "ladd": ladd, "last_updated": last_updated}


# -- Schema V12 -- WPC national forecast discussions --------------------------

SCHEMA_V12 = """
CREATE TABLE IF NOT EXISTS wpc_discussions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    awips_id        TEXT NOT NULL,
    product_label   TEXT NOT NULL,
    issued_at       REAL NOT NULL,
    fetched_at      REAL DEFAULT (unixepoch()),
    body            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wpc_discussions_awips
    ON wpc_discussions(awips_id, issued_at DESC);
"""


def init_db_v12() -> None:
    """Apply v12 schema -- WPC national forecast discussions."""
    with conn() as c:
        c.executescript(SCHEMA_V12)
        c.executescript(SCHEMA_USAGE)


SCHEMA_V13 = """
ALTER TABLE notams ADD COLUMN last_seen_at REAL DEFAULT NULL;
"""


def init_db_v13() -> None:
    """Apply v13 schema -- notams.last_seen_at, refreshed on every upsert so
    NULL-effective_end staleness can be judged by 'last seen on the wire'
    rather than 'first ever inserted'."""
    with conn() as c:
        for stmt in SCHEMA_V13.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    c.execute(stmt)
                except Exception:
                    pass  # column already exists on subsequent startups


def upsert_wpc_discussion(awips_id: str, product_label: str,
                           issued_at: float, body: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO wpc_discussions (awips_id, product_label, issued_at, body)
            VALUES (?, ?, ?, ?)
        """, (awips_id, product_label, issued_at, body))


def get_latest_wpc_discussion(awips_id: str = "FXUS02") -> dict | None:
    with conn() as c:
        row = c.execute("""
            SELECT * FROM wpc_discussions
            WHERE awips_id = ?
            ORDER BY issued_at DESC LIMIT 1
        """, (awips_id,)).fetchone()
        return dict(row) if row else None


def get_latest_wpc_discussions() -> list[dict]:
    with conn() as c:
        rows = c.execute("""
            SELECT w.*
            FROM wpc_discussions w
            INNER JOIN (
                SELECT awips_id, MAX(issued_at) AS max_issued
                FROM wpc_discussions
                GROUP BY awips_id
            ) latest ON w.awips_id = latest.awips_id
                     AND w.issued_at = latest.max_issued
            ORDER BY w.awips_id
        """).fetchall()
        return [dict(r) for r in rows]


def prune_wpc_discussions(keep_per_product: int = 10) -> int:
    with conn() as c:
        rows = c.execute(
            "SELECT DISTINCT awips_id FROM wpc_discussions"
        ).fetchall()
        deleted = 0
        for row in rows:
            awips = row["awips_id"]
            cur = c.execute("""
                DELETE FROM wpc_discussions
                WHERE awips_id = ?
                  AND id NOT IN (
                      SELECT id FROM wpc_discussions
                      WHERE awips_id = ?
                      ORDER BY issued_at DESC
                      LIMIT ?
                  )
            """, (awips, awips, keep_per_product))
            deleted += cur.rowcount
        return deleted


SCHEMA_V14 = """
CREATE TABLE IF NOT EXISTS webhook_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT    NOT NULL,   -- 'limoanywhere' | 'ringcentral' | '3cx'
    event_type      TEXT    NOT NULL,
    external_ref    TEXT,               -- source's own event/reservation/call id
    payload         TEXT    NOT NULL,   -- raw JSON as received
    received_at     REAL    NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_webhook_events_source
    ON webhook_events(source, received_at);
CREATE INDEX IF NOT EXISTS idx_webhook_events_ref
    ON webhook_events(external_ref);
"""


def init_db_v14() -> None:
    """Apply v14 schema — inbound external webhook events (LimoAnywhere/RingCentral/3CX)."""
    with conn() as c:
        c.executescript(SCHEMA_V14)


def insert_webhook_event(source: str, event_type: str, external_ref: str, payload: str) -> int:
    """Store a raw inbound webhook delivery. Returns the new row id."""
    with conn() as c:
        cur = c.execute(
            """INSERT INTO webhook_events (source, event_type, external_ref, payload)
                   VALUES (?, ?, ?, ?)
               RETURNING id""",
            (source, event_type, external_ref, payload),
        )
        # .lastrowid is SQLite-only -- see board_insert()'s comment above.
        return cur.fetchone()["id"]


def get_webhook_events(source: str | None = None, limit: int = 50) -> list[dict]:
    """Return recent webhook events, optionally filtered by source."""
    with conn() as c:
        if source:
            rows = c.execute(
                """SELECT * FROM webhook_events WHERE source = ?
                       ORDER BY received_at DESC LIMIT ?""",
                (source, limit),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM webhook_events ORDER BY received_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]


SCHEMA_V15 = """
CREATE TABLE IF NOT EXISTS international_aviation_feed (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source          TEXT    NOT NULL,   -- 'eurocontrol' | 'jasdat'
    record_type     TEXT    NOT NULL,   -- 'notam' | 'sigmet' | 'flow_measure' | etc.
    external_ref    TEXT,
    raw_json        TEXT    NOT NULL,
    fetched_at      REAL    NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_intl_aviation_source
    ON international_aviation_feed(source, fetched_at);
"""


def init_db_v15() -> None:
    """Apply v15 schema -- international aviation feeds (EUROCONTROL/JASDAT)."""
    with conn() as c:
        c.executescript(SCHEMA_V15)


# ── Schema V16 — dedicated OOOI phase field on watchlist_entries ──────────────

SCHEMA_V16 = """
ALTER TABLE watchlist_entries ADD COLUMN oooi_phase TEXT;
ALTER TABLE watchlist_entries ADD COLUMN oooi_phase_updated_at TEXT;
"""


def init_db_v16() -> None:
    """Apply v16 schema — adds a dedicated oooi_phase field to watchlist_entries.

    Fixes a live bug (found 2026-07-21): OOOI phase was previously re-derived
    by parsing the free-text last_event_summary field, which every other
    alert type for the same entry (TMI assignment, flight-plan amendment,
    approach-proximity ping, FDPS filed/cancelled) also overwrites. Any of
    those unrelated alerts firing in between OOOI checks clobbered the
    parser's input, causing it to fall back to "pre_departure" and re-fire
    the same OOOI transition repeatedly (confirmed live: one takeoff fired
    "OFF — airborne" 14 times over 90 minutes). This field is written only
    by the OOOI phase-detection code paths in poller/main.py.
    """
    with conn() as c:
        for stmt in SCHEMA_V16.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    c.execute(stmt)
                except Exception:
                    pass  # column already exists on subsequent startups


# ── OpenSky Aircraft Metadata Registry (V17) ────────────────────────────────
# International supplementary registry -- see poller/fetchers/opensky_registry.py.
# OpenSky's bulk aircraftDatabase.csv is a frozen snapshot (confirmed
# 2026-07-21: Last-Modified Nov 2024, site itself says updates are "on hold"),
# so this is a one-time/occasional import, not a recurring full pull like FAA's
# daily one -- see fetcher module docstring for the freshness-check approach.

SCHEMA_V17 = """
CREATE TABLE IF NOT EXISTS opensky_aircraft_registry (
    icao24          TEXT    PRIMARY KEY,
    registration    TEXT,
    manufacturer_icao TEXT,
    manufacturer_name TEXT,
    model           TEXT,
    typecode        TEXT,
    serial_number   TEXT,
    icao_aircraft_type TEXT,
    operator        TEXT,
    operator_icao   TEXT,
    operator_iata   TEXT,
    owner           TEXT,
    registered      TEXT,
    reg_until       TEXT,
    status          TEXT,
    built           TEXT,
    updated_at      REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_opensky_reg_registration
    ON opensky_aircraft_registry(registration);

CREATE TABLE IF NOT EXISTS opensky_registry_meta (
    key             TEXT    PRIMARY KEY,
    value           TEXT    NOT NULL
);
"""


def init_db_v17() -> None:
    """Apply v17 schema — OpenSky aircraft metadata registry (supplementary,
    international coverage the FAA registry doesn't have)."""
    with conn() as c:
        c.executescript(SCHEMA_V17)


# ── Schema V18 — hex/registration identity fields on watchlist_entries ───────
# 2026-07-21. Closes a real gap: check_fdps_watchlist() and the TFMS matcher
# both match a live event to a watchlist entry on callsign string alone.
# entry.get("hex_id") was already being read in fdps_parser.py's
# _fire_fdps_nas_alert() call site -- it just always returned None, because
# no such column existed. The only place a hex ever lived was hand-typed
# into the free-text notes field ("Hex: af83e8"), regex-scraped at poll time
# by poller/main.py's _check_flight_airplanes_live(). Real structured
# columns let that same function do an actual identity cross-check instead
# of just resolving a lookup key: compare the ADS-B-reported hex/registration
# against the entry's *expected* hex/registration and flag a mismatch --
# the literal "follows the metal, not the schedule" claim, now enforced
# rather than just descriptive of the underlying registry data existing.

SCHEMA_V18 = """
ALTER TABLE watchlist_entries ADD COLUMN hex_id TEXT;
ALTER TABLE watchlist_entries ADD COLUMN registration TEXT;
"""


def init_db_v18() -> None:
    """Apply v18 schema — adds hex_id/registration identity columns to
    watchlist_entries. See SCHEMA_V18 comment above for why."""
    with conn() as c:
        for stmt in SCHEMA_V18.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    c.execute(stmt)
                except Exception:
                    pass  # column already exists on subsequent startups
        c.execute("""
            CREATE INDEX IF NOT EXISTS idx_watchlist_entries_hex
                ON watchlist_entries(hex_id)
        """)


# ── Schema V19 — train subsection/day-pattern + flight sister-flight fields ──
# 2026-07-21. Closes a real gap found while rebuilding the train page: the
# permanent_trains.json/permanent_flights.json files already carry
# subsection ("amtrak"/"vre"/"marc"), show_national, show_regional,
# days_active, and (for flights) sister_flight -- added earlier in this same
# session's train-roster rebuild -- but shared.watchlist.WatchlistFileWatcher
# never read them into the DB, and no columns existed to hold them anyway.
# Every permanent train entry has silently had subsection=NULL since that
# rebuild, which is why the VRE/MARC panel filters (subsection='vre'/'marc')
# always matched zero rows despite the roster file itself being correct.
# days_active is stored as a JSON-encoded array (SQLite has no native array
# type) and decoded back to a list in get_watchlist_entries() below.

SCHEMA_V19 = """
ALTER TABLE watchlist_entries ADD COLUMN subsection TEXT;
ALTER TABLE watchlist_entries ADD COLUMN show_national INTEGER;
ALTER TABLE watchlist_entries ADD COLUMN show_regional INTEGER;
ALTER TABLE watchlist_entries ADD COLUMN days_active TEXT;
ALTER TABLE watchlist_entries ADD COLUMN sister_flight TEXT;
"""


def init_db_v19() -> None:
    """Apply v19 schema — adds subsection/show_national/show_regional/
    days_active/sister_flight columns to watchlist_entries. See SCHEMA_V19
    comment above for why."""
    with conn() as c:
        for stmt in SCHEMA_V19.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                try:
                    c.execute(stmt)
                except Exception:
                    pass  # column already exists on subsequent startups


# ── Schema V20 — bandwidth priority override (SWIM vs NEXRAD) ───────────────
# 2026-07-21. the operator asked for a bidirectional operator toggle: when bandwidth
# is tight, let a human (or, later, an automated contention detector) declare
# which side matters more right now -- 'swim' (SWIM/NMS ingest stays at full
# rate, anything else should back off) or 'nexrad' (a NEXRAD Level II puller
# gets priority, SWIM's heaviest feed -- fdps, the unscoped nationwide flight
# feed, see ingest_swim_firehose_bandwidth memory -- pauses until this flips
# back). 'auto' is the default/no-override state.
#
# IMPORTANT — half of this is currently a no-op: there is no NEXRAD Level II
# puller built yet (only an ingest.swim_client fallback exists so far). The
# 'nexrad' priority direction is real today (ingest/swim_client.py checks it
# and pauses fdps). The 'swim' priority direction has nothing on the other
# side to defer YET -- it's a documented contract for whenever a Level II
# puller is built, not functional today. Don't represent it as already doing
# something on the NEXRAD side until that puller exists and checks this flag.
#
# Singleton row (id=1, enforced via CHECK) rather than a new one per change --
# callers only ever care about "what's the current state", not history.
# expires_at is optional; NULL means "stays until explicitly changed back."

SCHEMA_V20 = """
CREATE TABLE IF NOT EXISTS bandwidth_priority_state (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    priority    TEXT NOT NULL DEFAULT 'auto',
    reason      TEXT,
    set_by      TEXT,
    set_at      REAL,
    expires_at  REAL
);
"""


def init_db_v20() -> None:
    """Apply v20 schema — creates bandwidth_priority_state (singleton row).
    See SCHEMA_V20 comment above for why."""
    with conn() as c:
        for stmt in SCHEMA_V20.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                c.execute(stmt)
        c.execute("""
            INSERT OR IGNORE INTO bandwidth_priority_state (id, priority, set_at)
            VALUES (1, 'auto', :now)
        """, {"now": time.time()})


def get_bandwidth_priority() -> dict:
    """Current bandwidth-priority override state.

    Returns dict: priority ('auto'|'swim'|'nexrad'|'weather'), reason, set_by,
    set_at, expires_at, and active (bool -- True only when priority != 'auto'
    AND not expired). Expiry is computed on read, not written back -- a stale
    row just reports active=False and priority normalized to 'auto' until
    someone explicitly calls set_bandwidth_priority() again.

    'weather' added 2026-07-26: an ingest-side backpressure valve, distinct
    from 'nexrad' (which only pauses fdps for an unrelated future NEXRAD
    puller). 'weather' pauses the SWIM feeds that are lowest-value during an
    active severe/extreme weather event (STDDS surface tracks, TBFM arrival
    sequencing, ITWS raw terminal weather codes, AIM/NOTAM) so FDPS (flight
    events) and TFMS (NAS ground programs -- GDP/GS, exactly what matters
    during weather-driven ground stops) keep their full share of this Pi's
    CPU/bandwidth instead of competing with six equally-weighted sessions.
    See ingest/swim_client.py's _bandwidth_priority_says_pause().

    'ollama' priority REMOVED 2026-08-28: existed 2026-08-11 through the
    llama.cpp cutover as the active complement to common/llm.py's passive
    load-gate wait, built after confirming a cold Ollama model load could
    lose the CPU race on this 4-core Pi when ingest ran unshed. That
    problem no longer exists -- llama.cpp's hot/chat tiers are permanent,
    always-resident processes with their own cgroup CPUWeight=9000 already
    giving them continuous OS-level priority over ingest, a strictly
    better mitigation than a manually-toggled DB flag. Confirmed live
    2026-08-27/28 that leaving the flag wired up post-migration made it
    fire on nearly every non-hot generate() call for no benefit, needlessly
    pausing stdds/tbfm/itws/fns twice in one night. 'ollama' is no longer a
    valid value for set_bandwidth_priority() below.
    """
    with conn() as c:
        row = c.execute("SELECT * FROM bandwidth_priority_state WHERE id = 1").fetchone()
    if row is None:
        return {"priority": "auto", "reason": None, "set_by": None,
                 "set_at": None, "expires_at": None, "active": False}
    d = dict(row)
    now = time.time()
    expired = d["expires_at"] is not None and now >= d["expires_at"]
    d["active"] = d["priority"] != "auto" and not expired
    if expired:
        d["priority"] = "auto"
    return d


def set_bandwidth_priority(priority: str, set_by: str = "", reason: str = "",
                           ttl_seconds: float | None = None) -> dict:
    """Set the bandwidth-priority override. priority must be 'auto', 'swim',
    'nexrad', or 'weather'. ttl_seconds is optional -- omit for
    "stays until explicitly changed back."."""
    if priority not in ("auto", "swim", "nexrad", "weather"):
        raise ValueError(f"invalid priority: {priority!r} (must be auto/swim/nexrad/weather)")
    now = time.time()
    expires_at = (now + ttl_seconds) if ttl_seconds else None
    with conn() as c:
        c.execute("""
            INSERT INTO bandwidth_priority_state (id, priority, reason, set_by, set_at, expires_at)
            VALUES (1, :priority, :reason, :set_by, :set_at, :expires_at)
            ON CONFLICT(id) DO UPDATE SET
                priority=excluded.priority, reason=excluded.reason,
                set_by=excluded.set_by, set_at=excluded.set_at, expires_at=excluded.expires_at
        """, {"priority": priority, "reason": reason or None, "set_by": set_by or None,
              "set_at": now, "expires_at": expires_at})
    return get_bandwidth_priority()


def opensky_upsert_aircraft(records: list[dict]) -> int:
    """Bulk upsert OpenSky registry records. Returns count upserted."""
    import time as _time
    now = _time.time()
    sql = """
        INSERT INTO opensky_aircraft_registry
            (icao24, registration, manufacturer_icao, manufacturer_name, model,
             typecode, serial_number, icao_aircraft_type, operator, operator_icao,
             operator_iata, owner, registered, reg_until, status, built, updated_at)
        VALUES
            (:icao24, :registration, :manufacturer_icao, :manufacturer_name, :model,
             :typecode, :serial_number, :icao_aircraft_type, :operator, :operator_icao,
             :operator_iata, :owner, :registered, :reg_until, :status, :built, :updated_at)
        ON CONFLICT(icao24) DO UPDATE SET
            registration       = excluded.registration,
            manufacturer_icao  = excluded.manufacturer_icao,
            manufacturer_name  = excluded.manufacturer_name,
            model              = excluded.model,
            typecode           = excluded.typecode,
            serial_number      = excluded.serial_number,
            icao_aircraft_type = excluded.icao_aircraft_type,
            operator           = excluded.operator,
            operator_icao      = excluded.operator_icao,
            operator_iata      = excluded.operator_iata,
            owner              = excluded.owner,
            registered         = excluded.registered,
            reg_until          = excluded.reg_until,
            status             = excluded.status,
            built              = excluded.built,
            updated_at         = excluded.updated_at
    """
    for r in records:
        r["updated_at"] = now
    with conn() as c:
        c.executemany(sql, records)
    return len(records)


def opensky_lookup_by_hex(icao24: str) -> dict | None:
    """Look up a single aircraft by ICAO24 hex (supplementary to FAA lookup)."""
    key = icao24.lower()
    with conn() as c:
        row = c.execute(
            "SELECT * FROM opensky_aircraft_registry WHERE LOWER(icao24)=?", (key,)
        ).fetchone()
    return dict(row) if row else None


def opensky_lookup_by_registration(registration: str) -> dict | None:
    """
    Look up a single aircraft by registration/tail number. Added 2026-07-23
    to support the tail-number -> hex resolution directive: FAA covers US
    N-numbers only, OpenSky's registry (idx_opensky_reg_registration) covers
    foreign registrations too -- this is the fallback/cross-check for
    non-US tails FAA will never have, and a second independent source for
    US tails FAA does have.

    2026-09-01: found live while cross-counting unique tails between the
    two registries -- faa_aircraft_registry stores N-numbers bare (no
    leading N: "01AB", not "N01AB" -- illustrative, no US registration begins N0), and faa_lookup_by_n_number() already
    tolerates either form on input. This function never had the mirror
    fix: OpenSky's own registration column IS N-prefixed for US tails
    ("N01AB"), but this only ever tried the value as literally given.
    Every one of this function's three callers (shared/watchlist.py,
    web/routes/watchlist.py, web/main.py) passes the SAME raw identifier
    to both faa_lookup_by_n_number() and this function -- so any caller
    supplying a bare US tail (a routine way to type one, and exactly what
    the FAA side already handles) got a real FAA hit but a silent,
    incorrect empty result from OpenSky, even when the aircraft was right
    there in the table. Now retries with an "N" prefix if the bare form
    doesn't match and the input looks like an FAA-style N-number (starts
    with a digit -- true of every real N-number, never true of the
    letter-led formats other countries use, so this can't misfire into a
    foreign registration's own namespace).
    """
    key = registration.upper().strip().replace("-", "")
    with conn() as c:
        row = c.execute(
            "SELECT * FROM opensky_aircraft_registry "
            "WHERE UPPER(REPLACE(registration, '-', ''))=?", (key,)
        ).fetchone()
        if not row and key and key[0].isdigit():
            row = c.execute(
                "SELECT * FROM opensky_aircraft_registry "
                "WHERE UPPER(REPLACE(registration, '-', ''))=?", ("N" + key,)
            ).fetchone()
    return dict(row) if row else None


def opensky_registry_meta_set(key: str, value: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO opensky_registry_meta (key, value) VALUES (?, ?)",
            (key, value),
        )


def opensky_registry_meta_get(key: str) -> str | None:
    # 2026-09-20: same row_factory positional-index fix as
    # faa_registry_meta_get() above.
    with conn() as c:
        row = c.execute(
            "SELECT value FROM opensky_registry_meta WHERE key=?", (key,)
        ).fetchone()
    return row["value"] if row else None


def opensky_registry_count() -> int:
    # 2026-09-20: same fix as faa_registry_count() above.
    with conn() as c:
        return c.execute("SELECT COUNT(*) AS n FROM opensky_aircraft_registry").fetchone()["n"]


def opensky_registry_sweep_removed(cutoff_epoch: float) -> int:
    """Delete OpenSky rows not touched since cutoff_epoch -- same mark-and-sweep
    pattern as faa_registry_sweep_removed(), same reasoning, same shared
    empty-run guard (_safe_mark_and_sweep())."""
    return _safe_mark_and_sweep("opensky_aircraft_registry", cutoff_epoch)


def update_watchlist_oooi_phase(entry_id: str, phase: str, updated_at: str, *, source: str) -> bool:
    """Persist the OOOI phase tracker's own state for entry_id.

    Deliberately separate from update_watchlist_last_event()'s
    last_event_summary column — see init_db_v16() docstring for why sharing
    that field with every other alert type caused repeated re-firing.

    (operator 2026-10-16): no longer a lock-less UPDATE. Every phase write
    names its source and goes through update_watchlist_oooi_phase_authoritative()
    (forward-only; FIDS and inference never assert; ADS-B never asserts ON/IN;
    a source below the lock holder's tier cannot overwrite a SWIM-asserted
    phase while SWIM is live). The three callers that used this writer to
    bypass the gate (poller OOOI block, schedule inference, sweep-time ACARS)
    now call the gated writer directly; this wrapper stays so no caller can
    write a phase without a source. Returns True if applied.
    """
    return update_watchlist_oooi_phase_authoritative(entry_id, phase, source=source,
                                                     updated_at=updated_at)


def upsert_international_aviation_records(source: str, records: list[dict]) -> int:
    """Bulk-insert normalized international aviation records. Returns count inserted."""
    with conn() as c:
        n = 0
        for r in records:
            c.execute(
                """INSERT INTO international_aviation_feed
                       (source, record_type, external_ref, raw_json)
                       VALUES (?, ?, ?, ?)""",
                (source, r.get("record_type", "unknown"),
                 str(r.get("external_ref", "")), json.dumps(r)),
            )
            n += 1
        return n


# ── v21: sudo approval-gate ─────────────────────────────────────────────────
#
# Backing store for the human-in-the-loop approval gate on passwordless sudo
# grants (ollama.service start/stop/restart, dnf remove/autoremove -- see
# SUDO_JUSTIFICATION_PROPOSAL.md, decided 2026-07-27). Claude creates a
# pending row + fires an ntfy push with Allow/Deny action buttons; the phone
# tap hits POST /admin/approval-requests/{id}/resolve (Tier 0, no bearer auth
# -- secured purely by the unguessable id, same trust model as a magic link)
# which flips status. expires_at is enforced on READ (get_approval_request),
# not via a background sweep -- a request nobody ever taps just reads back as
# "expired" the next time anything checks it, which is exactly the fail-
# closed behavior wanted: silence is never consent.
#
# command_pattern is separate from command: pattern is the normalized/generic
# form used to count repeat approvals for the frequency-promotion proposal
# (e.g. "dnf remove <docs-cleanup-set>" -> pattern "dnf-remove", but the full
# command with the real package list is still stored and shown in the push).

SCHEMA_V21 = """
CREATE TABLE IF NOT EXISTS approval_requests (
    id               TEXT PRIMARY KEY,
    command_pattern  TEXT NOT NULL,
    command          TEXT NOT NULL,
    reasoning        TEXT,
    status           TEXT NOT NULL DEFAULT 'pending',
    created_at       REAL NOT NULL,
    resolved_at      REAL,
    expires_at       REAL NOT NULL,
    allow_key_hash   TEXT,
    deny_key_hash    TEXT
);
CREATE INDEX IF NOT EXISTS idx_approval_requests_pattern
    ON approval_requests(command_pattern, status, created_at);
"""


def init_db_v21() -> None:
    """Apply v21 schema -- creates approval_requests. See SCHEMA_V21 comment
    above for the fail-closed-on-expiry design."""
    with conn() as c:
        for stmt in SCHEMA_V21.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                c.execute(stmt)
        # sqlite catch-up for DBs created before the resolve keys (Postgres
        # gets them from pg_schema/0068_approval_resolve_keys.sql).
        from common import db_backend
        if db_backend.backend() != "postgres":
            have = {r[1] for r in c.execute("PRAGMA table_info(approval_requests)").fetchall()}
            for col in ("allow_key_hash", "deny_key_hash"):
                if col not in have:
                    c.execute(f"ALTER TABLE approval_requests ADD COLUMN {col} TEXT")
            # 2026-10-04 Wave 2 (pg_schema/0069): signed approvals
            for col, ddl in (("kind", "TEXT NOT NULL DEFAULT 'sudo'"), ("requester", "TEXT"),
                             ("resolved_by", "TEXT"), ("resolution_sig", "TEXT")):
                if col not in have:
                    c.execute(f"ALTER TABLE approval_requests ADD COLUMN {col} {ddl}")


# 2026-10-04 (adversarial duel, X1): resolution needs a per-action key that
# only the creator ever sees (it goes into the operator's ntfy push and
# nowhere else). Only SHA-256 hashes are stored; no read path returns them.
_APPROVAL_PRIVATE_COLS = ("allow_key_hash", "deny_key_hash")


def _approval_public(d: dict) -> dict:
    return {k: v for k, v in d.items() if k not in _APPROVAL_PRIVATE_COLS}


def _approval_key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def create_approval_request(request_id: str, command_pattern: str, command: str,
                             reasoning: str = "", ttl_seconds: float = 600.0) -> dict:
    """Create a pending request. Returns allow_key / deny_key exactly once --
    the caller must put them only into the operator's push and never log
    them. Only their hashes are stored."""
    now = time.time()
    expires_at = now + ttl_seconds
    allow_key = secrets.token_urlsafe(32)
    deny_key = secrets.token_urlsafe(32)
    with conn() as c:
        c.execute(
            """INSERT INTO approval_requests
                   (id, command_pattern, command, reasoning, status, created_at, expires_at,
                    allow_key_hash, deny_key_hash)
               VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
            (request_id, command_pattern, command, reasoning, now, expires_at,
             _approval_key_hash(allow_key), _approval_key_hash(deny_key)),
        )
    return {"id": request_id, "status": "pending", "expires_at": expires_at,
            "allow_key": allow_key, "deny_key": deny_key}


def get_approval_request(request_id: str) -> dict | None:
    """Read a request, applying expiry-on-read: a still-pending row past its
    expires_at reads back (and is persisted) as 'expired', never as 'pending'
    or implicitly allowed. Silence is never consent."""
    with conn() as c:
        row = c.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        d = dict(row)
        if d["status"] == "pending" and time.time() >= d["expires_at"]:
            cur = c.execute(
                "UPDATE approval_requests SET status='expired', resolved_at=? WHERE id=? AND status='pending'",
                (time.time(), request_id),
            )
            expired_now = (cur.rowcount or 0) == 1
            d["status"] = "expired"
            d["resolved_at"] = time.time()
        else:
            expired_now = False
    if expired_now:
        _audit_quiet("approval.expired", {"id": request_id, "kind": d.get("kind") or "sudo"})
    return _approval_public(d)


def _audit_quiet(action: str, detail: dict) -> None:
    """2026-10-07: governance audit write AFTER the state change has committed,
    in its own connection, never raising -- an audit failure must not change an
    authorization result (and on Postgres a failed statement would abort the
    caller's transaction)."""
    try:
        audit(action, "governance", None, None, detail)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("audit write failed for %s", action)


class ApprovalKeyError(Exception):
    """The resolve key is missing, wrong, or for the other action."""


class ApprovalNeedsSignature(Exception):
    """2026-10-04 (Wave 2): a tap/link can only DENY. Allow needs a human's
    SSH signature over the exact request -- common.governance.resolve_signed,
    client scripts/approve.sh."""


def resolve_approval_request(request_id: str, action: str, key: str = "") -> dict | None:
    """action must be 'allow' or 'deny' and key must be the matching per-action
    key minted at creation (constant-time compare against its stored hash).
    Raises ApprovalKeyError on a missing/wrong key -- including every request
    created before the keys existed -- WITHOUT changing state. Only resolves a
    request still 'pending' and unexpired; already-resolved/expired rows are
    returned unchanged (no double-tap races, no stale links)."""
    if action not in ("allow", "deny"):
        raise ValueError(f"invalid action: {action!r} (must be allow/deny)")
    new_status = "allowed" if action == "allow" else "denied"
    col = "allow_key_hash" if action == "allow" else "deny_key_hash"
    now = time.time()
    with conn() as c:
        row = c.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        if action == "allow":
            # 2026-10-04 (Wave 2): no key, link or tap ever allows -- only a
            # human signature (governance.resolve_signed). A deny link stays.
            raise ApprovalNeedsSignature("allow requires a human-signed approval (scripts/approve.sh allow <id>)")
        stored = dict(row).get(col)
        if not stored or not key or not hmac.compare_digest(stored, _approval_key_hash(key)):
            raise ApprovalKeyError("invalid approval link")
        cur = c.execute(
            """UPDATE approval_requests
               SET status=?, resolved_at=?
               WHERE id=? AND status='pending' AND expires_at > ?""",
            (new_status, now, request_id, now),
        )
        resolved_now = (cur.rowcount or 0) == 1
        row = c.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (request_id,)
        ).fetchone()
    if resolved_now:
        _audit_quiet("approval.resolved", {"id": request_id, "status": new_status, "via": "deny-link"})
    return _approval_public(dict(row)) if row else None


def count_recent_approvals(command_pattern: str, since_epoch: float) -> int:
    """Count of 'allowed' requests for this pattern since since_epoch --
    backs the frequency-promotion proposal (>2 in a rolling 7 days -> Claude
    proposes folding the pattern into a standing NOPASSWD grant with no gate)."""
    with conn() as c:
        row = c.execute(
            """SELECT COUNT(*) AS n FROM approval_requests
               WHERE command_pattern = ? AND status = 'allowed' AND created_at >= ?""",
            (command_pattern, since_epoch),
        ).fetchone()
        return row["n"] if row else 0


# ── FDPS confirmed flight-plan lookup ─────────────────────────────────────────
# 2026-07-27: flight_events (populated by ingest/parsers/fdps_parser.py, see
# its module docstring for the FIXM 3.0/4.2 parser history) had no index on
# (airline, flight_num) -- a callsign-based lookup against 219k+ rows under
# concurrent ingest write load took >30s and timed out. This index makes the
# equality lookup instant; the ORDER BY updated_at DESC only has to sort the
# small per-callsign result set (a callsign is reused across different real
# flights over time, so more than one flight_id/GUFI can match -- most recent
# wins).

SCHEMA_V22 = """
CREATE INDEX IF NOT EXISTS idx_flight_events_callsign
    ON flight_events(airline, flight_num);
"""


def init_db_v22() -> None:
    """Apply v22 schema -- index for FDPS callsign lookups. See SCHEMA_V22
    comment above."""
    with conn() as c:
        for stmt in SCHEMA_V22.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                c.execute(stmt)


def _strip_xml_namespaces(raw_xml: str) -> str:
    """Drop namespace prefixes (ns2:, ns3:, xsi:, etc.) and xmlns declarations
    so ElementTree can be walked with plain local tag/attribute names.
    FDPS FIXM documents declare 4+ namespaces (see fdps_parser.py) purely as
    prefixes on otherwise-flat element/attribute names -- this codebase has
    no need to distinguish them, only to read the data."""
    import re
    raw_xml = re.sub(r'\sxmlns(:\w+)?="[^"]*"', '', raw_xml)
    raw_xml = re.sub(r'(</?)\w+:', r'\1', raw_xml)
    raw_xml = re.sub(r'(<\w+[^>]*?)\s\w+:(\w+=)', r'\1 \2', raw_xml)
    return raw_xml


def _find_flight_element(raw_xml: str | None, callsign: str):
    """flight_events.raw_json actually holds the raw FDPS FIXM XML text
    (not JSON, despite the column name) -- see ingest/parsers/fdps_parser.py
    for the full namespace-aware parse this mirrors a narrow slice of.

    CRITICAL: one stored raw_json document is a FDPS MessageCollection
    batch that can bundle 20+ UNRELATED flights' <message> blocks together
    (confirmed live 2026-08-27: a single stored row for UAL1240 also
    contained MXY1019, Q7MVK, UAL2787, AAL1881, and 16 others). Any
    extraction that regex-searches the WHOLE raw_xml blindly returns the
    FIRST match in the document, which is only correct for the flight that
    happens to be listed first -- a real, previously-undiscovered
    cross-contamination risk for every other flight in the batch. This
    parses properly and returns ONLY the <flight> element whose
    flightIdentification aircraftIdentification matches `callsign`, or
    None if not found in this document. Every extractor below must be
    scoped to this element, never to the raw string as a whole."""
    if not raw_xml:
        return None
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(_strip_xml_namespaces(raw_xml))
    except ET.ParseError:
        return None
    for flight in root.iter("flight"):
        ident = flight.find(".//flightIdentification")
        if ident is not None and ident.get("aircraftIdentification") == callsign:
            return flight
    return None


def _extract_aircraft_hex_registration(flight) -> tuple[str | None, str | None]:
    """Extract Mode-S hex + registration from ONE already-scoped <flight>
    element (see _find_flight_element -- never pass it a whole raw_xml
    document). Two known shapes carry the hex, checked in order:
      1. <aircraftDescription aircraftAddress="404D2C" registration="Q3IT1" .../>
         -- carries both hex AND registration together.
      2. <supplementalData><additionalFlightInformation>
           <nameValue name="ADSB_02M_52B" value="-404D2C"/>
         -- hex only (leading "-" prefix, stripped here), no registration in
         this shape. Confirmed live 2026-08-27: en-route/surveillance-type
         messages (source="TH") carry ONLY this shape, not
         <aircraftDescription> at all -- shape 1 alone silently returned
         (None, None) for every such message with zero error surfaced,
         which looked like "FDPS never has the hex" for any flight whose
         stored messages happen to all be this shape (confirmed on a real
         UA1453 sweep, see CLAUDE.md's Known bad section).

    Returns (None, None) if neither shape is present on this flight --
    normal for a flight plan that hasn't had an aircraft assigned yet
    (shape 1) or carries no en-route surveillance ping yet (shape 2), not
    an error."""
    if flight is None:
        return None, None
    hex_id = registration = None
    desc = flight.find(".//aircraftDescription")
    if desc is not None:
        addr = desc.get("aircraftAddress")
        if addr:
            hex_id = addr.upper()
        registration = desc.get("registration") or None
    if not hex_id:
        for nv in flight.iter("nameValue"):
            if nv.get("name") == "ADSB_02M_52B":
                val = (nv.get("value") or "").lstrip("-")
                if val:
                    hex_id = val.upper()
                break
    return hex_id, registration


def _extract_aircraft_position(flight) -> dict:
    """Extract live en-route surveillance position/altitude/speed from ONE
    already-scoped <flight> element (see _find_flight_element -- never pass
    it a whole raw_xml document). Shape (confirmed live 2026-08-27):
        <enRoute><position reportSource="SURVEILLANCE" positionTime="...">
          <actualSpeed><surveillance uom="KNOTS">518.0</surveillance></actualSpeed>
          <altitude uom="FEET">31000.0</altitude>
          <position><location><pos>36.83 -84.72</pos></location></position>
        </position></enRoute>

    Returns {} if not present (normal -- most stored FDPS messages are
    flight-plan/status updates with no surveillance ping attached, not an
    error). Never raises. Added alongside the ADSB_02M_52B hex fix above --
    get_flight_plan_by_callsign()'s position_lat/position_lon/altitude_ft/
    ground_speed_kt columns were unconditionally NULL because no extractor
    for this data existed at all, even though it's present in raw_json for
    plenty of stored messages."""
    if flight is None:
        return {}
    pos_elem = None
    for p in flight.iter("position"):
        if p.get("reportSource") == "SURVEILLANCE":
            pos_elem = p
            break
    if pos_elem is None:
        return {}
    speed = pos_elem.find(".//actualSpeed/surveillance")
    altitude = pos_elem.find("altitude")
    pos_text = pos_elem.find(".//location/pos")
    if speed is None or altitude is None or pos_text is None or not pos_text.text:
        return {}
    try:
        lat_str, lon_str = pos_text.text.split()
        return {
            "position_lat": float(lat_str),
            "position_lon": float(lon_str),
            "altitude_ft": float(altitude.text),
            "ground_speed_kt": float(speed.text),
            "position_time": pos_elem.get("positionTime"),
        }
    except (ValueError, AttributeError):
        return {}


_DC_AREA_AIRPORTS = ("KDCA", "DCA", "KIAD", "IAD", "KBWI", "BWI")


def _plan_lookup_airports() -> tuple:
    """2026-12-24 (operator: nationwide parsers): the destinations get_flight_plan_by_callsign prefers when it has
    no destination_hint: tier 1 (_DC_AREA_AIRPORTS) and tier 2 (common.airport_priority learned, plus the active
    watches' airports), both code forms. Tier 1 alone without the tier file. Never raises."""
    try:
        from common import airport_priority as ap
        lst = ap.lists()
        extra = ap.forms(lst["learned"] | ap.watched()[0])
        return tuple(_DC_AREA_AIRPORTS) + tuple(sorted(extra - set(_DC_AREA_AIRPORTS)))
    except Exception:   # noqa: BLE001
        return _DC_AREA_AIRPORTS


def get_flight_plan_by_callsign(callsign: str, destination_hint: str | None = None) -> dict | None:
    """Confirmed flight-plan details from FAA FDPS (SWIM/SFDPS FIXM feed),
    keyed by ICAO callsign (e.g. 'UAL2185' -> airline='UAL', flight_num='2185').

    Returns the most-recently-updated flight_events row matching that
    callsign split, or None if FDPS has never carried a flight plan for it
    (feed coverage gap, callsign not yet filed, or genuinely no match).
    Prefers a non-cancelled row when both a stale cancelled entry and a
    fresher active/proposed one exist for the same reused callsign.

    2026-08-27: a flight number can be legitimately reused for two
    DIFFERENT same-day legs (confirmed live: UA1453 flies an evening
    KBUR->KSFO hop, then a separate later KSFO->KIAD leg most days, same
    aircraft turning around) -- picking the single latest-updated row
    blind can silently resolve to the WRONG leg's identity/OOOI data. This
    disambiguates in two passes:
      1. If `destination_hint` is given (any ICAO/IATA airport), prefer
         rows matching that destination.
      2. Otherwise, prefer rows arriving at DCA/IAD/BWI -- operator
         directive: every flight this deployment watches arrives at one of
         those three, so among reused-number candidates, a DC-area
         destination is the correct disambiguator far more often than
         "whichever leg's FDPS message happened to update most recently."
    Falls back to the original latest-row behavior if neither pass finds a
    match (a genuinely non-DC-bound flight, or no destination recorded
    yet), so this is additive, not a behavior change for the common case
    of a flight number that is NOT reused.

    2026-08-10: the returned dict now also carries "hex" and
    "registration" keys, parsed from raw_json via
    _extract_aircraft_hex_registration() -- added so callers (see
    _check_flight_fdps_cache in poller/main.py) can detect a tail/airframe
    reassignment on an already-watchlisted flight, not just a destination
    or cancellation change. Both are None if the flight plan doesn't
    carry an aircraft assignment yet (e.g. still "proposed" upstream of
    equipment assignment) -- a normal state, not a parse failure."""
    import re
    cs = callsign.strip().upper()
    m = re.match(r"^([A-Z]{2,3})(\d+[A-Z]?)$", cs)
    if m:
        airline, flight_num = m.group(1), m.group(2)
    elif len(cs) > 3 and cs.isalnum():
        # 2026-10-08: a GA registration flying as its own callsign. The
        # FDPS parser stores EVERY callsign split by position -- airline =
        # cs[:3], flight_num = cs[3:] (ingest/parsers/fdps_parser.py) -- so
        # a registration callsign lives under its first three characters / the rest.
        # The airline-shaped regex above never
        # matched it, and watch adds reported FDPS:N for every GA tail.
        # SUPERSEDED 2026-10-08: `if not m: return None`
        airline, flight_num = cs[:3], cs[3:]
    else:
        return None

    with conn() as c:
        row = None
        if destination_hint:
            row = c.execute("""
                SELECT * FROM flight_events
                WHERE airline = ? AND flight_num = ? AND destination = ?
                  AND COALESCE(status, '') != 'expired'
                ORDER BY (status != 'cancelled') DESC, updated_at DESC
                LIMIT 1
            """, (airline, flight_num, destination_hint.upper())).fetchone()
        if not row and not destination_hint:
            # 2026-08-27: a DC-bound row from days ago (a stale "proposed"
            # filing that was never superseded, e.g. this exact scheduled
            # leg not yet re-filed for today) is worse than no match at
            # all -- confirmed live, UA1453's KSFO->KIAD leg had a
            # 2026-08-24 "proposed" row still sitting there with no
            # 2026-08-27 row yet, and blindly preferring "DC-bound" over
            # "recent" would have presented 3-day-old data as tonight's
            # flight. Require the match to be from within the last 20h
            # (covers this leg's own irregular filing-time pattern,
            # ~04:00-05:00Z most nights but 22:00-00:30Z on others) --
            # anything older falls through to the plain latest-row query
            # below, same as if no DC-bound row existed.
            prefer = _plan_lookup_airports()
            placeholders = ",".join("?" * len(prefer))
            cutoff = time.time() - 20 * 3600
            row = c.execute(f"""
                SELECT * FROM flight_events
                WHERE airline = ? AND flight_num = ? AND destination IN ({placeholders})
                  AND updated_at > ?
                  AND COALESCE(status, '') != 'expired'
                ORDER BY (status != 'cancelled') DESC, updated_at DESC
                LIMIT 1
            """, (airline, flight_num, *prefer, cutoff)).fetchone()
        if not row:
            row = c.execute("""
                SELECT * FROM flight_events
                WHERE airline = ? AND flight_num = ?
                  AND COALESCE(status, '') != 'expired'
                ORDER BY (status != 'cancelled') DESC, updated_at DESC
                LIMIT 1
            """, (airline, flight_num)).fetchone()
        if not row:
            return None
        plan = dict(row)
        flight = _find_flight_element(plan.get("raw_json"), f"{airline}{flight_num}")
        plan["hex"], plan["registration"] = _extract_aircraft_hex_registration(flight)
        pos = _extract_aircraft_position(flight)
        if pos:
            plan["position_lat"] = pos["position_lat"]
            plan["position_lon"] = pos["position_lon"]
            plan["altitude_ft"] = pos["altitude_ft"]
            plan["ground_speed_kt"] = pos["ground_speed_kt"]
            plan["position_time"] = pos["position_time"]
        return plan


def get_flight_plan_by_flight_num(callsign_or_number: str,
                                  origin: str | None = None) -> dict | None:
    """Fallback FDPS match by bare flight number (+ optional origin),
    ignoring the airline code entirely.

    2026-07-28: get_flight_plan_by_callsign() only matches the airline code
    embedded in the given identifier. That breaks for codeshare/regional-
    operated flights -- a flight marketed as "UAL4044" (United) is actually
    flown and filed with FAA as "ASH4044" (Mesa Airlines, operating as
    United Express). The marketing carrier's code never appears in FDPS at
    all for these, so the direct lookup always returns None even when FAA
    has a completely live flight plan on file. Confirmed this the hard way
    2026-07-28 checking UAL4044/UAL4056 by hand (both filed under "ASH").

    Strips any leading letters from `callsign_or_number` to get the bare
    number, then matches flight_num alone. `origin` narrows the match when
    given (recommended -- flight numbers get reused across carriers and
    routes on the same day, e.g. 4044 was seen as SWA/ENY/ASH on 2026-07-28
    alone), but is optional since callers may not have it yet.

    2026-08-27: flight_events.origin is stored in ICAO form (4-letter,
    e.g. "KPHL" -- confirmed against real FDPS-ingested rows), but callers
    -- add_flight_watchlist's own body.origin, and any human typing a
    watchlist entry by hand -- commonly pass the IATA 3-letter form
    ("PHL") instead. The exact-match WHERE clause silently found nothing
    for every IATA-form caller: confirmed live,
    get_flight_plan_by_flight_num("5265", origin="PHL") returned None
    while origin="KPHL" found a real, live-tracked JIA5265 plan for the
    identical flight. Every origin value seen in this system so far is
    CONUS ICAO (K-prefixed) -- widen a bare 3-letter code to also try the
    K-prefixed form (and the reverse, in case a caller passes ICAO
    already but a future non-US origin needs the 3-letter form).
    """
    import re
    m = re.match(r"^[A-Za-z]*(\d+[A-Za-z]?)$", callsign_or_number.strip())
    if not m:
        return None
    flight_num = m.group(1)

    origin_candidates: set[str] | None = None
    if origin:
        origin_clean = origin.strip().upper()
        origin_candidates = {origin_clean}
        if len(origin_clean) == 3 and origin_clean.isalpha():
            origin_candidates.add("K" + origin_clean)
        elif len(origin_clean) == 4 and origin_clean.startswith("K") and origin_clean[1:].isalpha():
            origin_candidates.add(origin_clean[1:])

    with conn() as c:
        if origin_candidates:
            placeholders = ",".join("?" for _ in origin_candidates)
            row = c.execute(f"""
                SELECT * FROM flight_events
                WHERE flight_num = ? AND origin IN ({placeholders})
                ORDER BY (status != 'cancelled') DESC, updated_at DESC
                LIMIT 1
            """, (flight_num, *origin_candidates)).fetchone()
        else:
            row = c.execute("""
                SELECT * FROM flight_events
                WHERE flight_num = ?
                ORDER BY (status != 'cancelled') DESC, updated_at DESC
                LIMIT 1
            """, (flight_num,)).fetchone()
        return dict(row) if row else None


# ── 2026-10-24: SWIM positions for the aircraft map (map rework, wave 1) ──────
# The runner's /api/map/aircraft merges this box's local receiver with the
# SWIM positions already stored here (flight_events from FDPS, terminal_tracks
# from TAIS). Everything below is additive: the bbox + age filter runs in SQL
# so a 5 s poll never pulls the whole table, and the hex/registration parse
# of raw_json (a full FIXM document per row -- see _find_flight_element) is
# cached per (flight_id, updated_at) so an unchanged row is parsed once, not
# once per poll.

_SWIM_HEX_REG_CACHE: dict[str, tuple[float | None, tuple[str | None, str | None]]] = {}
_SWIM_HEX_REG_CACHE_MAX = 4000


def _swim_hex_registration_cached(flight_id: str | None, callsign: str | None,
                                  updated_at: float | None,
                                  raw_json: str | None) -> tuple[str | None, str | None]:
    """(hex, registration) for one flight_events row, parsed with the same
    per-flight-scoped extractor get_flight_plan_by_callsign() uses, memoised
    by (flight_id, updated_at). updated_at changes on every upsert, so a
    stale entry can never outlive the row it was parsed from."""
    key = flight_id or ""
    hit = _SWIM_HEX_REG_CACHE.get(key)
    if hit is not None and hit[0] == updated_at:
        return hit[1]
    flight = _find_flight_element(raw_json, callsign or key)
    parsed = _extract_aircraft_hex_registration(flight)
    if len(_SWIM_HEX_REG_CACHE) >= _SWIM_HEX_REG_CACHE_MAX:
        # Bounded: drop the oldest-inserted half rather than growing with
        # every flight_id FDPS has ever sent through the bbox.
        for k in list(_SWIM_HEX_REG_CACHE)[: _SWIM_HEX_REG_CACHE_MAX // 2]:
            _SWIM_HEX_REG_CACHE.pop(k, None)
    _SWIM_HEX_REG_CACHE[key] = (updated_at, parsed)
    return parsed


def _swim_bbox_clause(lat_col: str, lon_col: str,
                      south: float, west: float, north: float, east: float) -> tuple[str, list]:
    """SQL fragment + params for a lat/lon box. A box that crosses the
    antimeridian (west > east) is matched as two lon ranges; nothing stored
    here is anywhere near it, but a wrong answer there would be silent."""
    if south > north:
        south, north = north, south
    sql = f" AND {lat_col} BETWEEN ? AND ?"
    params: list = [south, north]
    if west <= east:
        sql += f" AND {lon_col} BETWEEN ? AND ?"
        params += [west, east]
    else:
        sql += f" AND ({lon_col} >= ? OR {lon_col} <= ?)"
        params += [west, east]
    return sql, params


def _swim_position_from_flight_event(row: dict) -> dict:
    callsign = f"{row.get('airline') or ''}{row.get('flight_num') or ''}" or None
    hex_id, registration = _swim_hex_registration_cached(
        row.get("flight_id"), callsign, row.get("updated_at"), row.get("raw_json"))
    alt = row.get("altitude_ft")
    gs = row.get("ground_speed_kt")
    return {
        "flight_id": row.get("flight_id"),
        "callsign": callsign,
        "hex": hex_id.lower() if hex_id else None,
        "registration": registration,
        "lat": float(row["position_lat"]),
        "lon": float(row["position_lon"]),
        "altitude_ft": int(alt) if alt is not None else None,
        "ground_speed_kt": int(gs) if gs is not None else None,
        "track_deg": None,           # flight_events carries no track
        "updated_at": float(row.get("updated_at") or 0),
        "origin": row.get("origin"),
        "destination": row.get("destination"),
        "aircraft_type": row.get("aircraft_type"),
        "status": row.get("status"),
        "source": "fdps",
    }


def _iso_to_epoch(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def get_swim_positions_bbox(south: float, west: float, north: float, east: float,
                            max_age_s: int = 120, limit: int = 2000) -> dict:
    """SWIM positions inside the box, newer than max_age_s, newest first.

    Returns {"positions": [...], "truncated": bool}. FDPS (flight_events)
    first; TAIS terminal_tracks (PCT TRACON radar, callsign + Mode S only,
    no route) are appended when they are not already represented by an FDPS
    row with the same hex or callsign -- TAIS last_seen is ISO text
    (smes_parser._now_iso, "%Y-%m-%dT%H:%M:%SZ"), which compares correctly
    as text against a cutoff in the same shape. `limit` applies to the
    combined list; one extra row is fetched to set `truncated` honestly."""
    max_age_s = max(1, int(max_age_s))
    limit = max(1, int(limit))
    cutoff = time.time() - max_age_s
    bbox_sql, bbox_params = _swim_bbox_clause("position_lat", "position_lon",
                                              south, west, north, east)
    positions: list[dict] = []
    truncated = False
    with conn() as c:
        rows = c.execute(
            "SELECT flight_id, airline, flight_num, origin, destination, aircraft_type, "
            "status, position_lat, position_lon, altitude_ft, ground_speed_kt, raw_json, updated_at "
            "FROM flight_events WHERE position_lat IS NOT NULL AND position_lon IS NOT NULL "
            "AND updated_at > ?" + bbox_sql + " ORDER BY updated_at DESC LIMIT ?",
            (cutoff, *bbox_params, limit + 1),
        ).fetchall()
        if len(rows) > limit:
            truncated = True
            rows = rows[:limit]
        for r in rows:
            positions.append(_swim_position_from_flight_event(dict(r)))
        # TAIS merge -- runs even at the limit so `truncated` stays honest.
        seen_hex = {p["hex"] for p in positions if p["hex"]}
        seen_cs = {p["callsign"] for p in positions if p["callsign"]}
        cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        t_bbox_sql, t_bbox_params = _swim_bbox_clause("latitude", "longitude",
                                                      south, west, north, east)
        remaining = limit - len(positions)
        # +1 detects overflow; +25 slack so FDPS-duplicate tracks (skipped
        # below) do not mask a real extra one. PCT carries O(100) tracks.
        trows = c.execute(
            "SELECT track_id, facility, callsign, mode_s, latitude, longitude, altitude_ft, "
            "ground_speed, last_seen FROM terminal_tracks WHERE latitude IS NOT NULL "
            "AND longitude IS NOT NULL AND last_seen > ?" + t_bbox_sql +
            " ORDER BY last_seen DESC LIMIT ?",
            (cutoff_iso, *t_bbox_params, remaining + 26),
        ).fetchall()
        added = 0
        for tr in trows:
            t = dict(tr)
            hex_id = (t.get("mode_s") or "").strip().lower() or None
            cs = (t.get("callsign") or "").strip().upper() or None
            if (hex_id and hex_id in seen_hex) or (cs and cs in seen_cs):
                continue
            if added >= remaining:
                truncated = True
                break
            alt = t.get("altitude_ft")
            gs = t.get("ground_speed")
            positions.append({
                "flight_id": f"tais:{t.get('facility')}:{t.get('track_id')}",
                "callsign": cs,
                "hex": hex_id,
                "registration": None,
                "lat": float(t["latitude"]),
                "lon": float(t["longitude"]),
                "altitude_ft": int(alt) if alt is not None else None,
                "ground_speed_kt": int(gs) if gs is not None else None,
                "track_deg": None,
                "updated_at": _iso_to_epoch(t.get("last_seen")) or 0.0,
                "origin": None,
                "destination": None,
                "aircraft_type": None,
                "status": None,
                "source": "tais",
            })
            added += 1
    return {"positions": positions, "truncated": truncated}


def get_swim_last_leg(ident: str, max_age_s: int = 24 * 3600) -> dict | None:
    """Most recent flight_events row within max_age_s for a callsign or a
    Mode S hex, in the same shape as get_swim_positions_bbox() entries plus
    status/departure_time/arrival_time, or None.

    Callsign: airline + flight_num split exactly as get_flight_plan_by_callsign
    does. Hex: flight_events has no hex column (it lives inside raw_json), so
    the candidate set is narrowed in SQL with a LIKE on the two FIXM
    attribute shapes _extract_aircraft_hex_registration knows, over the
    bounded 24 h window, and confirmed by the real per-flight parse. A row
    with no position is still a valid "last leg" (origin/destination known)
    so position fields may be None."""
    import re as _re
    raw = (ident or "").strip().upper()
    if not raw:
        return None
    cutoff = time.time() - max(1, int(max_age_s))
    cols = ("flight_id, airline, flight_num, origin, destination, aircraft_type, status, "
            "position_lat, position_lon, altitude_ft, ground_speed_kt, raw_json, updated_at, "
            "departure_time, arrival_time")
    is_hex = bool(_re.fullmatch(r"[0-9A-F]{6}", raw))
    with conn() as c:
        row = None
        m = _re.match(r"^([A-Z]{2,3})(\d+[A-Z]?)$", raw)
        if m or (len(raw) > 3 and raw.isalnum() and not is_hex):
            airline, flight_num = (m.group(1), m.group(2)) if m else (raw[:3], raw[3:])
            row = c.execute(
                f"SELECT {cols} FROM flight_events WHERE airline = ? AND flight_num = ? "
                "AND updated_at > ? ORDER BY (status != 'cancelled') DESC, updated_at DESC LIMIT 1",
                (airline, flight_num, cutoff),
            ).fetchone()
        if row is None and is_hex:
            cands = c.execute(
                f"SELECT {cols} FROM flight_events WHERE updated_at > ? "
                "AND (raw_json LIKE ? OR raw_json LIKE ?) ORDER BY updated_at DESC LIMIT 25",
                (cutoff, f'%aircraftAddress="{raw}"%', f'%value="-{raw}"%'),
            ).fetchall()
            for cand in cands:
                d = dict(cand)
                cs = f"{d.get('airline') or ''}{d.get('flight_num') or ''}"
                hex_id, _reg = _swim_hex_registration_cached(
                    d.get("flight_id"), cs, d.get("updated_at"), d.get("raw_json"))
                if hex_id and hex_id.upper() == raw:
                    row = cand
                    break
        if row is None:
            return None
        d = dict(row)
    callsign = f"{d.get('airline') or ''}{d.get('flight_num') or ''}" or None
    hex_id, registration = _swim_hex_registration_cached(
        d.get("flight_id"), callsign, d.get("updated_at"), d.get("raw_json"))
    has_pos = d.get("position_lat") is not None and d.get("position_lon") is not None
    alt = d.get("altitude_ft")
    gs = d.get("ground_speed_kt")
    return {
        "flight_id": d.get("flight_id"),
        "callsign": callsign,
        "hex": hex_id.lower() if hex_id else None,
        "registration": registration,
        "lat": float(d["position_lat"]) if has_pos else None,
        "lon": float(d["position_lon"]) if has_pos else None,
        "altitude_ft": int(alt) if alt is not None else None,
        "ground_speed_kt": int(gs) if gs is not None else None,
        "track_deg": None,
        "updated_at": float(d.get("updated_at") or 0),
        "origin": d.get("origin"),
        "destination": d.get("destination"),
        "aircraft_type": d.get("aircraft_type"),
        "status": d.get("status"),
        "departure_time": d.get("departure_time"),
        "arrival_time": d.get("arrival_time"),
        "source": "fdps",
    }


def get_airport_coords(codes: Iterable[str]) -> dict[str, tuple[float, float]]:
    """{ICAO: (lat, lon)} for the 4-letter codes that resolve from the CIFP
    reference table (reference_cifp; airport reference points are plain
    idents there) -- anything that does not resolve is simply absent, never
    guessed. Used by the map's last-leg line; a missing airport means no
    line, not a wrong one."""
    wanted = sorted({(c or "").strip().upper() for c in codes
                     if c and len((c or "").strip()) == 4 and (c or "").strip().isalnum()})
    if not wanted:
        return {}
    out: dict[str, tuple[float, float]] = {}
    try:
        with conn() as c:
            rows = c.execute(
                "SELECT ident, lat, lon FROM cifp_fixes WHERE ident IN ("
                + ",".join("?" * len(wanted)) + ")",
                tuple(wanted),
            ).fetchall()
    except Exception as e:  # noqa: BLE001 -- reference table is optional
        log.debug("get_airport_coords: cifp_fixes unavailable (non-fatal): %s", e)
        return {}
    for r in rows:
        ident = r["ident"]
        if ident in out:
            continue
        out[ident] = (float(r["lat"]), float(r["lon"]))
    return out


# ── v23: dedicated FDPS/FIDS state tracking (fixes 2026-07-27 alert-spam bug) ─
#
# last_event_summary is a single shared field written by EVERY watchlist
# check type (OOOI phase transitions, fdps_status/fdps_cancelled/
# fdps_destination_change, fids_update, proximity, schedule inference) via
# update_watchlist_last_event(). _check_flight_fdps_cache and
# _check_flight_fids (both added earlier the same day as this fix) each
# compared their OWN new summary against that ONE shared field to decide
# whether to fire -- so a fire from a DIFFERENT check type in between ticks
# overwrote the field and made the NEXT check see a false "changed" positive,
# even though its own actual signal hadn't moved. This is confirmed as the
# proximate cause of three duplicate "UAL2670 FIDS DCA: gate B14 baggage 5
# Landed" pushes on 2026-07-27, each ~5 minutes apart, interleaved with
# unrelated fdps_status fires that kept clobbering last_event_summary.
#
# The OOOI-phase chain already solved this exact problem via its own
# dedicated oooi_phase/oooi_phase_updated_at columns (see init_db_v16() and
# update_watchlist_oooi_phase() -- same lesson, just not yet applied to FDPS
# or FIDS when they were wired in). This migration gives each of those two
# checks the same treatment: last_fdps_status/last_fdps_updated_at and
# last_fids_status/last_fids_updated_at, both independent of
# last_event_summary and of each other.
SCHEMA_V23 = """
ALTER TABLE watchlist_entries ADD COLUMN last_fdps_status TEXT;
ALTER TABLE watchlist_entries ADD COLUMN last_fdps_updated_at TEXT;
ALTER TABLE watchlist_entries ADD COLUMN last_fids_status TEXT;
ALTER TABLE watchlist_entries ADD COLUMN last_fids_updated_at TEXT;
"""


def init_db_v23() -> None:
    """Apply v23 schema -- dedicated FDPS/FIDS state columns. See SCHEMA_V23
    comment above. ALTER TABLE ADD COLUMN has no IF NOT EXISTS in SQLite, so
    each statement is tried independently and a 'duplicate column' error
    (already applied) is swallowed -- safe to call on every startup."""
    with conn() as c:
        for stmt in SCHEMA_V23.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


def update_watchlist_fdps_status(entry_id: str, status: str, updated_at: str) -> None:
    """Persist _check_flight_fdps_cache's own state for entry_id. Deliberately
    separate from update_watchlist_last_event()'s last_event_summary column
    and from update_watchlist_fids_status() -- see SCHEMA_V23 comment for why
    sharing a field across check types caused repeated re-firing."""
    with conn() as c:
        c.execute("""
            UPDATE watchlist_entries
            SET last_fdps_status=?, last_fdps_updated_at=?
            WHERE id=?
        """, (status, updated_at, entry_id))


def update_watchlist_fids_status(entry_id: str, status: str, updated_at: str) -> None:
    """Persist _check_flight_fids's own state for entry_id. Deliberately
    separate from update_watchlist_last_event()'s last_event_summary column
    and from update_watchlist_fdps_status() -- see SCHEMA_V23 comment for why
    sharing a field across check types caused repeated re-firing."""
    with conn() as c:
        c.execute("""
            UPDATE watchlist_entries
            SET last_fids_status=?, last_fids_updated_at=?
            WHERE id=?
        """, (status, updated_at, entry_id))


# ── v24: index for the 30-day flight_events retention scan ─────────────────
#
# export_old_flight_events() filters on updated_at with no supporting
# index -- confirmed via direct testing that a bare `WHERE updated_at < ?`
# scan against this table times out past 15s+ under concurrent write load
# at 220k+ rows (same class of problem SCHEMA_V22 solved for the
# airline+flight_num lookup). Without this, the new daily archival skill
# would hit the same kind of slow-DDL/slow-scan issue that caused the
# SCHEMA_V22 rollout's brief web outage, every single day instead of once.
SCHEMA_V24 = """
CREATE INDEX IF NOT EXISTS idx_flight_events_updated_at
    ON flight_events(updated_at);
"""


def init_db_v24() -> None:
    """Apply v24 schema -- index for the flight_events retention scan. See
    SCHEMA_V24 comment above."""
    with conn() as c:
        for stmt in SCHEMA_V24.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                c.execute(stmt)


SCHEMA_V25 = """
-- 2026-07-28: codeshare_map -- marketing<->operating carrier/flight-number
-- pairings. Operator request: infer airline flight-numbering blocks and
-- route-locks the same way we already infer aircraft identity (FAA +
-- OpenSky), starting from real confirmed pairs rather than a hand-authored
-- table someone has to keep current by hand. Seeded opportunistically by
-- add_flight_watchlist's FDPS flight_num-fallback match (see
-- web/routes/watchlist.py) -- every time that fallback fires, it has just
-- proven a marketing identifier and an FAA-filed operating identifier are
-- the same physical flight, live, in production. NULL marketing_flight_num
-- is a valid, meaningful state (carrier-level-only signal, e.g. a future
-- AeroAPI codeshares_iata capture) -- lookup/upsert logic must use IS,
-- not =, when matching on it.
CREATE TABLE IF NOT EXISTS codeshare_map (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    marketing_carrier TEXT NOT NULL,
    marketing_flight_num TEXT,
    operating_carrier TEXT,
    operating_flight_num TEXT,
    origin TEXT,
    destination TEXT,
    confidence INTEGER DEFAULT 1,
    source TEXT,
    first_seen_at TEXT,
    last_confirmed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_codeshare_marketing
    ON codeshare_map(marketing_carrier, marketing_flight_num);
CREATE INDEX IF NOT EXISTS idx_codeshare_operating
    ON codeshare_map(operating_carrier, operating_flight_num);
"""


def init_db_v25() -> None:
    """Apply v25 schema -- codeshare_map. See SCHEMA_V25 comment above."""
    with conn() as c:
        for stmt in SCHEMA_V25.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                c.execute(stmt)


def upsert_codeshare_mapping(marketing_carrier: str, marketing_flight_num: str | None,
                              operating_carrier: str | None, operating_flight_num: str | None,
                              origin: str | None, destination: str | None,
                              source: str) -> None:
    """Record or reinforce a marketing<->operating pairing. Matches on
    IS (not =) throughout since marketing_flight_num/operating_carrier are
    legitimately NULL for coarse, carrier-level-only signals -- SQLite\'s
    UNIQUE index treats every NULL as distinct, so a plain INSERT ... ON
    CONFLICT would silently accumulate duplicate rows for those; this
    explicit SELECT-then-INSERT/UPDATE avoids that."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    marketing_carrier = (marketing_carrier or "").upper() or None
    operating_carrier = (operating_carrier or "").upper() or None
    with conn() as c:
        existing = c.execute("""
            SELECT id FROM codeshare_map
            WHERE marketing_carrier IS ? AND marketing_flight_num IS ?
              AND operating_carrier IS ?
              AND relation = 'codeshare' AND retired_at IS NULL
        """, (marketing_carrier, marketing_flight_num, operating_carrier)).fetchone()
        if existing:
            c.execute("""
                UPDATE codeshare_map
                SET confidence = confidence + 1,
                    last_confirmed_at = ?,
                    origin = COALESCE(?, origin),
                    destination = COALESCE(?, destination),
                    operating_flight_num = COALESCE(?, operating_flight_num)
                WHERE id = ?
            """, (now, origin, destination, operating_flight_num, existing["id"]))
        else:
            c.execute("""
                INSERT INTO codeshare_map
                (marketing_carrier, marketing_flight_num, operating_carrier,
                 operating_flight_num, origin, destination, confidence,
                 source, first_seen_at, last_confirmed_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """, (marketing_carrier, marketing_flight_num, operating_carrier,
                  operating_flight_num, origin, destination, source, now, now))


def get_codeshare_mapping_by_marketing(marketing_carrier: str, marketing_flight_num: str,
                                        include_zero_confidence: bool = False,
                                        include_retired: bool = False) -> list[dict]:
    """Current links for a marketing/public number, both relations ('codeshare'
    and, since 2026-10-20 pg_schema/0082, 'atc_callsign'); each row carries its
    `relation`. Retired links (relinked or retired, kept as history) only with
    include_retired=True."""
    with conn() as c:
        q = """
            SELECT * FROM codeshare_map
            WHERE marketing_carrier = ? AND marketing_flight_num = ?
        """ + ("" if include_zero_confidence else " AND confidence > 0") + \
            ("" if include_retired else " AND retired_at IS NULL") + """
            ORDER BY confidence DESC
        """
        rows = c.execute(q, ((marketing_carrier or "").upper(), marketing_flight_num)).fetchall()
        return [dict(r) for r in rows]


def resolve_operating_callsign(ident: str) -> str | None:
    """Marketed flight (AC8825, ACA8825, UA8366, UAL8366) -> confirmed
    operating callsign (JZA825) via codeshare_map, or None. Normalises 2-letter
    IATA carrier codes to ICAO first -- codeshare_map stores ICAO, and an IATA
    identifier used to miss it outright (2026-10-05, AC8825)."""
    import re
    m = re.match(r"^([A-Za-z0-9]{2,3}?)(\d+[A-Za-z]?)$", (ident or "").strip().upper())
    if not m:
        return None
    carrier, num = m.group(1), m.group(2)
    if len(carrier) == 2:
        from common.airline_codes import IATA_TO_ICAO
        carrier = IATA_TO_ICAO.get(carrier, carrier)
    rows = get_codeshare_mapping_by_marketing(carrier, num)
    if not rows or not rows[0].get("operating_carrier"):
        return None
    op = f"{rows[0]['operating_carrier']}{rows[0].get('operating_flight_num') or num}"
    return op if op != f"{carrier}{num}" else None


def get_codeshare_mapping_by_operating(operating_carrier: str, operating_flight_num: str,
                                        include_zero_confidence: bool = False,
                                        include_retired: bool = False) -> list[dict]:
    with conn() as c:
        q = """
            SELECT * FROM codeshare_map
            WHERE operating_carrier = ? AND operating_flight_num = ?
        """ + ("" if include_zero_confidence else " AND confidence > 0") + \
            ("" if include_retired else " AND retired_at IS NULL") + """
            ORDER BY confidence DESC
        """
        rows = c.execute(q, ((operating_carrier or "").upper(), operating_flight_num)).fetchall()
        return [dict(r) for r in rows]


def decay_stale_codeshare_mappings(stale_after_days: int = 90, decay_amount: int = 1) -> dict:
    """Phase 3: periodic maintenance sweep for codeshare_map. Any entry not
    reconfirmed (see upsert_codeshare_mapping) in `stale_after_days` days
    loses `decay_amount` confidence, floored at 0. A mapping that reaches 0
    is not deleted -- the historical record stays -- but
    get_codeshare_mapping_by_marketing/by_operating exclude it by default
    (include_zero_confidence=True overrides), so a stale/likely-wrong
    pairing stops being trusted automatically without erasing the fact it
    was once observed. Intended to run on a schedule (12-24h, alongside
    whatever second-brain ingestion cadence ends up calling the analyze_*
    mining functions) -- not wired to a timer yet as of 2026-07-28, this is
    the callable primitive."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                           time.gmtime(time.time() - stale_after_days * 86400))
    with conn() as c:
        stale = c.execute("""
            SELECT id, marketing_carrier, marketing_flight_num, operating_carrier,
                   operating_flight_num, confidence, last_confirmed_at
            FROM codeshare_map
            WHERE datetime(last_confirmed_at) < datetime(?) AND confidence > 0
        """, (cutoff,)).fetchall()

        decayed = []
        zeroed = []
        for row in stale:
            new_conf = max(0, row["confidence"] - decay_amount)
            c.execute("UPDATE codeshare_map SET confidence = ? WHERE id = ?",
                     (new_conf, row["id"]))
            entry = {
                "marketing_carrier": row["marketing_carrier"],
                "marketing_flight_num": row["marketing_flight_num"],
                "operating_carrier": row["operating_carrier"],
                "operating_flight_num": row["operating_flight_num"],
                "old_confidence": row["confidence"],
                "new_confidence": new_conf,
                "last_confirmed_at": row["last_confirmed_at"],
            }
            decayed.append(entry)
            if new_conf == 0:
                zeroed.append(entry)

    return {
        "stale_after_days": stale_after_days,
        "checked": len(stale),
        "decayed": decayed,
        "zeroed_out": zeroed,
        "generated_at": now,
    }


# ── ATC-callsign lookaside -- v51, 2026-10-20 (bellwether batch; pg_schema/0082) ──
# Watch identifiers are PUBLIC flight numbers (EK231, LH414). A carrier may file an
# alphanumeric ATC callsign instead (EK231 = UAE3MX, LH414 = DLH3Y on 2026-10-19), so
# codeshare_map gains relation ('codeshare' | 'atc_callsign'), season, retired_at and
# superseded_by. An atc_callsign row: marketing_* = the public number (ICAO carrier +
# number), operating_* = the ATC callsign split 3 + rest (UAE / 3MX), origin and
# destination = the route it was seen on. One CURRENT link per public number and route;
# a relink retires the old row (retired_at, superseded_by = the new id) and never
# deletes it -- the W26 season change (2026-10-25) recycles alphanumerics.
ATC_LINK_SOURCES = ("fids_route_unique", "fids_leg_match", "route_continuity", "operator")
ATC_CALLSIGN_SEED = (
    # Verified 2026-10-19 from the IAD FIDS: one FIDS row, one SWIM-verified leg on the route.
    {"public": "EK231", "atc": "UAE3MX", "origin": "OMDB", "destination": "KIAD",
     "season": "W26-pending", "source": "fids_route_unique"},
    {"public": "LH414", "atc": "DLH3Y", "origin": "EDDM", "destination": "KIAD",
     "season": "W26-pending", "source": "fids_route_unique"},
)


def split_public_number(ident: str | None) -> tuple[str, str] | None:
    """('UAE', '231') from EK231 / UAE231 (IATA carriers to ICAO through
    common.airline_codes; leading zeros stripped). None when it is not a flight number."""
    from common.airline_codes import IATA_TO_ICAO, split_callsign
    parts = split_callsign(ident)
    if not parts:
        return None
    prefix, num = parts
    if len(prefix) == 3 and prefix.isalpha():
        return prefix, num
    icao = IATA_TO_ICAO.get(prefix)
    return (icao, num) if icao else None


def split_atc_callsign(callsign: str | None) -> tuple[str, str] | None:
    """('UAE', '3MX') from UAE3MX; ('KAL', '31') from KAL031. The ATC form is the
    3-letter ICAO designator + 1-4 characters starting with a digit (FAA ACID)."""
    import re
    cs = (callsign or "").strip().upper().replace(" ", "")
    m = re.match(r"^([A-Z]{3})([0-9][A-Z0-9]{0,3})$", cs)
    if not m:
        return None
    rest = m.group(2)
    if rest.isdigit():                # all-numeric: the same normalisation as split_callsign
        rest = rest.lstrip("0") or "0"
    return m.group(1), rest


def _norm_apt(code: str | None) -> str | None:
    c = (code or "").strip().upper()
    if len(c) == 3 and c.isalpha():
        return "K" + c
    return c or None


def get_atc_callsign_links(public_ident: str | None = None, include_retired: bool = False) -> list[dict]:
    """atc_callsign rows (all, or one public number's), current only unless
    include_retired. Newest first."""
    where, params = ["relation = 'atc_callsign'"], []
    if public_ident:
        pub = split_public_number(public_ident)
        if not pub:
            return []
        where.append("marketing_carrier = ? AND marketing_flight_num = ?")
        params += [pub[0], pub[1]]
    if not include_retired:
        where.append("retired_at IS NULL")
    with conn() as c:
        rows = c.execute("SELECT * FROM codeshare_map WHERE " + " AND ".join(where)
                         + " ORDER BY id DESC", tuple(params)).fetchall()
    return [dict(r) for r in rows]


def get_current_atc_callsign(public_ident: str, origin: str | None = None,
                             destination: str | None = None) -> str | None:
    """The current ATC callsign a public number is filed under on this route
    (UAE3MX for EK231 OMDB-KIAD), or None. A link whose stored route positively
    disagrees with the given origin/destination is not this flight."""
    o, d = _norm_apt(origin), _norm_apt(destination)
    for r in get_atc_callsign_links(public_ident):
        ro, rd = _norm_apt(r.get("origin")), _norm_apt(r.get("destination"))
        if o and ro and o != ro:
            continue
        if d and rd and d != rd:
            continue
        if r.get("confidence") is not None and int(r["confidence"]) <= 0:
            continue
        return f"{r['operating_carrier']}{r['operating_flight_num']}"
    return None


def upsert_atc_callsign_link(public_ident: str, atc_callsign: str, origin: str | None,
                             destination: str | None, source: str,
                             season: str | None = None) -> dict | None:
    """Record or reinforce public number -> ATC callsign on one route. Returns
    {"id", "action": "inserted"|"confirmed"|"relinked", "retired_id", "old_callsign"},
    or None when either side is not a flight identifier or the callsign is just the
    public number in ICAO form (nothing to look aside to).

    One current link per (public number, origin, destination): a different callsign
    for the same route retires the old row (retired_at, superseded_by = new id) and
    inserts the new one -- the history row is kept, never deleted."""
    if source not in ATC_LINK_SOURCES:
        raise ValueError(f"unknown atc_callsign link source {source!r}")
    pub = split_public_number(public_ident)
    atc = split_atc_callsign(atc_callsign)
    if not pub or not atc or pub == atc:
        return None
    o, d = _norm_apt(origin), _norm_apt(destination)
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        current = [dict(r) for r in c.execute("""
            SELECT id, operating_carrier, operating_flight_num FROM codeshare_map
            WHERE relation = 'atc_callsign' AND retired_at IS NULL
              AND marketing_carrier = ? AND marketing_flight_num = ?
              AND origin IS ? AND destination IS ?
            ORDER BY id DESC
        """, (pub[0], pub[1], o, d)).fetchall()]
        for row in current:
            if (row["operating_carrier"], row["operating_flight_num"]) == atc:
                c.execute("""
                    UPDATE codeshare_map
                    SET confidence = confidence + 1, last_confirmed_at = ?,
                        season = COALESCE(?, season)
                    WHERE id = ?
                """, (now, season, row["id"]))
                return {"id": row["id"], "action": "confirmed", "retired_id": None,
                        "old_callsign": None}
        new_id = c.execute("""
            INSERT INTO codeshare_map
            (marketing_carrier, marketing_flight_num, operating_carrier, operating_flight_num,
             origin, destination, confidence, source, first_seen_at, last_confirmed_at,
             relation, season)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 'atc_callsign', ?)
            RETURNING id
        """, (pub[0], pub[1], atc[0], atc[1], o, d, source, now, now, season)).fetchone()["id"]
        retired_id = old_cs = None
        for row in current:
            c.execute("UPDATE codeshare_map SET retired_at = ?, superseded_by = ? WHERE id = ?",
                      (now, new_id, row["id"]))
            retired_id = row["id"]
            old_cs = f"{row['operating_carrier']}{row['operating_flight_num']}"
    return {"id": new_id, "action": "relinked" if retired_id else "inserted",
            "retired_id": retired_id, "old_callsign": old_cs}


def retire_atc_callsign_link(link_id: int, superseded_by: int | None = None) -> bool:
    """Mark one link no longer current (kept as history). True if it was current."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        cur = c.execute("UPDATE codeshare_map SET retired_at = ?, superseded_by = ? "
                        "WHERE id = ? AND retired_at IS NULL", (now, superseded_by, link_id))
        return (cur.rowcount or 0) > 0


def seed_atc_callsign_links() -> int:
    """Insert ATC_CALLSIGN_SEED rows that have no current link yet (the SQLite twin
    of 0082's INSERT ... WHERE NOT EXISTS). Returns rows inserted."""
    n = 0
    for s_ in ATC_CALLSIGN_SEED:
        if get_current_atc_callsign(s_["public"], s_["origin"], s_["destination"]):
            continue
        res = upsert_atc_callsign_link(s_["public"], s_["atc"], s_["origin"], s_["destination"],
                                       s_["source"], season=s_["season"])
        if res and res["action"] == "inserted":
            n += 1
    return n


def init_db_v51() -> None:
    """Apply v51 schema -- codeshare_map relation/season/retired_at/superseded_by,
    watchlist_entries.alert_topic, and the ATC_CALLSIGN_SEED rows (SQLite twin of
    pg_schema/0082)."""
    with conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(codeshare_map)")}
        if cols and "relation" not in cols:
            c.execute("ALTER TABLE codeshare_map ADD COLUMN relation TEXT NOT NULL DEFAULT 'codeshare' "
                      "CHECK (relation IN ('codeshare', 'atc_callsign'))")
        for col, typ in (("season", "TEXT"), ("retired_at", "TEXT"), ("superseded_by", "INTEGER")):
            if cols and col not in cols:
                c.execute(f"ALTER TABLE codeshare_map ADD COLUMN {col} {typ}")
        if cols:
            c.execute("CREATE INDEX IF NOT EXISTS idx_codeshare_current_atc "
                      "ON codeshare_map(marketing_carrier, marketing_flight_num) "
                      "WHERE relation = 'atc_callsign' AND retired_at IS NULL")
        wcols = {r[1] for r in c.execute("PRAGMA table_info(watchlist_entries)")}
        if wcols and "alert_topic" not in wcols:
            c.execute("ALTER TABLE watchlist_entries ADD COLUMN alert_topic TEXT")
    if cols:
        seed_atc_callsign_links()


def init_db_v55() -> None:
    """Apply v55 schema -- event_series, event_editions and event_mentions, the events detected from the intel
    feeds (SQLite twin of pg_schema/0109; common/event_series.py)."""
    with conn() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS event_series (
                id INTEGER PRIMARY KEY, series_key TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                origin TEXT NOT NULL DEFAULT 'detected' CHECK (origin IN ('operator', 'detected')),
                scope_id INTEGER, genre TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
                created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS event_editions (
                id INTEGER PRIMARY KEY, series_id INTEGER NOT NULL, edition_year INTEGER NOT NULL,
                start_date TEXT, end_date TEXT, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
                UNIQUE (series_id, edition_year));
            CREATE TABLE IF NOT EXISTS event_mentions (
                id INTEGER PRIMARY KEY, edition_id INTEGER NOT NULL, series_id INTEGER NOT NULL,
                source_kind TEXT NOT NULL, source_ref TEXT, title TEXT NOT NULL, url TEXT NOT NULL, outlet TEXT,
                published_at REAL, ingested_at REAL NOT NULL, stage TEXT NOT NULL DEFAULT 'mention',
                score INTEGER NOT NULL DEFAULT 0, local INTEGER NOT NULL DEFAULT 0,
                highlight INTEGER NOT NULL DEFAULT 0, highlight_reason TEXT NOT NULL DEFAULT '',
                content_hash TEXT NOT NULL, UNIQUE (edition_id, content_hash));
            CREATE INDEX IF NOT EXISTS idx_event_mentions_series ON event_mentions(series_id);
            CREATE INDEX IF NOT EXISTS idx_event_mentions_ingested ON event_mentions(ingested_at);
        """)


def init_db_v54() -> None:
    """Apply v54 schema -- watchlist_entries.milestone_sources, the per-watch milestone
    source filter (SQLite twin of pg_schema/0108; common/milestone_sources.py)."""
    with conn() as c:
        wcols = {r[1] for r in c.execute("PRAGMA table_info(watchlist_entries)")}
        if wcols and "milestone_sources" not in wcols:
            c.execute("ALTER TABLE watchlist_entries ADD COLUMN milestone_sources TEXT")


def init_db_v52() -> None:
    """Apply v52 schema -- flight_ooooi_times.tfms_eta / tfms_eta_type /
    tfms_eta_at, TFMS's own arrival estimate for the watch ETA's TFMS tier
    (SQLite twin of pg_schema/0083; common/watch_eta.py)."""
    with conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(flight_ooooi_times)")}
        for col, typ in (("tfms_eta", "TEXT"), ("tfms_eta_type", "TEXT"), ("tfms_eta_at", "REAL")):
            if cols and col not in cols:
                c.execute(f"ALTER TABLE flight_ooooi_times ADD COLUMN {col} {typ}")



def init_db_v53() -> None:
    """Apply v53 schema -- drone_events and ais_sample_positions (SQLite twin
    of pg_schema/0084; maritime/drone geometry, second_brain.semantic.compile)."""
    with conn() as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS drone_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, uas_id TEXT NOT NULL,
                lat REAL, lon REAL, alt_m REAL, observed_at REAL NOT NULL,
                source TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_drone_events_uas ON drone_events(uas_id, observed_at);
            CREATE TABLE IF NOT EXISTS ais_sample_positions (
                dataset TEXT NOT NULL, mmsi TEXT NOT NULL, observed_at REAL NOT NULL,
                lat REAL NOT NULL, lon REAL NOT NULL, sog REAL, cog REAL, vessel_type TEXT,
                PRIMARY KEY (dataset, mmsi, observed_at));
            CREATE INDEX IF NOT EXISTS idx_ais_sample_mmsi ON ais_sample_positions(mmsi, observed_at);
        """)

_BATCH_TIMEOUT_RE = re.compile(r"^[1-9][0-9]{0,6}(ms|s|min)$")


def batch_statement_timeout(c, value: str) -> bool:
    """SET LOCAL statement_timeout for this transaction only, on Postgres; a no-op on the sqlite test path. Bounded,
    never 0 (unbounded). Returns True when issued."""
    from common import db_backend
    if db_backend.backend() != "postgres":
        return False
    if not _BATCH_TIMEOUT_RE.match(value):
        raise ValueError(f"batch timeout must be <n>ms|s|min, got {value!r}")
    c.execute(f"SET LOCAL statement_timeout = '{value}'")
    return True


def analyze_flight_number_patterns(min_samples: int = 5, dominance_threshold: float = 0.85,
                                   window_days: int = 30, now: float | None = None) -> dict:
    """Phase 2 mining over flight_events (30-day live window, operating-
    carrier data only -- flight_events is FDPS/FIXM, it has never carried a
    marketing code, see get_flight_plan_by_flight_num\'s docstring). Produces:
    (a) route_locks -- (airline, flight_num) pairs where one origin/dest
        pair dominates at or above `dominance_threshold` across at least
        `min_samples` observations;
    (b) block_histogram -- per-airline flight-number-range (bucketed by
        1000) observation counts, for spotting mainline-vs-regional-block
        numbering conventions.
    2026-12-12: the old full-table scan pulled every row into Python and hit
    the statement timeout (12-06, 12-09, 12-11; flight_events was 7.1 GB).
    The window is now explicit (`window_days` on the updated_at index) and
    the counting happens in SQL, one row per (airline, flight_num, origin,
    destination); the results for the same rows are unchanged.
    """
    from collections import defaultdict, Counter

    cutoff = (time.time() if now is None else now) - window_days * 86400
    with conn() as c:
        # 2026-12-13: still timed out at 21:06Z with the window -- flight_events keeps ~30-35 days, so a 30-day window
        # is nearly the whole 7 GB table, and the platform statement_timeout is 60s. A bounded batch limit for this
        # one transaction (SET LOCAL reverts at commit), the semantic compile's D6 pattern.
        batch_statement_timeout(c, "15min")
        rows = c.execute("""
            SELECT airline, flight_num, origin, destination, COUNT(*) AS n
            FROM flight_events
            WHERE airline IS NOT NULL AND flight_num IS NOT NULL
              AND updated_at >= ?
            GROUP BY airline, flight_num, origin, destination
        """, (cutoff,)).fetchall()

    by_key = defaultdict(Counter)
    for r in rows:
        by_key[(r["airline"], r["flight_num"])][(r["origin"], r["destination"])] += int(r["n"])

    route_locks = []
    for (airline, flight_num), counter in by_key.items():
        total = sum(counter.values())
        if total < min_samples:
            continue
        top_route, top_count = counter.most_common(1)[0]
        dominance = top_count / total
        if dominance >= dominance_threshold:
            route_locks.append({
                "airline": airline, "flight_num": flight_num,
                "origin": top_route[0], "destination": top_route[1],
                "dominance": round(dominance, 3), "samples": total,
            })
    route_locks.sort(key=lambda x: -x["samples"])

    block_hist: dict = {}
    for (airline, flight_num), counter in by_key.items():
        digits = "".join(ch for ch in flight_num if ch.isdigit())
        if not digits:
            continue
        num = int(digits)
        bucket = f"{(num // 1000) * 1000}-{(num // 1000) * 1000 + 999}"
        block_hist.setdefault(airline, {}).setdefault(bucket, 0)
        block_hist[airline][bucket] += sum(counter.values())

    return {
        "route_locks": route_locks,
        "block_histogram": block_hist,
        "sample_window": f"flight_events updated in the last {window_days}d",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


SCHEMA_V26 = """
-- 2026-07-28: train_events + vessel_events -- structured historical
-- accumulation tables, same role for trains/vessels that flight_events
-- plays for flights. Operator request: bring these two verticals up to
-- parity with the flight codeshare/route-lock work (same route-lock +
-- schedule-drift analysis, applied to Amtrak trains and DC-area AIS
-- vessel traffic -- water taxis, cruise ships).
CREATE TABLE IF NOT EXISTS train_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    train_number    TEXT,
    train_name      TEXT,
    route_name      TEXT,
    direction       TEXT,
    origin          TEXT,
    destination     TEXT,
    station_code    TEXT,
    station_name    TEXT,
    scheduled_time  TEXT,
    estimated_time  TEXT,
    status          TEXT,
    delay_minutes   INTEGER,
    platform        TEXT,
    fetched_at      REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_train_events_number
    ON train_events(train_number, fetched_at);
CREATE INDEX IF NOT EXISTS idx_train_events_number_station
    ON train_events(train_number, station_code, fetched_at);

CREATE TABLE IF NOT EXISTS vessel_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mmsi        TEXT,
    name        TEXT,
    lat         REAL,
    lon         REAL,
    sog         REAL,
    cog         REAL,
    hdg         REAL,
    nav_status  TEXT,
    ship_type   TEXT,
    source      TEXT,
    fetched_at  REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_vessel_events_mmsi
    ON vessel_events(mmsi, fetched_at);
"""


def init_db_v26() -> None:
    """Apply v26 schema -- train_events + vessel_events. See SCHEMA_V26
    comment above.

    2026-07-28 fix: order matters here. SCHEMA_V26's CREATE INDEX on
    station_code was failing with "no such column: station_code" on any
    deployment that had already run the original (pre-fix) v26 -- CREATE
    TABLE IF NOT EXISTS is a no-op against an existing table, so the new
    columns never appeared, and the CREATE INDEX statement (which DOES run
    unconditionally) then referenced a column that didn't exist yet. Fixed
    by running CREATE TABLE statements first, then the ALTER TABLE guard,
    then CREATE INDEX statements last -- so the columns always exist by
    the time anything indexes them, whether this is a fresh install or a
    pre-fix deployment catching up.

    2026-08-20: second, independent bug in that same fix, found while
    building db.init_db_all() and running the full migration chain against
    a genuinely empty database for the first time ever (every real
    deployment so far already had train_events from before this code
    existed, so this was never actually exercised). The CREATE-TABLE-first
    filter checked stmt.upper().startswith("CREATE TABLE") -- but the very
    first statement in SCHEMA_V26 begins with this docstring's own leading
    SQL comment (the "-- 2026-07-28: train_events..." block above), not
    the CREATE TABLE keyword, so .startswith() never matched it and
    train_events was silently never created by this function on a fresh
    DB. The later ALTER TABLE then failed outright with "no such table:
    train_events" instead of silently no-op'ing. Fixed by stripping
    leading comment lines before the startswith check."""
    def _strip_leading_comments(s: str) -> str:
        lines = s.splitlines()
        while lines and lines[0].strip().startswith("--"):
            lines.pop(0)
        return "\n".join(lines).strip()

    with conn() as c:
        for stmt in SCHEMA_V26.strip().split(";"):
            stmt = _strip_leading_comments(stmt)
            if stmt and stmt.upper().startswith("CREATE TABLE"):
                c.execute(stmt)
        # origin/destination/station_code/station_name were added to
        # SCHEMA_V26 after some deployments already ran the original
        # version -- ALTER TABLE ... ADD COLUMN for anyone whose
        # train_events predates this fix. Guarded so re-running is a no-op.
        existing_cols = {row["name"] for row in
                         c.execute("PRAGMA table_info(train_events)").fetchall()}
        for col in ("origin", "destination", "station_code", "station_name"):
            if col not in existing_cols:
                c.execute(f"ALTER TABLE train_events ADD COLUMN {col} TEXT")
        for stmt in SCHEMA_V26.strip().split(";"):
            stmt = stmt.strip()
            if stmt and stmt.upper().startswith("CREATE INDEX"):
                c.execute(stmt)


# ── Schema V27 — FAA ACFTREF.txt reference table (mfr_mdl_code decode) ──────
# 2026-08-02. the operator's directive: get FAA's own manufacturer/model decode
# locally too, not just OpenSky's -- redundant on purpose, so the two
# sources can be cross-checked against each other the same way FAA+OpenSky
# hex is already cross-checked in get_aircraft(). Real gap this closes:
# faa_aircraft_registry.mfr_mdl_code (e.g. "1390044") has been stored raw
# since v11 with no local way to decode it -- every prior lookup either left
# it opaque or required an external WebFetch to registry.faa.gov (done by
# hand for Q3Z66 earlier today, the exact case that prompted this).
#
# ACFTREF.txt ships inside the SAME ReleasableAircraft.zip MASTER.txt
# already comes from (confirmed 2026-08-02 via `unzip -l`) -- no new
# download, no new schedule, just parse one more file out of the zip
# fetch_faa_registry() already opens weekly.
#
# Column layout (confirmed against a live download, comma-delimited, one
# header row, trailing comma on every row):
#   0 CODE  1 MFR  2 MODEL  3 TYPE-ACFT  4 TYPE-ENG  5 AC-CAT
#   6 BUILD-CERT-IND  7 NO-ENG  8 NO-SEATS  9 AC-WEIGHT  10 SPEED
#   11 TC-DATA-SHEET  12 TC-DATA-HOLDER
# CODE matches faa_aircraft_registry.mfr_mdl_code exactly (verified:
# code 1390044 -> "BOMBARDIER INC" / "BD-100-1A10", matching both the
# registry.faa.gov web lookup and OpenSky's independent typecode CL30
# for Q3Z66, hex fb4617).

SCHEMA_V27 = """
CREATE TABLE IF NOT EXISTS faa_aircraft_reference (
    code            TEXT    PRIMARY KEY,
    manufacturer    TEXT,
    model           TEXT,
    type_acft       TEXT,
    type_engine     TEXT,
    ac_category     TEXT,
    no_engines      TEXT,
    no_seats        TEXT,
    ac_weight       TEXT,
    speed           TEXT,
    updated_at      REAL    NOT NULL
);
"""


def init_db_v27() -> None:
    """Apply v27 schema -- FAA ACFTREF.txt reference table. See SCHEMA_V27
    comment above for why."""
    with conn() as c:
        c.executescript(SCHEMA_V27)


def faa_acftref_upsert(records: list[dict]) -> int:
    """Bulk upsert FAA ACFTREF.txt reference records. Returns count upserted."""
    import time as _time
    now = _time.time()
    sql = """
        INSERT INTO faa_aircraft_reference
            (code, manufacturer, model, type_acft, type_engine, ac_category,
             no_engines, no_seats, ac_weight, speed, updated_at)
        VALUES
            (:code, :manufacturer, :model, :type_acft, :type_engine, :ac_category,
             :no_engines, :no_seats, :ac_weight, :speed, :updated_at)
        ON CONFLICT(code) DO UPDATE SET
            manufacturer = excluded.manufacturer,
            model        = excluded.model,
            type_acft    = excluded.type_acft,
            type_engine  = excluded.type_engine,
            ac_category  = excluded.ac_category,
            no_engines   = excluded.no_engines,
            no_seats     = excluded.no_seats,
            ac_weight    = excluded.ac_weight,
            speed        = excluded.speed,
            updated_at   = excluded.updated_at
    """
    for r in records:
        r["updated_at"] = now
    with conn() as c:
        c.executemany(sql, records)
    return len(records)


def faa_acftref_lookup(code: str) -> dict | None:
    """Decode a faa_aircraft_registry.mfr_mdl_code into manufacturer/model
    via the local ACFTREF reference table. Returns None if the code isn't
    in the table (e.g. registry updated before a reference re-import)."""
    if not code:
        return None
    with conn() as c:
        row = c.execute(
            "SELECT * FROM faa_aircraft_reference WHERE code=?", (code.strip(),)
        ).fetchone()
    return dict(row) if row else None


# ── Schema V28 — STDDS safety-logic hold bar + surface movement events ──────
#
# Added 2026-08-03. Two more STDDS message shapes discovered on the same
# SWIM subscription that already carries SMES/TAIS (see smes_parser.py):
#
# SafetyLogicHoldBar -- ASDE-X runway-safety-logic status per airport.
# Fields confirmed from real samples (KCLT, KCVG): <airport>, <control>
# (seen as "1" in every live sample so far -- likely a reporting-enabled
# flag, not itself the alert signal), <status> (a long digit string, ~68-70
# chars, mostly zeros with occasional non-zero digits at scattered
# positions). No FAA ICD/interface document is available to this project
# confirming what each digit position means -- treat status as an opaque
# per-airport bitmask whose CHANGE is the reliable signal, not a decoded
# "which light/runway" classification. Do not claim more precision than
# that in any alert text.
#
# SurfaceMovementEventMessage -- discrete per-aircraft ground-movement
# events (confirmed live: "spotout" [pushback], "runwayin"/"runwayout",
# "on" [touchdown], carried in both a current <event> field and a rolling
# <events><eventRecord> history). status field seen as "onrunway" /
# "onsurface" (taxiing). This is what actually lets us count "how many
# aircraft are in the taxi phase right now" per airport, as opposed to
# just raw ASDE-X track density.
SCHEMA_V28 = """
CREATE TABLE IF NOT EXISTS stdds_safety_status (
    airport         TEXT PRIMARY KEY,
    control         TEXT,
    status_bitmask  TEXT NOT NULL,
    last_seen       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS surface_movement_events (
    track_id             TEXT NOT NULL,
    airport              TEXT NOT NULL,
    callsign             TEXT,
    event                TEXT,
    status               TEXT,
    runway               TEXT,
    latitude             REAL,
    longitude            REAL,
    altitude_ft          REAL,
    event_time           TEXT,
    departure_airport    TEXT,
    destination_airport  TEXT,
    last_seen            TEXT NOT NULL,
    PRIMARY KEY (airport, track_id)
);
CREATE INDEX IF NOT EXISTS idx_surface_movement_events_status
    ON surface_movement_events(airport, status);
"""


def init_db_v28() -> None:
    """Apply v28 schema -- STDDS safety-logic status + surface movement
    (taxi) events. See SCHEMA_V28 comment above."""
    with conn() as c:
        c.executescript(SCHEMA_V28)

# 2026-08-03: adds outbound-egress tracking columns to the existing
# audit_log table (no new table -- this is state ON the audit_log rows
# themselves, not a separate log). ALTER TABLE ADD COLUMN has no IF NOT
# EXISTS in SQLite, so each statement is tried independently and a
# "duplicate column" error (already applied) is swallowed -- same pattern
# as SCHEMA_V23, safe to call on every startup.
SCHEMA_V29 = """
ALTER TABLE audit_log ADD COLUMN egress_status TEXT NOT NULL DEFAULT 'pending';
ALTER TABLE audit_log ADD COLUMN egress_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE audit_log ADD COLUMN egress_last_error TEXT;
CREATE INDEX IF NOT EXISTS idx_audit_log_egress_status ON audit_log(egress_status);
"""


def init_db_v29() -> None:
    """Apply v29 schema -- compliance-egress tracking columns on
    audit_log. See SCHEMA_V29 comment above and common/compliance_egress.py
    for the actual push logic this enables."""
    with conn() as c:
        for stmt in SCHEMA_V29.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


# 2026-08-03: append-only history of every SafetyLogicHoldBar bitmask
# CHANGE (not every raw message -- STDDS re-sends the current value on a
# short cycle regardless of whether it changed, logging every one of
# those would be pure noise for this purpose) for DCA/IAD/BWI only, per
# operator direction for local reverse-engineering of the bit-position
# mapping (no FAA ICD available -- see the SafetyLogicHoldBar comment
# above parse_safety_logic_message). Deliberately scoped to the three
# home-region airports rather than all ~37 currently observed nationwide
# -- operator's own call: the bit encoding is presumably an ASDE-X
# protocol-level constant, not airport-specific, so DC-only data should
# be enough to find real correlations without the volume of a nationwide
# log. Meant to be joined against surface_movement_events (airport +
# event_time) as the first correlation source -- same underlying ASDE-X
# sensor network as the safety-logic signal itself, already being logged
# with real runway/event detail. ADS-B/ACARS enrichment is a planned
# follow-on once there is enough history here to correlate against, not
# built yet.
SCHEMA_V30 = """
CREATE TABLE IF NOT EXISTS stdds_safety_status_history (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    airport           TEXT NOT NULL,
    control           TEXT,
    previous_bitmask  TEXT,
    new_bitmask       TEXT NOT NULL,
    changed_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stdds_safety_status_history_airport_time
    ON stdds_safety_status_history(airport, changed_at);
"""


def init_db_v30() -> None:
    """Apply v30 schema -- stdds_safety_status_history (DCA/IAD/BWI bit-
    mapping reverse-engineering log). See SCHEMA_V30 comment above."""
    with conn() as c:
        c.executescript(SCHEMA_V30)


# Airports this history log covers -- kept as one constant so the ingest
# side (smes_parser.check_incursion_alert) and any future analysis/API
# code agree on scope without duplicating the literal set.
STDDS_SAFETY_HISTORY_AIRPORTS = frozenset({"KDCA", "KIAD", "KBWI"})


# 2026-08-09: additive columns for vessel physical dimensions, added ahead
# of the ingestion path that would populate them (nothing currently writes
# these -- see init_db_v31 docstring). Nullable REAL, safe on every
# existing row. ALTER TABLE ADD COLUMN has no IF NOT EXISTS in SQLite, so
# each statement is tried independently and a "duplicate column" error
# (already applied) is swallowed -- same pattern as SCHEMA_V23/V29.
SCHEMA_V31 = """
ALTER TABLE vessel_events ADD COLUMN loa_m     REAL;
ALTER TABLE vessel_events ADD COLUMN beam_m    REAL;
ALTER TABLE vessel_events ADD COLUMN draught_m REAL;
"""


def init_db_v31() -> None:
    """Apply v31 schema -- vessel_events.loa_m/beam_m/draught_m. See
    SCHEMA_V31 comment above.

    Honest scope note (2026-08-09, per operator request to break tanker/
    bulk-carrier traffic down by weight class -- Panamax, Neopanamax,
    Suezmax, Aframax, VLCC/ULCC, Handysize/Handymax/Capesize/VLOC, etc.):
    those classes are conventionally defined by vessel length/beam/draught
    (constrained by which canals/straits a hull can transit), NOT by the
    AIS ship_type code, which only has coarse 10-wide buckets (70-79
    "cargo", 80-89 "tanker") with no size information at all. AIS Static
    and Voyage Data messages (Type 5) DO carry dimension-to-bow/stern/
    port/starboard fields that let length-overall and beam be derived --
    but nothing in this codebase captures them yet: _norm_vessel() in
    runner/main.py (all three sources -- local, aishub.net, Kpler) reads
    only position/nav fields today, and AISHub's exact field names for
    those dimensions (commonly A/B/C/D/DRAUGHT in AIS parlance, but not
    confirmed against a real AISHub payload in this codebase) need
    verifying against a live response once AIS_AISHUB_ID is actually
    registered, rather than guessed and shipped unverified. This migration
    only adds the columns so _tanker_weight_class()/_bulk_carrier_
    weight_class() below have somewhere to read from the moment that
    ingestion wiring lands -- both currently return "insufficient_data"
    for every row, honestly, since loa_m is never populated yet."""
    with conn() as c:
        for stmt in SCHEMA_V31.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


# 2026-08-12: additive columns for a new osint_scopes scope_type="event" --
# a named, dated, venue-bound occurrence (conference, summit, forum) as
# opposed to the existing scope_types (keyword/ep_*/brand_monitor/
# market_intel/competitor/marketing), none of which carry any structure
# beyond a free-text query_terms/label pair. Added for COS26 (the Global
# Chief of Staff Dialogue, Oct 22-23 2026, Atlantic Council, Washington DC)
# -- a geopolitical conference relevant to [operator LLC] both as
# EP/logistics context (VIP ground transport demand around the venue) and
# as a marketing/positioning opportunity (see osint_monitor.py's
# _EVENT_SCOPE_TYPES narrative handling). Same idempotent ALTER-TABLE
# pattern as SCHEMA_V31 -- each statement tried independently, "duplicate
# column" swallowed so this is safe to re-run.
SCHEMA_V32 = """
ALTER TABLE osint_scopes ADD COLUMN event_name TEXT;
ALTER TABLE osint_scopes ADD COLUMN audience   TEXT;
ALTER TABLE osint_scopes ADD COLUMN genre      TEXT;
"""


def init_db_v32() -> None:
    """Apply v32 schema -- osint_scopes.event_name/audience/genre. See
    SCHEMA_V32 comment above."""
    with conn() as c:
        for stmt in SCHEMA_V32.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


# 2026-08-12: cross-outlet story clustering for osint_items. Operator
# observation: Google News RSS titles are formatted "Headline - Outlet
# Name", and the same real-world story (e.g. COS26 coverage) routinely
# shows up as several separate osint_items rows -- one per outlet -- with
# an identical headline. osint_monitor.py now splits that at ingest time
# into headline/outlet, and fingerprints the normalized headline into
# story_key so items covering the same story (same headline, different
# outlet) can be clustered client-side instead of appearing as unrelated
# duplicate-looking rows. Deliberately exact-normalized-match, not fuzzy
# similarity -- see osint_monitor._story_key docstring for why.
SCHEMA_V33 = """
ALTER TABLE osint_items ADD COLUMN headline  TEXT;
ALTER TABLE osint_items ADD COLUMN outlet    TEXT;
ALTER TABLE osint_items ADD COLUMN story_key TEXT;
CREATE INDEX IF NOT EXISTS idx_osint_items_story ON osint_items(story_key);
"""


def init_db_v33() -> None:
    """Apply v33 schema -- osint_items.headline/outlet/story_key. See
    SCHEMA_V33 comment above."""
    with conn() as c:
        for stmt in SCHEMA_V33.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


SCHEMA_V34 = """
CREATE TABLE IF NOT EXISTS flight_ooooi_times (
    gufi                TEXT PRIMARY KEY,
    callsign            TEXT,
    airline             TEXT,
    flight_num          TEXT,
    origin              TEXT,
    destination         TEXT,
    airline_out_time    TEXT,
    airline_off_time    TEXT,
    airline_on_time     TEXT,
    airline_in_time     TEXT,
    original_departure  TEXT,
    original_arrival    TEXT,
    flight_status       TEXT,
    updated_at          REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS idx_flight_ooooi_times_num ON flight_ooooi_times(airline, flight_num);
"""


def init_db_v34() -> None:
    """Apply v34 schema -- flight_ooooi_times, a durable per-GUFI record of
    TFMS's real airline-reported OOOI times (airlineOutTime/OffTime/OnTime/
    InTime) plus originalDeparture/originalArrival (the actual scheduled
    times FIXM/TFMS carries in flightTimeData -- see tfms_parser.py's
    _handle_flight_times docstring). Added 2026-08-20 so a genuine
    scheduled-vs-actual on-time/delay computation is possible per flight
    number over time -- before this, TFMS's OOOI block only ever fired a
    transient watchlist alert (shared/watchlist.watchlist_event_hit) and was
    never persisted anywhere durable, so no historical on-time rate could
    ever be computed. See SCHEMA_V34 comment above."""
    with conn() as c:
        for stmt in SCHEMA_V34.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


SCHEMA_V35 = """
CREATE TABLE IF NOT EXISTS session_grants (
    id              TEXT PRIMARY KEY,
    command_pattern TEXT NOT NULL,
    granted_by      TEXT,
    reasoning       TEXT,
    scope           TEXT,
    granted_at      REAL,
    expires_at      REAL,
    revoked_at      REAL
);
CREATE INDEX IF NOT EXISTS idx_session_grants_pattern
    ON session_grants(command_pattern, expires_at);
"""


def init_db_v35() -> None:
    """Apply v35 schema -- session_grants. Added 2026-08-20 as part of the
    dual-GPG-key signing model (see the operator/agent trust-boundary work
    the same day, docs/COMPLIANCE_SECURITY.md and CLAUDE.md's "Agent
    signing" section). A session_grant is a bounded, human-issued exemption
    from the per-signature approval-gate round-trip (see
    scripts/sudo-approval-gate.sh) for a specific command_pattern -- e.g.
    "sign-manifest:agent-key" -- so a human doing a long batch of agent
    work doesn't have to tap Allow on their phone for every single
    signature. Deliberately separate from the existing count_recent_
    approvals()/promotion_candidate mechanism (create_approval_request()'s
    docstring): that one is a slow, multi-day trust-building path toward a
    PERMANENT standing exemption; this is a short, explicit, always-bounded
    grant a human issues on purpose for one sitting. A grant changes
    friction, never the record -- every individual use of an active grant
    still gets its own db.audit() row (see scripts/agent-sign-manifest.sh)."""
    with conn() as c:
        for stmt in SCHEMA_V35.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


SCHEMA_V36 = """
ALTER TABLE nas_programs ADD COLUMN key_scheme INTEGER;
ALTER TABLE nas_programs ADD COLUMN legacy_correlate_id TEXT;
UPDATE nas_programs SET key_scheme = 1
    WHERE type IN ('GDP', 'GS') AND key_scheme IS NULL;
"""


def init_db_v36() -> None:
    """Apply v36 schema -- key_scheme + legacy_correlate_id on nas_programs.
    Added 2026-08-23 alongside the GDP/GS ElementTree-truthiness fix in
    tfms_parser.py (see _first_present() there -- same bug class as the
    FDPS squawk bug, tests/ingest/test_fdps_element_truthiness.py): every
    GDP/GS program_id written before this fix was silently keyed off
    advisoryValidPeriod's start instead of the intended
    cumulativeProgramPeriod (GDP) / groundStopPeriod (GS) field, because
    an `or` chain over childless leaf Elements always falls through to
    the last candidate. Fixing the parser changes what program_id a
    currently-active program computes to on its very next update --
    instead of upserting the existing row, it would silently create a
    duplicate under the new key and leave the old row orphaned (nothing
    in this codebase ever marks TFMS-sourced nas_programs rows inactive
    -- deactivate_absent_programs() is only called from the REST
    poller/fetchers/nas.py path, a completely different program_id
    scheme, confirmed via grep -rn "deactivate_absent_programs" src/).

    key_scheme distinguishes the two eras without deleting, renaming, or
    silently re-keying anything:
      NULL -- not applicable (REST-sourced nas.py rows, AFP rows -- AFP
              was never subject to this bug, its handler already used
              explicit `is not None` selection from day one)
      1    -- GDP/GS row written under the old, wrong key ("legacy"/"v1")
      2    -- GDP/GS row written under the fixed key ("v2"), stamped by
              write_tfms_programs() going forward

    The UPDATE above is a one-time backfill: every GDP/GS row that
    exists at the moment this migration first runs predates the fix by
    definition (the fix and this migration ship together), so it gets
    stamped key_scheme=1. Safe if this ever re-runs against a still-NULL
    GDP/GS row later too -- treating unknown as legacy is the
    conservative default, not a correctness risk.

    legacy_correlate_id is a best-effort link from a new (v2) row to the
    most recent (v1) row for the same type+facility (see
    find_legacy_nas_program()) within a 48h window -- lets a program
    that straddles the cutover still be recognized as the same
    real-world program across the key change without an exact-match
    join, satisfying the operator's ask for 30-day cross-cutover
    correlation.

    Retention: nothing in this repo currently deletes nas_programs rows
    at all (confirmed via grep -rn "nas_programs" src/ for
    DELETE/prune -- zero hits) -- key_scheme=1 ("v1"/legacy/pre-fix,
    e.g. for demo purposes) rows are not at any deletion risk today by
    default. This column exists to make that "kept for demo/correlation"
    property explicit and queryable rather than incidental. If a prune
    job is ever added for nas_programs, it MUST exempt key_scheme=1 rows
    younger than 30 days (operator's stated minimum 14, preferred 30)
    from their fetched_at, not just delete on some universal age cutoff."""
    with conn() as c:
        for stmt in SCHEMA_V36.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


SCHEMA_V37 = """
ALTER TABLE watchlist_entries ADD COLUMN departure_delay_min INTEGER;
"""


def init_db_v37() -> None:
    """Apply v37 schema -- departure_delay_min on watchlist_entries.

    Operator directive 2026-08-23: a transient flight watchlist entry's
    auto_remove_at (see _default_auto_remove_at() in
    web/routes/watchlist.py -- scheduled_arrival + 6h when known at
    add-time, else added_at + 24h fallback) should extend by the real
    departure delay the moment the flight actually goes airborne, not
    just sit on the original estimate -- a flight that pushed back 2h
    late still needs ~2h more runway on the back end before its now-later
    actual arrival. See shared.watchlist.extend_auto_remove_for_delay(),
    called from ingest/parsers/tfms_parser.py::_handle_flight_times() the
    moment a real airlineOffTime is observed.

    departure_delay_min is purely additive (never drops/renames anything)
    and serves double duty: it records the real delay applied (0 for an
    on-time-or-early departure, still worth recording so a repeat isn't
    mistaken for "never processed"), and its NULL-ness is the idempotency
    guard -- extend_watchlist_auto_remove_for_delay() only ever fires once
    per entry (`WHERE departure_delay_min IS NULL`), since TFMS can resend
    the same airlineOffTime on a later message and re-extending on every
    resend would compound indefinitely."""
    with conn() as c:
        for stmt in SCHEMA_V37.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


SCHEMA_V38 = """
CREATE INDEX IF NOT EXISTS idx_faa_registry_mode_s_hex_lower
    ON faa_aircraft_registry(LOWER(mode_s_hex));
CREATE INDEX IF NOT EXISTS idx_opensky_registry_icao24_lower
    ON opensky_aircraft_registry(LOWER(icao24));
CREATE INDEX IF NOT EXISTS idx_opensky_registry_registration_upper_nodash
    ON opensky_aircraft_registry(UPPER(REPLACE(registration, '-', '')));
"""


def init_db_v38() -> None:
    """Apply v38 schema -- expression indexes matching the WHERE-clause
    functions in faa_lookup_by_hex()/opensky_lookup_by_hex()/
    opensky_lookup_by_registration().

    2026-08-26 fix (Opus blind review C-17): those three lookups wrap the
    indexed column in LOWER()/UPPER(REPLACE()) in the WHERE clause, which
    SQLite can't satisfy with a plain index on the bare column -- every
    call was a full table scan (measured live: ~0.45-1.9s over 519,991
    rows). GET /api/v1/aircraft/{id} calls this anonymously on the
    single-worker event loop, so a request loop against it was an
    unauthenticated remote stack-restart primitive (starves the loop past
    the watchdog's /healthz timeout). SQLite supports expression indexes
    on the exact same expression used in the query -- these let the
    planner use an index seek instead of a scan without changing any
    query or stored data.
    """
    with conn() as c:
        for stmt in SCHEMA_V38.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                c.execute(stmt)


SCHEMA_V39 = """
ALTER TABLE watchlist_entries ADD COLUMN hex_source TEXT;
ALTER TABLE watchlist_entries ADD COLUMN hex_updated_at TEXT;
ALTER TABLE watchlist_entries ADD COLUMN hex_corroborated_at TEXT;
"""


def init_db_v39() -> None:
    """Apply v39 schema -- hex/registration provenance tracking.

    2026-08-28 (operator directive, "figure out what fix or guardrail we
    need to put in to prevent this in the future"): root cause was a real,
    confirmed gap -- once an entry has ANY hex_id set, resolve_flight_
    identity()'s lookup priority order queries FUTURE local sources BY
    that hex (`elif expected_hex: ac = _local_ac_by_hex(expected_hex)`),
    never again by callsign, and always sets resolved_via_hex=True on that
    path -- which is exactly the flag the existing identity-mismatch check
    (`if expected_hex and hex_id and hex_id != expected_hex and not
    resolved_via_hex`) is gated to SKIP. So once ANY hex is set -- correct
    or not, operator-typed or auto-resolved -- the system can never again
    independently notice it was wrong. Confirmed live: UA1453's SFO-IAD
    leg got an operator-supplied tail (Q5C64, cross-checked against
    FlightAware) hand-written directly into hex_id/registration with no
    way to distinguish "operator claim, never corroborated locally" from
    "this box's own ADS-B/FDPS actually saw it" -- and no future local
    sighting would ever have been allowed to confirm OR contradict it.

    hex_source ("operator" | "adsb" | "fdps") records provenance.
    hex_updated_at is when it was last set (any source). hex_corroborated_
    at is when local ADS-B/FDPS last independently confirmed it via a
    CALLSIGN-based (not hex-based) match -- NULL means "never
    corroborated," the exact gap this closes. See
    shared.watchlist.resolve_flight_identity()'s corroboration pass (added
    alongside this migration) and common.db.set_watchlist_identity()'s
    now-required `source` param."""
    with conn() as c:
        for stmt in SCHEMA_V39.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


SCHEMA_V40 = """
ALTER TABLE watchlist_entries ADD COLUMN oooi_source TEXT;
ALTER TABLE watchlist_entries ADD COLUMN last_tbfm_status TEXT;
ALTER TABLE watchlist_entries ADD COLUMN last_tbfm_updated_at TEXT;
"""

# Source authority for oooi_phase specifically (2026-08-28, operator
# directive: "given the lack of any others, let TBFM also be in the
# authority chain"). Higher wins a same-phase update; a strictly LOWER
# phase (using _OOOI_PHASE_ORDER below) is never accepted regardless of
# source -- OOOI only moves forward. ACARS is the aircraft's own avionics
# reporting wheels/gate events directly -- most authoritative by
# construction. TFMS's flightTimeData carries the airline's own literal
# reported OUT/OFF/ON/IN times -- second. TBFM doesn't carry a literal
# OOOI timestamp (see update_watchlist_tbfm_status below, a dedicated
# field instead, not forced into this enum) but is listed here for when a
# future signal from it legitimately does. ADS-B/inferred is last --
# useful for filling in when nothing else has reported yet, but never
# allowed to overwrite a real report from one of the others.
_OOOI_SOURCE_PRIORITY = {"fids": -1, "adsb": 0, "tbfm": 1, "tfms_airline": 2, "tfms": 2, "smes": 3, "acars": 4}

# ── OOOI source AUTHORITY TIERS (0065, 2026-09-23) ───────────────────────────
# Distinct from _OOOI_SOURCE_PRIORITY above, which only breaks same-phase ties.
# This answers a different question: WHO IS ENTITLED to assert an assertive
# phase at all. Operator directive, after two false landings in one evening
# (UA1240 swept "landed" at FL370/504kts; UA2408 swept 3.5h before arrival):
#
#   SWIM -- FDPS and SWIM-borne FIDS -- is the ultimate validator.
#   Local receivers may NEVER authoritatively claim off/on/in unless BOTH
#   (a) SWIM is demonstrably down, measured from feed_state not assumed, and
#   (b) that same local receiver already held a prior track on the entry.
#   Whichever source took the initial lock keeps it: nothing below that tier
#   may authorize off/on/in while the lock holder's feed is alive.
#
# Higher wins. Gaps left between tiers so a source can be inserted without
# renumbering (which would silently re-rank existing locks).
_OOOI_SOURCE_TIER = {
    # Tier 40 -- SWIM. The validator of record.
    # 2026-10-18: "swim_fids" removed -- an unused SWIM-tier name the exact
    # source=="fids" deny did not cover (Phase A #13, latent bypass). TFDM gets
    # its own name when it exists. Any source containing "fids" is now denied.
    "fdps": 40, "tbfm": 40, "tfms": 40, "smes": 40,
    # 2026-10-05: TFMS-carried AIRLINE-POSTED OOOI times, split from "tfms".
    # Same tier (so the lock rules are unchanged) but never allowed to assert
    # a milestone a SWIM surface observation covers -- see the rule in
    # _oooi_authority_check.
    "tfms_airline": 40,
    "itws": 40, "aim": 40,
    # Tier 30 -- network aggregators. The standing OOOI rule admits these
    # alongside SWIM (memory: OOOI SWIM authority). Off-box, multi-receiver.
    "acars": 30, "adsb": 30,
    # Tier 20 -- MWAA airport display. Not a sensor, not the aircraft's own
    # report, and known wrong on timing (UAL2670 2026-07-27: "Landed" 15 min
    # early; UAL599 2026-09-27: early arrival while at cruise). As of the
    # 2026-09-27 directive FIDS is ENRICHMENT ONLY (gate/baggage) and is
    # hard-denied from asserting any OOOI phase in _oooi_authority_check above;
    # this tier entry is retained only for same-phase tie-break bookkeeping and
    # is never reached for an assertive phase.
    "fids": 20,
    # Tier 10 -- LOCAL receivers. Single point of view, no redundancy, and
    # explicitly excluded from OOOI confirmation by standing rule. Reaches
    # authority ONLY via the (a)+(b) escape hatch above.
    "local_adsb": 10, "local_acars": 10, "dump1090": 10, "acarshub": 10,
    "dumpvdl2": 10,
    # Tier 0 -- inference. A guess, not an observation. May never assert an
    # assertive phase under any condition, including total SWIM outage.
    # This is the writer that produced tonight's UA2408 failure.
    "schedule": 0, "schedule_inference": 0,
}

# Phases that drive sweeps and notifications, and are therefore gated. out and
# pre_departure stay ungated -- being wrong about them costs nothing, and
# gating them would block the pre-track bookkeeping the gate itself relies on.
_OOOI_ASSERTIVE_PHASES = frozenset({"off", "on", "in"})

_OOOI_LOCAL_SOURCES = frozenset({"local_adsb", "local_acars", "dump1090",
                                 "acarshub", "dumpvdl2"})

# feed_state keys for the SWIM push feeds. "SWIM is down" means EVERY one of
# these is stale -- one dead feed is not an outage, and push:fns in particular
# runs stale for long stretches by design without implying SWIM is unavailable.
_SWIM_FEED_KEYS = ("push:fdps", "push:tbfm", "push:tfms", "push:stdds", "push:itws")
SWIM_STALE_SECONDS = 900  # 15 min; SWIM push feeds normally land every <60s


def swim_is_live(stale_seconds: int = SWIM_STALE_SECONDS) -> bool:
    """True if ANY SWIM push feed is fresh.

    Deliberately ANY, not ALL: the bar for declaring SWIM dead -- and thereby
    promoting a local receiver to authority -- must be high. A single surviving
    SWIM feed means the network path works and local promotion is not
    warranted.

    Fails CLOSED: if feed_state cannot be read, returns True (SWIM assumed
    alive), which keeps local receivers UNpromoted. An unreadable health table
    must never be the thing that grants authority."""
    import time as _t
    try:
        with conn() as c:
            # Placeholders built by concatenation, NOT '%' formatting: the
            # db_backend import-time guard rejects '%'-formatted SQL outright,
            # since '%' is also the postgres shim's own placeholder syntax.
            # _SWIM_FEED_KEYS is a module-level literal tuple, so the only
            # thing interpolated here is a fixed run of '?' -- no caller input
            # reaches the string.
            placeholders = ",".join(["?"] * len(_SWIM_FEED_KEYS))
            rows = c.execute(
                "SELECT feed_name, fetched_at FROM feed_state WHERE feed_name IN ("
                + placeholders + ")", _SWIM_FEED_KEYS
            ).fetchall()
        now = _t.time()
        for r in rows:
            ts = r["fetched_at"]
            if ts is None:
                continue
            if (now - float(ts)) <= stale_seconds:
                return True
        return bool(not rows)  # no rows at all -> cannot judge -> assume alive
    except Exception as e:
        log.debug("swim_is_live: feed_state unreadable (%s) -- assuming SWIM alive", e)
        return True


def _oooi_authority_check(phase: str, source: str, lock: dict) -> tuple[bool, str]:
    """Decide whether `source` may assert `phase`. Returns (allowed, note).

    The note is persisted to oooi_authority_note on both accept and reject, so
    a false positive is diagnosable afterwards instead of needing the aircraft
    to still be airborne to catch it -- which is the only reason tonight's two
    were caught at all."""
    if phase not in _OOOI_ASSERTIVE_PHASES:
        return True, f"ungated phase={phase} src={source}"

    # FIDS is never an OOOI authority (operator directive 2026-09-27): it is a
    # gate/baggage enrichment source only. Belt-and-suspenders -- the sole
    # caller that ever passed source="fids" (poller._check_flight_fids) has had
    # its phase-promotion removed; deny here too so no future caller can
    # reintroduce the false-early-landing path an airport display created.
    # 2026-10-18: any source NAME containing "fids" (was: exactly "fids"), so a
    # renamed or prefixed FIDS source ("swim_fids", "mwaa_fids") cannot slip past.
    if "fids" in (source or "").lower():
        return False, f"DENY {source}: FIDS is enrichment-only, never OOOI-authoritative (phase={phase})"

    # ADS-B is never the authority for ON or IN (operator directive
    # 2026-10-05, JZA825: the aircraft was still at 8,650 ft when the airline
    # reported ON; landing is called by ACARS, the surface feed (SMES) or
    # TFMS, never by a transponder track). Aggregator and local receivers alike.
    if phase in ("on", "in") and source in _OOOI_ADSB_SOURCES:
        return False, f"DENY {source}: ADS-B may never assert '{phase}'"

    # SWIM always beats airline-posted times for live watches (operator
    # directive 2026-10-05, JZA825: airline posted ON 01:34Z / IN 01:40Z with
    # the aircraft still at 8,650 ft; SMES saw it on the runway 01:45Z).
    # Where the SWIM surface feed observes a milestone -- departures from and
    # arrivals at an SMES airport -- the airline's own times never assert it;
    # elsewhere there is no SWIM observation to defer to and they still count.
    if source == "tfms_airline":
        apt = lock.get("origin") if phase in ("out", "off") else lock.get("destination")
        if _smes_covers(apt):
            return False, (f"DENY tfms_airline: '{phase}' at {apt} is observed by SWIM surface "
                           f"(SMES); airline-posted times never beat it")

    tier = _OOOI_SOURCE_TIER.get(source, 0)

    # Inference may never assert. No outage, no lock state, nothing unlocks it.
    if tier <= 0:
        return False, f"DENY {source}: inference may never assert '{phase}'"

    # Local receivers: both preconditions, or nothing.
    if source in _OOOI_LOCAL_SOURCES:
        if swim_is_live():
            return False, f"DENY {source}: local receiver, SWIM still live"
        if not lock.get("oooi_local_track_at"):
            return False, (f"DENY {source}: SWIM down but no prior local track "
                           f"on this entry")
        if lock.get("oooi_local_track_source") != source:
            return False, (f"DENY {source}: prior local track was "
                           f"{lock.get('oooi_local_track_source')}, not this receiver")
        return True, f"ALLOW {source}: SWIM down + prior local track (escape hatch)"

    # Lock holder check. A source below the established lock tier cannot
    # assert while the lock holder is still alive.
    held_tier = lock.get("oooi_lock_tier")
    held_src = lock.get("oooi_lock_source")
    if held_tier is not None and tier < held_tier:
        if held_tier >= 40 and swim_is_live():
            return False, (f"DENY {source} (tier {tier}): lock held by {held_src} "
                           f"(tier {held_tier}), SWIM live")
        if held_tier < 40:
            return False, (f"DENY {source} (tier {tier}): outranked by lock holder "
                           f"{held_src} (tier {held_tier})")
        return True, (f"ALLOW {source} (tier {tier}): lock holder {held_src} "
                      f"unavailable (SWIM down)")

    return True, f"ALLOW {source} (tier {tier}) phase={phase}"
# 2026-08-31: "fids" added, ranked BELOW adsb (the previous floor) -- MWAA's
# airport display, not a sensor or the aircraft's own report, and already
# known unreliable on exact timing (2026-07-27 UAL2670 incident: FIDS said
# "Landed" 15 min before the aircraft was actually at the gate). Only ever
# reaches update_watchlist_oooi_phase_authoritative() at all via
# poller.main._check_flight_fids()'s own ACARS check-and-balance (accepted
# unless ACARS actively disagrees) -- this ranking is the second line of
# defense: any higher-confidence source's own claim on the same phase
# always wins over a same-phase fids "re-confirmation". Exists to fill a
# real gap, not to compete with better sources: a flight with no ADS-B/FDPS
# ground contact and no ACARS coverage for its terminal phase would
# otherwise sit at oooi_phase=None forever even after FIDS-confirmed
# landing (confirmed live, UAL347, 2026-08-31).
# 2026-08-30: "smes" added (STDDS SurfaceMovementEventMessage, ASDE-X
# ground-radar-observed spotout/off/on/spotin events -- see
# ingest/parsers/smes_parser.py's check_smes_watchlist_oooi()). Ranked
# above "tfms" (airline-reported OOOI times) and below "acars" (direct
# from the aircraft's own systems): SMES is an independent FAA sensor
# observation of the actual physical event, not a self-report from an
# interested party, but it's still third-party surveillance rather than
# the aircraft transmitting its own state. Note this ranking mostly only
# matters for same-phase re-confirmation bookkeeping (which source's
# timestamp/label wins) -- update_watchlist_oooi_phase_authoritative()
# always accepts a genuine FORWARD phase move regardless of source
# priority, which is what actually delivers SMES's real value (it tends
# to observe OUT/OFF/ON/IN minutes before TFMS's airline report catches
# up).
_OOOI_PHASE_ORDER = ["pre_departure", "out", "off", "on", "in"]
_OOOI_ADSB_SOURCES = frozenset({"adsb", "local_adsb", "dump1090"})
_SMES_AIRPORTS = frozenset({"KDCA", "KIAD", "KBWI"})     # mirrors ingest/parsers/smes_parser.SMES_AIRPORTS
_SMES_SEEN: dict = {"at": 0.0, "set": frozenset()}


def _smes_seen_airports() -> frozenset:
    """Airports with an ASDE-X surface event in the last 2 days (surface_movement_events), cached an hour; empty on
    an error."""
    if time.time() - _SMES_SEEN["at"] < 3600:
        return _SMES_SEEN["set"]
    got: set[str] = set()
    try:
        with conn() as c:
            for r in c.execute("SELECT DISTINCT airport FROM surface_movement_events WHERE last_seen > ?",
                               (_iso_cutoff(2),)).fetchall():
                a = str(dict(r).get("airport") or "").upper()
                if a:
                    got.add(a)
    except Exception as e:   # noqa: BLE001
        log.debug("smes coverage read failed (%s)", type(e).__name__)
    _SMES_SEEN.update(at=time.time(), set=frozenset(got))
    return _SMES_SEEN["set"]


def _smes_covers(airport: str | None) -> bool:
    """True where the SWIM surface feed observes this airport's milestones. 2026-12-24 (operator: nationwide parsers):
    the tier 1 airports, plus a tier 2-3 airport (common.airport_priority) where ASDE-X surface events were seen in
    the last 2 days. A tier 2-3 airport without ASDE-X (an international or small one) is NOT covered: there the
    airline's own times still count, since no SWIM surface observation exists to defer to."""
    a = (airport or "").strip().upper()
    if not a:
        return False
    if a in _SMES_AIRPORTS or ("K" + a) in _SMES_AIRPORTS:
        return True
    try:
        from common import airport_priority as ap
        if not ap.in_priority(a):
            return False
        return bool(ap.forms([a]) & _smes_seen_airports())
    except Exception:   # noqa: BLE001
        return False


def init_db_v40() -> None:
    """Apply v40 schema -- oooi_source (provenance for oooi_phase, mirrors
    v39's hex_source) and dedicated TBFM status columns (mirrors v23's
    last_fdps_status/last_fids_status -- same reasoning: a shared field
    across source types causes false "changed" re-fires, see v23's own
    history).

    2026-08-28 (operator directive, following directly from the hex-
    corroboration guardrail above): "let's wire in those flight OOOOI
    times from TFMS as well [into the live watchlist -- see
    common.db.upsert_flight_ooooi()'s docstring/CLAUDE.md for the finding
    that this data existed but was never read back into a watchlist
    entry's live state]. Given the lack of any others, let TBFM also be in
    the authority chain." See update_watchlist_oooi_phase_authoritative()
    (wired into ingest/parsers/tfms_parser.py's _handle_flight_times, which
    already had the real airlineOutTime/airlineOffTime/airlineOnTime/
    airlineInTime data and was only ever persisting it to the separate,
    never-read-back flight_ooooi_times table) and
    update_watchlist_tbfm_status() (wired into
    ingest/parsers/tbfm_parser.py, which previously had ZERO connection to
    individual watchlist entries at all -- only fired aggregate
    nationwide congestion alerts, never a per-flight one)."""
    with conn() as c:
        for stmt in SCHEMA_V40.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


# Train phase ordering -- monotonic, same discipline as _OOOI_SOURCE_PRIORITY's
# forward-only rule. See docs/TRAIN_PARITY_DESIGN_2026-09-23.md sec2.
_TRAIN_PHASE_ORDER = {"scheduled": 0, "departed": 1, "approaching": 2, "arrived": 3}


def update_train_phase(entry_id: str, phase: str, source: str,
                       live_eta: str | None = None,
                       arrival_delay_min: int | None = None) -> bool:
    """Advance a train watchlist entry's phase, and refresh its live ETA.

    MONOTONIC, mirroring OOOI: phase only moves forward through
    scheduled -> departed -> approaching -> arrived. A poll that arrives
    late and still reports 'Enroute' must not pull a train back out of
    'arrived'. Returns True if the phase advanced, False if it was
    regressive or unchanged.

    The ETA and delay are refreshed REGARDLESS of whether the phase moved --
    an arriving train's estimate keeps changing long after its phase stops
    doing so, and that estimate is the operationally useful number. This is
    the half that was entirely missing before 2026-09-23: scheduled_arrival
    was written once at add time and the live estimate was read from the
    feed, compared, and thrown away on every sweep.

    scheduled_arrival is never touched here. Schedule and estimate are
    different facts; overwriting one with the other destroys the ability to
    state a delay at all."""
    if phase not in _TRAIN_PHASE_ORDER:
        return False
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        row = c.execute(
            "SELECT train_phase FROM watchlist_entries WHERE id=?", (entry_id,)
        ).fetchone()
        if row is None:
            return False
        current = row["train_phase"]
        advanced = (current is None
                    or _TRAIN_PHASE_ORDER.get(phase, -1)
                    > _TRAIN_PHASE_ORDER.get(current, -1))

        if advanced:
            c.execute(
                "UPDATE watchlist_entries SET train_phase=?, train_phase_updated_at=?, "
                "train_phase_source=?, live_eta=COALESCE(?, live_eta), "
                "live_eta_updated_at=?, arrival_delay_min=COALESCE(?, arrival_delay_min) "
                "WHERE id=?",
                (phase, now, source, live_eta, now, arrival_delay_min, entry_id))
        else:
            # Phase unchanged or regressive -- still refresh the estimate.
            c.execute(
                "UPDATE watchlist_entries SET live_eta=COALESCE(?, live_eta), "
                "live_eta_updated_at=?, arrival_delay_min=COALESCE(?, arrival_delay_min) "
                "WHERE id=?",
                (live_eta, now, arrival_delay_min, entry_id))
        return advanced


def update_watchlist_oooi_phase_authoritative(entry_id: str, phase: str, source: str,
                                              updated_at: str) -> bool:
    """Authority-gated variant of update_watchlist_oooi_phase() -- OOOI
    only ever moves FORWARD (pre_departure -> out -> off -> on -> in,
    never backward regardless of source), and a same-phase update from a
    LOWER-authority source than whatever already recorded that phase is
    rejected (see _OOOI_SOURCE_PRIORITY's docstring). Returns True if the
    update was applied, False if rejected (stale/regressive, or
    outranked) -- callers can use this to decide whether to also fire a
    notification.

    This is deliberately a narrow, safe slice of the full "immutable
    authority" framework discussed 2026-08-27/28 (see CLAUDE.md and memory
    watchlist-standards for why the FULL framework -- per-fact staleness
    rules, cross-source conflict resolution, FIDS-not-authoritative-for-
    landed style exceptions -- is real design work, not this function).
    This only handles the one case that was concretely actionable tonight:
    TFMS's real airline-reported OOOI times were being computed and
    discarded (written to flight_ooooi_times, never read back) instead of
    updating the entry callers actually see."""
    if phase not in _OOOI_PHASE_ORDER:
        return False
    new_idx = _OOOI_PHASE_ORDER.index(phase)
    with conn() as c:
        row = c.execute(
            "SELECT oooi_phase, oooi_source FROM watchlist_entries WHERE id=?", (entry_id,)
        ).fetchone()
        if row is None:
            return False
        current_phase, current_source = row["oooi_phase"], row["oooi_source"]
        cur_idx = _OOOI_PHASE_ORDER.index(current_phase) if current_phase in _OOOI_PHASE_ORDER else -1
        if new_idx < cur_idx:
            return False  # never regress, regardless of source
        if new_idx == cur_idx and current_source:
            if _OOOI_SOURCE_PRIORITY.get(source, 0) < _OOOI_SOURCE_PRIORITY.get(current_source, 0):
                return False  # a lower-authority source can't "re-confirm" over a higher one

        # ── 0065 authority lock (2026-09-23) ─────────────────────────────
        # Applies to ASSERTIVE phases only. out/pre_departure are cheap to be
        # wrong about; off/on/in drive sweeps and notifications, and both of
        # tonight's false landings were an unentitled source asserting one.
        lock_row = c.execute(
            "SELECT oooi_lock_source, oooi_lock_tier, oooi_local_track_at,"
            " oooi_local_track_source, origin, destination FROM watchlist_entries WHERE id=?",
            (entry_id,),
        ).fetchone()
        lock = dict(lock_row) if lock_row else {}
        ok, note = _oooi_authority_check(phase, source, lock)
        if not ok:
            c.execute("UPDATE watchlist_entries SET oooi_authority_note=? WHERE id=?",
                      (note, entry_id))
            log.info("oooi authority REJECTED %s=%s from %s -- %s",
                     entry_id, phase, source, note)
            return False

        c.execute(
            "UPDATE watchlist_entries SET oooi_phase=?, oooi_phase_updated_at=?, oooi_source=?,"
            " oooi_authority_note=? WHERE id=?",
            (phase, updated_at, source, note, entry_id),
        )
        # Establish the lock on the first assertive write; a strictly HIGHER
        # tier may take it over. A lower tier never can -- that is the point
        # of recording it at all.
        if phase in _OOOI_ASSERTIVE_PHASES:
            new_tier = _OOOI_SOURCE_TIER.get(source, 0)
            held = lock.get("oooi_lock_tier")
            if held is None or new_tier > held:
                c.execute(
                    "UPDATE watchlist_entries SET oooi_lock_source=?, oooi_lock_tier=?,"
                    " oooi_lock_at=? WHERE id=?", (source, new_tier, updated_at, entry_id))
        return True


def record_oooi_local_track(entry_id: str, source: str, seen_at: str) -> None:
    """Record that a LOCAL receiver held a real track on this entry.

    Precondition (b) of the 2026-09-23 authority rule: a local receiver is
    only promotable during a SWIM outage if it ALREADY had this aircraft.
    Without this, "SWIM is down" alone would let a receiver that has never
    seen the aircraft declare it landed -- the UA2408 failure with extra
    steps. Call from the local ingest path on a CONFIRMED TRACK, never on a
    phase assertion; they are different claims and conflating them reopens
    the hole this closes."""
    if source not in _OOOI_LOCAL_SOURCES:
        return
    with conn() as c:
        c.execute(
            "UPDATE watchlist_entries SET oooi_local_track_at=?, oooi_local_track_source=?"
            " WHERE id=?", (seen_at, source, entry_id))


def update_watchlist_tbfm_status(entry_id: str, status: str, updated_at: str) -> None:
    """Persist TBFM arrival-sequencing state for entry_id -- own dedicated
    column, same reasoning as update_watchlist_fdps_status()/
    update_watchlist_fids_status() (SCHEMA_V23): a shared field across
    source types causes false "changed" re-fires when an unrelated check
    type writes to it in between. TBFM covers DC-area (DCA/IAD/BWI)
    arrivals only -- see ingest/parsers/tbfm_parser.py's module docstring
    -- so this is NULL for the large majority of entries (departures, or
    arrivals anywhere else), same normal-not-an-error shape as
    last_fids_status."""
    with conn() as c:
        c.execute(
            "UPDATE watchlist_entries SET last_tbfm_status=?, last_tbfm_updated_at=? WHERE id=?",
            (status, updated_at, entry_id),
        )


# ── UAS (drone) phase -- SCHEMA_V43, 2026-08-30 night pass ───────────────────
#
# Operator design decision, implemented exactly as specified: a Part 107
# UAS (`entry_type="drone"`, added to shared/watchlist.py the same pass)
# does NOT use the 5-phase pre_departure->out->off->on->in machine above --
# a gate-pushback ("out") phase has no physical referent for a drone. The
# vocabulary collapses to exactly two phases: "launched" / "landed".
#
# PATTERN CHOICE (the two candidates were a parallel _OOOI_PHASE_ORDER
# scoped to entry_type=="drone" inside update_watchlist_oooi_phase_
# authoritative(), or a dedicated status column a la
# update_watchlist_tbfm_status()): the DEDICATED-COLUMN pattern wins,
# for the same reason TBFM got one on 2026-08-28 -- the literal event
# vocabulary doesn't fit the shared enum, and forcing it in would make
# the authority machine entry_type-aware (a schema lookup per call on the
# hottest OOOI path, plus two phase-order lists to keep coherent inside
# forward-only index math that hard rules say must not change for
# flight/train/vessel). A drone also BREAKS the machine's core invariant
# outright: OOOI only ever moves forward because a flight leg ends at
# "in", but a UAS cycles launched->landed->launched many times per
# battery day, so "never regress" is semantically wrong for it -- not
# just awkward. Separate columns keep the invariant true where it's true
# and absent where it's false. AAM/eVTOL air-taxi operations are
# explicitly NOT this: if those ever become live-tracked entries the
# operator wants them on the FULL 5-phase machine (leaving a charging
# pad/staging dock is a real pushback-equivalent) -- as of this pass AAM
# exists only as the weekly OSINT text watch in common/aam_watch.py
# (no watchlist entry type, no OOOI tie-in), so nothing there is touched.

SCHEMA_V43 = """
ALTER TABLE watchlist_entries ADD COLUMN uas_phase TEXT;
ALTER TABLE watchlist_entries ADD COLUMN uas_phase_updated_at TEXT;
ALTER TABLE watchlist_entries ADD COLUMN uas_phase_source TEXT;
"""

# The full two-word vocabulary. No order list on purpose -- launched and
# landed alternate freely (multiple sorties per day), unlike
# _OOOI_PHASE_ORDER's strictly forward leg.
_UAS_PHASES = ("launched", "landed")


def init_db_v43() -> None:
    """Apply v43 schema -- uas_phase/uas_phase_updated_at/uas_phase_source
    on watchlist_entries, the collapsed two-phase (launched/landed) status
    for entry_type="drone". v41/v42 live in common/db_swim.py (SWIM-audit
    tables); this continues the shared number line from there. See the
    SCHEMA_V43 comment block above for the full pattern-choice rationale."""
    with conn() as c:
        for stmt in SCHEMA_V43.strip().split(";"):
            stmt = stmt.strip()
            if not stmt:
                continue
            try:
                c.execute(stmt)
            except sqlite3.OperationalError as e:
                if "duplicate column" not in str(e).lower():
                    raise


# 2026-09-04 (operator directive): stdds_rvr and metar_snapshot were both
# pure upsert-by-key tables with NO history counterpart at all -- unlike
# stdds_safety_status, which got stdds_safety_status_history back in v30
# for exactly this reason. Confirmed live: stdds_rvr held only 16 rows
# total (one per airport+runway, current snapshot), not because RVR
# reporting "just started," but because nothing ever wrote a history row
# -- upsert_stdds_rvr() only ever overwrote the current-state table.
# Needed for two things: (1) correlating visibility trend against the
# stdds_safety bitmask reverse-engineering effort (SCHEMA_V30's stated
# purpose), (2) using METAR wind direction over time to infer which
# runway configuration was active when, which needs actual history to
# correlate against -- a single current snapshot can't answer "what was
# the wind doing three days ago." wind_dir_deg is a NEW stored column
# (metar_snapshot never persisted it -- poller.fetchers.metar.
# parse_wind_dir() existed but was only ever called transiently by the
# pusher's wind-change detection, never written to any table).
SCHEMA_V44 = """
CREATE TABLE IF NOT EXISTS stdds_rvr_history (
    id                        INTEGER PRIMARY KEY AUTOINCREMENT,
    airport                   TEXT NOT NULL,
    runway                    TEXT NOT NULL,
    touchdown_rvr_ft          INTEGER,
    touchdown_trend           TEXT,
    midpoint_rvr_ft           INTEGER,
    midpoint_trend            TEXT,
    rollout_rvr_ft            INTEGER,
    rollout_trend             TEXT,
    edge_light_setting        TEXT,
    centerline_light_setting  TEXT,
    recorded_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stdds_rvr_history_airport_runway_time
    ON stdds_rvr_history(airport, runway, recorded_at);

CREATE TABLE IF NOT EXISTS metar_history (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    station         TEXT NOT NULL,
    raw_metar       TEXT NOT NULL,
    ceiling_ft      INTEGER,
    visibility_sm   REAL,
    wind_kt         INTEGER,
    wind_dir_deg    INTEGER,
    precip_code     TEXT,
    obs_time        REAL,
    recorded_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metar_history_station_time
    ON metar_history(station, recorded_at);
"""


def init_db_v44() -> None:
    """Apply v44 schema -- stdds_rvr_history + metar_history (both were
    upsert-only with no history before this). See SCHEMA_V44 comment
    above for why."""
    with conn() as c:
        c.executescript(SCHEMA_V44)


def insert_metar_history(station: str, raw_metar: str, ceiling_ft: int | None,
                         visibility_sm: float | None, wind_kt: int | None,
                         wind_dir_deg: int | None, precip_code: str | None,
                         obs_time: float | None) -> None:
    """Append one METAR observation. Unlike upsert_metar() (current
    snapshot, overwritten every fetch), this is logged unconditionally on
    every successful fetch (every 300s per FETCH_SCHEDULE) -- METARs are
    themselves periodic observations, not a continuously-varying signal
    like RVR, so "log every fetch" is the natural granularity rather than
    change-detection."""
    with conn() as c:
        c.execute("""
            INSERT INTO metar_history
                (station, raw_metar, ceiling_ft, visibility_sm, wind_kt,
                 wind_dir_deg, precip_code, obs_time, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, unixepoch())
        """, (station, raw_metar, ceiling_ft, visibility_sm, wind_kt,
              wind_dir_deg, precip_code, obs_time))


def update_watchlist_uas_phase(entry_id: str, phase: str, source: str,
                               updated_at: str) -> bool:
    """Persist a UAS launched/landed observation for a drone watchlist
    entry -- the entry_type="drone" counterpart of the 5-phase
    update_watchlist_oooi_phase_authoritative(), deliberately NOT routed
    through it (see the SCHEMA_V43 comment block). Semantics:

    - phase must be in _UAS_PHASES; anything else is rejected (False).
    - launched <-> landed transitions are always accepted in EITHER
      direction (a relaunch is a new sortie, not a regression).
    - a SAME-phase re-report is rejected (False) so callers can use the
      return value as their "actually changed -> maybe alert" gate, the
      same contract shape the OOOI function gives its callers. No source
      -priority table yet -- with exactly one live source class (a local
      Remote ID receiver via utm_watcher; no USS API credential exists),
      an authority chain would be speculation. Add one when a second
      real source does -- the column layout (source stored per update)
      already supports it.

    Returns True if the row changed, False otherwise. Nothing calls this
    yet in production -- it is the landing point for drone-phase ingest
    once real Remote ID data exists (utm_watcher currently alerts only,
    matching ais_watcher's interim posture)."""
    if phase not in _UAS_PHASES:
        return False
    with conn() as c:
        row = c.execute(
            "SELECT entry_type, uas_phase FROM watchlist_entries WHERE id=?",
            (entry_id,),
        ).fetchone()
        if row is None:
            return False
        if row["entry_type"] != "drone":
            # flight/train/vessel entries keep the shared OOOI machine
            # untouched -- this function is drone-only by contract.
            return False
        if row["uas_phase"] == phase:
            return False
        c.execute(
            "UPDATE watchlist_entries SET uas_phase=?, uas_phase_updated_at=?, "
            "uas_phase_source=? WHERE id=?",
            (phase, updated_at, source, entry_id),
        )
        return True


def create_session_grant(command_pattern: str, granted_by: str,
                          reasoning: str = "", scope: str = "session",
                          ttl_seconds: float = 14400.0) -> dict:
    """Human-issued only -- see scripts/grant-agent-session.sh, the one
    intended caller. Nothing agent-side can call this to grant itself
    anything; it can only check for/consume an existing grant (see
    get_active_session_grant). Default TTL 4 hours -- deliberately bounded,
    never open-ended; pass a smaller ttl_seconds for a shorter task-scoped
    grant. scope is informational ("session" | "task" | anything else the
    caller wants to record) -- expiry is what's actually enforced, not the
    label."""
    import uuid
    grant_id = str(uuid.uuid4())
    now = time.time()
    expires_at = now + ttl_seconds
    with conn() as c:
        c.execute("""
            INSERT INTO session_grants
                (id, command_pattern, granted_by, reasoning, scope, granted_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (grant_id, command_pattern, granted_by, reasoning, scope, now, expires_at))
    audit("session_grant_created", "admin", None, None, {
        "grant_id": grant_id, "command_pattern": command_pattern,
        "granted_by": granted_by, "reasoning": reasoning,
        "scope": scope, "ttl_seconds": ttl_seconds, "expires_at": expires_at,
    })
    return {"id": grant_id, "command_pattern": command_pattern,
            "expires_at": expires_at, "scope": scope}


def get_active_session_grant(command_pattern: str) -> dict | None:
    """Most recent non-revoked, non-expired grant for this exact pattern,
    or None. Callers (e.g. scripts/agent-sign-manifest.sh) MUST still
    db.audit() every individual use even when a grant is active -- this
    function only answers "is friction waived right now", it is not itself
    the audit record."""
    now = time.time()
    with conn() as c:
        row = c.execute("""
            SELECT * FROM session_grants
            WHERE command_pattern = ? AND expires_at > ? AND revoked_at IS NULL
            ORDER BY granted_at DESC LIMIT 1
        """, (command_pattern, now)).fetchone()
        return dict(row) if row else None


def revoke_session_grant(grant_id: str, revoked_by: str) -> bool:
    """Explicit early revoke -- a human can end a grant before its natural
    expiry. Returns False if the grant doesn't exist or was already
    revoked/expired (idempotent, not an error)."""
    now = time.time()
    with conn() as c:
        cur = c.execute(
            "UPDATE session_grants SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, grant_id),
        )
        if cur.rowcount == 0:
            return False
    audit("session_grant_revoked", "admin", None, None,
          {"grant_id": grant_id, "revoked_by": revoked_by})
    return True


def upsert_flight_ooooi(gufi: str, callsign: str | None = None,
                         origin: str | None = None, destination: str | None = None,
                         airline_out_time: str | None = None,
                         airline_off_time: str | None = None,
                         airline_on_time: str | None = None,
                         airline_in_time: str | None = None,
                         original_departure: str | None = None,
                         original_arrival: str | None = None,
                         flight_status: str | None = None,
                         tfms_eta: str | None = None,
                         tfms_eta_type: str | None = None) -> None:
    """Upsert one flight's OOOI/scheduled-time record, keyed by GUFI.

    tfms_eta / tfms_eta_type (2026-10-20, pg_schema/0083): TFMS's own arrival
    estimate, the TFMS tier of common.watch_eta. Written by a separate
    statement in its own transaction so a database without 0083 loses only
    the estimate (the caller logs the error), never the OOOI row.
    Only overwrites a column when the caller actually supplies a non-None
    value for it (COALESCE against the existing row) -- TFMS sends this
    data across several distinct message types over a flight's lifecycle
    (FlightModify/FlightTimes, departureInformation, arrivalInformation),
    each carrying a different subset of the OOOI/original-time fields, so
    a later message must not blank out an earlier one's data."""
    airline, flight_num = None, None
    if callsign:
        import re
        m = re.match(r"^([A-Za-z]+)(\d+[A-Za-z]?)$", callsign.strip())
        if m:
            airline, flight_num = m.group(1).upper(), m.group(2)
    with conn() as c:
        c.execute("""
            INSERT INTO flight_ooooi_times
                (gufi, callsign, airline, flight_num, origin, destination,
                 airline_out_time, airline_off_time, airline_on_time, airline_in_time,
                 original_departure, original_arrival, flight_status, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch())
            -- 2026-09-22: every RHS column below is table-qualified. A bare
            -- `callsign` in an ON CONFLICT DO UPDATE is ambiguous to Postgres
            -- (target row vs EXCLUDED) and the whole statement fails at parse
            -- time with: column reference "callsign" is ambiguous. Identical
            -- bug class to the record_feed_bytes() fix in ecfb88a (2026-09-19).
            --
            -- This stayed invisible for weeks because its only caller,
            -- tfms_parser._handle_flight_times(), sat below a watchlist
            -- early-return, so the statement almost never executed. Removing
            -- that gate on 2026-09-22 surfaced it instantly: 1,261 failures in
            -- the first 7 minutes, every one logged and swallowed as non-fatal.
            -- Two independent faults were hiding each other -- the gate meant
            -- the Postgres bug never fired, and the swallowed error meant the
            -- gate's effect looked like "the feed just has no data".
            ON CONFLICT(gufi) DO UPDATE SET
                callsign           = COALESCE(excluded.callsign, flight_ooooi_times.callsign),
                airline            = COALESCE(excluded.airline, flight_ooooi_times.airline),
                flight_num         = COALESCE(excluded.flight_num, flight_ooooi_times.flight_num),
                origin             = COALESCE(excluded.origin, flight_ooooi_times.origin),
                destination        = COALESCE(excluded.destination, flight_ooooi_times.destination),
                airline_out_time   = COALESCE(excluded.airline_out_time, flight_ooooi_times.airline_out_time),
                airline_off_time   = COALESCE(excluded.airline_off_time, flight_ooooi_times.airline_off_time),
                airline_on_time    = COALESCE(excluded.airline_on_time, flight_ooooi_times.airline_on_time),
                airline_in_time    = COALESCE(excluded.airline_in_time, flight_ooooi_times.airline_in_time),
                original_departure = COALESCE(excluded.original_departure, flight_ooooi_times.original_departure),
                original_arrival   = COALESCE(excluded.original_arrival, flight_ooooi_times.original_arrival),
                flight_status      = COALESCE(excluded.flight_status, flight_ooooi_times.flight_status),
                updated_at         = unixepoch()
        """, (gufi, callsign, airline, flight_num, origin, destination,
              airline_out_time, airline_off_time, airline_on_time, airline_in_time,
              original_departure, original_arrival, flight_status))
    if tfms_eta:
        with conn() as c:
            c.execute("UPDATE flight_ooooi_times SET tfms_eta=?, tfms_eta_type=?, tfms_eta_at=? "
                      "WHERE gufi=?", (tfms_eta, (tfms_eta_type or "").upper() or None,
                                       time.time(), gufi))


def get_tfms_eta(callsign: str, destination: str | None = None) -> dict | None:
    """Freshest TFMS arrival estimate for a callsign (and destination when
    given), from flight_ooooi_times (pg_schema/0083). Returns the row's
    tfms_eta, tfms_eta_type, tfms_eta_at, destination, gufi -- or None."""
    if not callsign:
        return None
    sql = ("SELECT gufi, destination, tfms_eta, tfms_eta_type, tfms_eta_at FROM flight_ooooi_times "
           "WHERE callsign=? AND tfms_eta IS NOT NULL")
    args: list = [callsign.strip().upper()]
    if destination:
        sql += " AND (destination=? OR destination=?)"
        d = destination.strip().upper()
        args += [d, d[1:] if len(d) == 4 and d.startswith("K") else "K" + d]
    sql += " ORDER BY tfms_eta_at DESC LIMIT 1"
    with conn() as c:
        r = c.execute(sql, tuple(args)).fetchone()
    return dict(r) if r else None


def get_recent_flight_ooooi(callsign: str, max_age_hours: float = 18.0) -> dict | None:
    """Latest TFMS airline OOOI row for an operating callsign (e.g. JZA825)
    updated within max_age_hours, or None. Uses idx_flight_ooooi_times_num.
    2026-10-05: lets a watch added mid-flight learn the airline-reported
    OUT/OFF it missed (shared.watchlist.seed_departure_phase_from_tfms)."""
    import re
    cs = (callsign or "").strip().upper()
    m = re.match(r"^([A-Za-z]+)(\d+[A-Za-z]?)$", cs)
    cutoff = time.time() - max_age_hours * 3600
    with conn() as c:
        if m:
            r = c.execute(
                "SELECT * FROM flight_ooooi_times WHERE airline = ? AND flight_num = ? AND updated_at > ? "
                "ORDER BY updated_at DESC LIMIT 1",
                (m.group(1).upper(), m.group(2), cutoff)).fetchone()
        elif split_atc_callsign(cs):
            # 2026-10-20: an alphanumeric ATC callsign (UAE3MX) is stored with
            # airline/flight_num NULL (upsert_flight_ooooi's split needs digits last);
            # the callsign column has it (idx_flight_ooooi_times_callsign_updated).
            r = c.execute(
                "SELECT * FROM flight_ooooi_times WHERE callsign = ? AND updated_at > ? "
                "ORDER BY updated_at DESC LIMIT 1", (cs, cutoff)).fetchone()
        else:
            return None
    return dict(r) if r else None


def list_flight_numbers_with_ooooi_data(days: int = 14) -> list[tuple[str, str]]:
    """Distinct (airline, flight_num) pairs with at least one
    flight_ooooi_times row in the last `days` -- the "known universe" for
    get_flight_ontime_history(), e.g. for a periodic digest to iterate over
    without needing its own separate list of flight numbers to check."""
    cutoff = time.time() - days * 86400
    with conn() as c:
        rows = c.execute("""
            SELECT DISTINCT airline, flight_num FROM flight_ooooi_times
            WHERE airline IS NOT NULL AND flight_num IS NOT NULL AND updated_at >= ?
        """, (cutoff,)).fetchall()
    return [(r["airline"], r["flight_num"]) for r in rows]


def get_flight_ontime_history(airline: str, flight_num: str, days: int = 14,
                               drift_minutes_flag: int = 10) -> dict:
    """Real (not proxied) on-time departure/arrival history for a flight
    number, computed from actual airline-reported OOOI times vs. TFMS's
    originalDeparture/originalArrival -- both genuinely present in the same
    flight_ooooi_times row (see upsert_flight_ooooi). A record only counts
    toward departure stats if it has BOTH airline_out_time and
    original_departure (same for arrival/airline_in_time/original_arrival)
    -- partial records are excluded rather than guessed at.

    Also flags delay DRIFT (2026-08-20 follow-on) -- mean delay across the
    oldest third of samples vs. the newest third, same mechanism as
    analyze_train_patterns()'s schedule_drift_flags (mirrored deliberately
    for consistency, not reinvented), flagged when the shift exceeds
    drift_minutes_flag. This is a genuinely different question from the
    on-time rate above: a flight can hold a steady 90% on-time rate while
    still drifting (e.g. consistently 5 min late three weeks ago, now
    consistently 18 min late -- rate barely moves, trend is real). Same
    honest caveat as the train version: this is a real mechanism
    compounding a genuine baseline from 2026-08-20 forward, not a
    multi-week lookback on day one -- needs at least 3 samples split into
    thirds (i.e. practically, several days/weeks of the flight number
    actually being watchlisted) before a drift value is meaningful, so
    "drift": None with too few samples is expected, not a bug.

    Returns {"sample_days": int, "departure": {...} | None, "arrival": {...} | None}.
    Each present stat dict has count, on_time_count (<=15 min late),
    on_time_rate, avg_delay_minutes, records (list of {date,
    delay_minutes}), and drift: {shift_minutes, old_avg_delay_minutes,
    new_avg_delay_minutes, flagged} | None (None when fewer than 3 records).
    "insufficient_data": True is set at the top level when sample_days is 0
    -- this table only started being populated 2026-08-20, so a 0-sample
    result for any date range including days before that is expected, not
    a bug."""
    cutoff = time.time() - days * 86400
    with conn() as c:
        rows = c.execute("""
            SELECT gufi, airline_out_time, airline_in_time,
                   original_departure, original_arrival, updated_at
            FROM flight_ooooi_times
            WHERE airline = ? AND flight_num = ? AND updated_at >= ?
            ORDER BY updated_at ASC
        """, (airline.upper(), flight_num, cutoff)).fetchall()

    def _parse(ts: str | None) -> float | None:
        if not ts:
            return None
        try:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None

    dep_records, arr_records = [], []
    seen_days = set()
    for r in rows:
        seen_days.add(datetime.fromtimestamp(r["updated_at"], tz=timezone.utc).strftime("%Y-%m-%d"))
        actual_out = _parse(r["airline_out_time"])
        sched_out = _parse(r["original_departure"])
        if actual_out is not None and sched_out is not None:
            dep_records.append({
                "date": datetime.fromtimestamp(sched_out, tz=timezone.utc).strftime("%Y-%m-%d"),
                "delay_minutes": round((actual_out - sched_out) / 60.0, 1),
            })
        actual_in = _parse(r["airline_in_time"])
        sched_in = _parse(r["original_arrival"])
        if actual_in is not None and sched_in is not None:
            arr_records.append({
                "date": datetime.fromtimestamp(sched_in, tz=timezone.utc).strftime("%Y-%m-%d"),
                "delay_minutes": round((actual_in - sched_in) / 60.0, 1),
            })

    def _drift(delays: list[float]) -> dict | None:
        # Mirrors analyze_train_patterns()'s schedule_drift_flags exactly:
        # oldest-third average vs newest-third average. `delays` is already
        # chronological (records built from `rows`, itself ORDER BY
        # updated_at ASC above) -- do not re-sort here.
        if len(delays) < 3:
            return None
        third = max(1, len(delays) // 3)
        old_avg = sum(delays[:third]) / third
        new_avg = sum(delays[-third:]) / third
        shift = new_avg - old_avg
        return {
            "shift_minutes": round(shift, 1),
            "old_avg_delay_minutes": round(old_avg, 1),
            "new_avg_delay_minutes": round(new_avg, 1),
            "flagged": abs(shift) >= drift_minutes_flag,
        }

    def _stats(records: list[dict]) -> dict | None:
        if not records:
            return None
        delays = [r["delay_minutes"] for r in records]
        on_time = sum(1 for d in delays if d <= 15.0)
        return {
            "count": len(records),
            "on_time_count": on_time,
            "on_time_rate": round(on_time / len(records), 3),
            "avg_delay_minutes": round(sum(delays) / len(delays), 1),
            "drift": _drift(delays),
            "records": records,
        }

    return {
        "sample_days": len(seen_days),
        "insufficient_data": len(seen_days) == 0,
        "departure": _stats(dep_records),
        "arrival": _stats(arr_records),
    }


def insert_safety_status_history(airport: str, control: str | None,
                                  previous_bitmask: str | None,
                                  new_bitmask: str, changed_at: str) -> None:
    """Append one bitmask-change row. Caller (check_incursion_alert)
    already knows this is a real change and already scoped to
    STDDS_SAFETY_HISTORY_AIRPORTS -- this function does not re-check
    either, it just writes."""
    with conn() as c:
        c.execute("""
            INSERT INTO stdds_safety_status_history
                (airport, control, previous_bitmask, new_bitmask, changed_at)
            VALUES (?, ?, ?, ?, ?)
        """, (airport, control, previous_bitmask, new_bitmask, changed_at))


def get_safety_status_history(airport: str | None = None,
                               limit: int = 500) -> list[dict]:
    with conn() as c:
        if airport:
            rows = c.execute(
                "SELECT * FROM stdds_safety_status_history WHERE airport=? "
                "ORDER BY id DESC LIMIT ?", (airport, limit)
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM stdds_safety_status_history "
                "ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]


def upsert_safety_status(airport: str, control: str | None,
                          status_bitmask: str, last_seen: str) -> str | None:
    """Upsert the latest SafetyLogicHoldBar status for an airport. Returns
    the PREVIOUS status_bitmask value (None if this airport has never been
    seen before), so the caller can detect a change without a separate
    SELECT.

    2026-10-19 (lean-out L2, F9): the previous-row SELECT already happened, so
    an unchanged status (bitmask and control) whose last_seen is younger than
    HEARTBEAT_TOUCH_S is not rewritten (~42 rows re-sent ~100x/h each before).
    last_seen is ISO "%Y-%m-%dT%H:%M:%SZ" (smes_parser._now_iso), so the plain
    string comparison is exact. Reader: integrity check (1800 s)."""
    with conn() as c:
        row = c.execute(
            "SELECT status_bitmask, control, last_seen FROM stdds_safety_status WHERE airport=?",
            (airport,)
        ).fetchone()
        previous = row["status_bitmask"] if row else None
        if (row is not None and row["status_bitmask"] == status_bitmask
                and row["control"] == control and row["last_seen"]
                and row["last_seen"] >= _heartbeat_cutoff_iso()):
            return previous      # unchanged and touched within HEARTBEAT_TOUCH_S
        c.execute("""
            INSERT INTO stdds_safety_status (airport, control, status_bitmask, last_seen)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(airport) DO UPDATE SET
                control=excluded.control,
                status_bitmask=excluded.status_bitmask,
                last_seen=excluded.last_seen
        """, (airport, control, status_bitmask, last_seen))
    return previous


def get_safety_status(airport: str | None = None) -> list[dict]:
    with conn() as c:
        if airport:
            rows = c.execute(
                "SELECT * FROM stdds_safety_status WHERE airport=?", (airport,)
            ).fetchall()
        else:
            rows = c.execute("SELECT * FROM stdds_safety_status ORDER BY airport").fetchall()
        return [dict(r) for r in rows]


def upsert_surface_movement_event(track_id: str, airport: str, callsign: str | None,
                                   event: str | None, status: str | None,
                                   runway: str | None, latitude: float | None,
                                   longitude: float | None, altitude_ft: float | None,
                                   event_time: str | None, departure_airport: str | None,
                                   destination_airport: str | None, last_seen: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO surface_movement_events
                (track_id, airport, callsign, event, status, runway,
                 latitude, longitude, altitude_ft, event_time,
                 departure_airport, destination_airport, last_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(airport, track_id) DO UPDATE SET
                callsign=excluded.callsign,
                event=excluded.event,
                status=excluded.status,
                runway=excluded.runway,
                latitude=excluded.latitude,
                longitude=excluded.longitude,
                altitude_ft=excluded.altitude_ft,
                event_time=excluded.event_time,
                departure_airport=excluded.departure_airport,
                destination_airport=excluded.destination_airport,
                last_seen=excluded.last_seen
        """, (track_id, airport, callsign, event, status, runway,
              latitude, longitude, altitude_ft, event_time,
              departure_airport, destination_airport, last_seen))


# ── Append-only surface event log (2026-10-14, pg_schema/0075) ──────────────
# surface_movement_events keeps only a track's LATEST event, so a ramp exit is
# overwritten by the takeoff. The time-fidelity research needs both. DC
# airports and OOOI-relevant events only; one row per distinct event.
# 2026-12-24 (operator: nationwide parsers): tier 1 here; append_surface_event_log also logs every tier 2-3 airport
# (common.airport_priority, the active watches' airports included). A national airport's events stay in
# surface_movement_events (stored for every airport) but not in this 120-day research log.
SURFACE_EVENT_LOG_AIRPORTS = frozenset({"KDCA", "KIAD", "KBWI"})


def _surface_event_log_in_scope(airport: str | None) -> bool:
    if airport in SURFACE_EVENT_LOG_AIRPORTS:
        return True
    try:
        from common import airport_priority as ap
        return bool(airport) and ap.in_priority(airport)
    except Exception:   # noqa: BLE001
        return False
SURFACE_EVENT_LOG_EVENTS = frozenset({"spotout", "runwayin", "runwayout", "off", "on", "spotin"})
_SURFACE_EVENT_LOG_DDL = """
CREATE TABLE IF NOT EXISTS surface_event_log (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    airport              TEXT NOT NULL,
    track_id             TEXT NOT NULL,
    callsign             TEXT,
    event                TEXT NOT NULL,
    status               TEXT,
    runway               TEXT,
    event_time           TEXT NOT NULL,
    departure_airport    TEXT,
    destination_airport  TEXT,
    logged_at            TEXT NOT NULL,
    UNIQUE (airport, track_id, event, event_time)
)"""
_surface_event_log_ready = False


def append_surface_event_log(record: dict) -> bool:
    """Log one SMES event if it is in scope (DC airport, OOOI-relevant event,
    has an event time). Duplicates are ignored. Returns True if in scope.
    On Postgres the table comes from pg_schema/0075; SQLite creates it here."""
    global _surface_event_log_ready
    from common import db_backend
    airport, event, et = record.get("airport"), (record.get("event") or "").lower(), record.get("event_time")
    if not _surface_event_log_in_scope(airport) or event not in SURFACE_EVENT_LOG_EVENTS or not et:
        return False
    with conn() as c:
        if not _surface_event_log_ready and db_backend.backend() != "postgres":
            c.execute(_SURFACE_EVENT_LOG_DDL)
        _surface_event_log_ready = True
        c.execute("""
            INSERT INTO surface_event_log
                (airport, track_id, callsign, event, status, runway, event_time,
                 departure_airport, destination_airport, logged_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (airport, track_id, event, event_time) DO NOTHING
        """, (airport, record["track_id"], record.get("callsign"), event, record.get("status"),
              record.get("runway"), et, record.get("departure_airport"),
              record.get("destination_airport"), record.get("last_seen") or _iso_cutoff(0)))
    return True


def prune_surface_event_log(days: int = 120) -> int:
    """surface_event_log.logged_at is TEXT ISO."""
    from common import db_backend
    with conn() as c:
        if db_backend.backend() != "postgres":
            c.execute(_SURFACE_EVENT_LOG_DDL)
        return c.execute("DELETE FROM surface_event_log WHERE logged_at < ?", (_iso_cutoff(days),)).rowcount


ONSURFACE_RECENCY_MIN = int(config.get("STDDS_ONSURFACE_RECENCY_MIN", "15") or 15)


def count_onsurface(airport: str) -> int:
    """Count aircraft whose LATEST surface-movement status is 'onsurface'
    (taxiing) at this airport AND that were seen within the last
    ONSURFACE_RECENCY_MIN minutes -- the "how many are taxiing right now"
    gauge.

    2026-09-23 FIX -- the recency bound is the whole point of this function
    and it was missing. The docstring above always described the right
    intent; the SQL counted EVERY 'onsurface' row ever written.

    Why that is catastrophically wrong here: surface_movement_events is keyed
    PRIMARY KEY (airport, track_id), and track_id comes from the FAA ASDE-X
    12-bit track-number pool (1..4095) which the sensor RECYCLES. So the
    table is a saturated slot map -- one row per track slot, holding whichever
    aircraft last occupied it -- not a list of aircraft. "Latest per track
    slot" is not "latest in time", and there is no retention job for this
    table (it is absent from retention_prune.py's _PRUNE_JOBS), so rows
    accumulate for months.

    Measured 2026-09-23, unbounded count vs the real 15-minute figure:
        KJFK 1183 -> 12      KORD 1169 -> 12      KSEA 1137 -> 5
    i.e. roughly 100x overstated. Operator-visible: smes_parser's
    check_taxi_alerts renders this verbatim as "N aircraft currently taxiing",
    and _MIN_ONSURFACE_FOR_ALERT (10) was therefore permanently satisfied at
    every airport, so that alert family fired on dedup timing alone.

    last_seen is TEXT ISO-8601, verified 2026-09-23 to be 100% canonical
    fixed-width UTC ('____-__-__T__:__:__Z', zero rows non-conforming), which
    is lexicographically ordered -- so a STRING comparison is correct and
    index-eligible. Do not "fix" this by migrating the column to epoch; that
    is a real migration risk for zero benefit. Note event_time carries
    milliseconds and last_seen does not, so never compare those two columns
    to each other."""
    cutoff = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                           time.gmtime(time.time() - ONSURFACE_RECENCY_MIN * 60))
    with conn() as c:
        row = c.execute(
            "SELECT count(*) AS n FROM surface_movement_events "
            "WHERE airport=? AND status='onsurface' AND last_seen > ?",
            (airport, cutoff)
        ).fetchone()
        return row["n"] if row else 0


def get_surface_movement_events(airport: str | None = None) -> list[dict]:
    with conn() as c:
        if airport:
            rows = c.execute(
                "SELECT * FROM surface_movement_events WHERE airport=? ORDER BY last_seen DESC",
                (airport,)
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM surface_movement_events ORDER BY airport, last_seen DESC"
            ).fetchall()
        return [dict(r) for r in rows]


def _parse_trains_json_to_rows(trains_json: str) -> list[tuple]:
    """Parse a trains_json blob (as already stored in amtrak_status) into
    train_events row tuples. Best-effort -- an Amtrak feed schema change
    should degrade to fewer populated columns, never raise.

    2026-07-28 fix: field names confirmed against a real stored blob, not
    guessed from the documented /api/v1/amtrak *response* contract (which
    turned out to describe a different, reshaped view -- the raw ingest
    blob uses train_num/route/origin/destination/station_code/station_name
    /scheduled_dep/estimated_dep, not train_number/route_name/direction/
    scheduled_time). Each array entry is this train's status AT ONE
    STATION at fetch time (a multi-stop train appears once per stop it's
    currently near), not one flat door-to-door record -- station_code
    identifies which stop this particular row is about."""
    import json as _json
    try:
        trains = _json.loads(trains_json)
    except Exception:
        return []
    if not isinstance(trains, list):
        return []
    rows = []
    for t in trains:
        if not isinstance(t, dict):
            continue
        rows.append((
            t.get("train_num"),
            None,  # train_name -- no distinct field in the raw blob
            t.get("route"),
            None,  # direction -- not present in the raw blob
            t.get("origin"),
            t.get("destination"),
            t.get("station_code"),
            t.get("station_name"),
            t.get("scheduled_dep") or t.get("scheduled_arr"),
            t.get("estimated_dep") or t.get("estimated_arr"),
            t.get("status"),
            t.get("delay_minutes"),
            None,  # platform -- not present in the raw blob
        ))
    return rows


def backfill_train_events_from_amtrak_status(force: bool = False) -> int:
    """One-time migration: unpack every existing amtrak_status.trains_json
    blob into train_events rows, so train_events starts with amtrak_status's
    full retained history instead of an empty table. Safe to call more than
    once -- no-ops if train_events already has rows, since amtrak_status is
    the entire source of truth here and re-running would just duplicate it.
    Returns the number of rows inserted (0 if skipped)."""
    with conn() as c:
        existing = c.execute("SELECT COUNT(*) AS n FROM train_events").fetchone()
        if existing and existing["n"] > 0 and not force:
            return 0
        if force:
            c.execute("DELETE FROM train_events")
        blobs = c.execute(
            "SELECT trains_json FROM amtrak_status ORDER BY fetched_at ASC"
        ).fetchall()
        inserted = 0
        for b in blobs:
            for row in _parse_trains_json_to_rows(b["trains_json"]):
                c.execute("""
                    INSERT INTO train_events
                    (train_number, train_name, route_name, direction,
                     origin, destination, station_code, station_name,
                     scheduled_time, estimated_time, status, delay_minutes, platform)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, row)
                inserted += 1
        return inserted


def insert_vessel_event(mmsi: str, name, lat, lon, sog, cog, hdg,
                         nav_status, ship_type, source: str) -> None:
    with conn() as c:
        c.execute("""
            INSERT INTO vessel_events
            (mmsi, name, lat, lon, sog, cog, hdg, nav_status, ship_type, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (mmsi, name, lat, lon, sog, cog, hdg, nav_status, ship_type, source))


def analyze_train_patterns(min_samples: int = 5, drift_minutes_flag: int = 10) -> dict:
    """train_events analog of analyze_flight_number_patterns. Per
    train_number: dominant route_name/direction (Amtrak numbers are already
    carrier-fixed, so this mostly confirms consistency rather than
    discovering it the way the flight side does), plus schedule-time drift
    -- mean scheduled time-of-day across the oldest third of samples vs the
    newest third, flagged when the shift exceeds drift_minutes_flag.

    Honest caveat: train_events only goes back as far as amtrak_status's
    retained history (backfilled once via backfill_train_events_from_
    amtrak_status). A real multi-year drift -- the 5:45->6:10 shuttle creep
    the operator described -- needs years of data this system has not been
    running long enough to have. This mechanism is real and starts
    compounding a genuine baseline from today forward; it is not a 3-year
    lookback on day one."""
    import re as _re
    from collections import defaultdict

    def _time_of_day_minutes(ts):
        if not ts:
            return None
        m = _re.search(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", str(ts))
        if not m:
            return None
        return int(m.group(1)) * 60 + int(m.group(2))

    with conn() as c:
        rows = c.execute("""
            SELECT train_number, route_name, origin, destination,
                   station_code, scheduled_time, fetched_at
            FROM train_events
            WHERE train_number IS NOT NULL
            ORDER BY train_number, fetched_at ASC
        """).fetchall()

    by_train = defaultdict(list)
    by_train_station = defaultdict(list)
    for r in rows:
        by_train[r["train_number"]].append(r)
        by_train_station[(r["train_number"], r["station_code"])].append(r)

    route_locks = []
    for train_number, samples in by_train.items():
        total = len(samples)
        if total < min_samples:
            continue
        route_counts: dict = {}
        for s in samples:
            key = (s["route_name"], s["origin"], s["destination"])
            route_counts[key] = route_counts.get(key, 0) + 1
        top_route, top_count = max(route_counts.items(), key=lambda kv: kv[1])
        dominance = top_count / total
        route_locks.append({
            "train_number": train_number, "route_name": top_route[0],
            "origin": top_route[1], "destination": top_route[2],
            "dominance": round(dominance, 3), "samples": total,
        })

    drift_flags = []
    for (train_number, station_code), samples in by_train_station.items():
        if not station_code:
            continue
        tod = [_time_of_day_minutes(s["scheduled_time"]) for s in samples]
        tod = [t for t in tod if t is not None]
        if len(tod) < min_samples:
            continue
        third = max(1, len(tod) // 3)
        old_avg = sum(tod[:third]) / third
        new_avg = sum(tod[-third:]) / third
        shift = new_avg - old_avg
        if abs(shift) >= drift_minutes_flag:
            drift_flags.append({
                "train_number": train_number,
                "station_code": station_code,
                "shift_minutes": round(shift, 1),
                "old_avg_time_of_day_min": round(old_avg, 1),
                "new_avg_time_of_day_min": round(new_avg, 1),
                "samples": len(tod),
            })

    return {
        "route_locks": route_locks,
        "schedule_drift_flags": drift_flags,
        "sample_window": "train_events (backfilled from amtrak_status history)",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def _vessel_class_for_ship_type(ship_type: str | None) -> str:
    """Classify an AIS ship-type code (ITU-R M.1371 numeric code, stored
    as-is from AISHub's shiptype/TYPE/shipType fields -- see runner/main.py)
    into the buckets ITU-R M.1371 actually distinguishes. Expanded
    2026-08-09 per operator request to cover the full multi-domain set
    (motor vessels, motor/sailing/pleasure yachts and vessels, passenger/
    cruise, patrol, cargo, tanker) rather than only passenger/cargo/tanker.

    36 ("Sailing") and 37 ("Pleasure Craft") are dedicated AIS codes --
    independent confirmation for the SV/SY and MY/PY name-prefix signal
    below, not a guess. 55 ("Law Enforcement") is the closest AIS code to
    "patrol vessel" (PV); there is no dedicated AIS code for "motor
    vessel" specifically since that describes propulsion, not vessel
    class -- MV is only derivable from the name prefix.

    60-69 ("Passenger") remains the closest available signal for cruise
    ships specifically -- AIS has no dedicated cruise code, so a cruise
    ship and a harbor water-taxi both report somewhere in 60-69.

    70-79 ("Cargo") and 80-89 ("Tanker") are as granular as AIS ship_type
    gets: container ship vs. bulk/general cargo, and crude vs. product vs.
    chemical tanker, are NOT distinguishable from this code alone -- that
    would need an IMO-number cross-reference against a vessel-type
    registry (e.g. IHS Markit/Lloyd's or a free IMO dataset), a separate
    future data source, not something AIS itself carries. Weight-class
    breakdown for cargo/tanker (Panamax, Neopanamax, Suezmax, Aframax,
    VLCC/ULCC, Handysize/Handymax/Capesize/VLOC) is handled separately by
    _tanker_weight_class()/_bulk_carrier_weight_class() below, gated on
    loa_m (see SCHEMA_V31) -- not by this function, since size and cargo
    type are independent axes."""
    try:
        code = int(ship_type)
    except (TypeError, ValueError):
        return "unknown"
    if code == 36:
        return "sailing"
    if code == 37:
        return "pleasure_craft"
    if code == 50:
        return "pilot_vessel"
    if code == 51:
        return "search_and_rescue"
    if code == 55:
        return "law_enforcement/patrol"
    if 60 <= code <= 69:
        return "passenger/cruise-class"
    if 70 <= code <= 79:
        return "cargo"
    if 80 <= code <= 89:
        return "tanker"
    return "other"


# Tanker weight classes, by length-overall (LOA, meters) -- the
# conventional definition (constrained by which canals/straits a hull can
# transit) uses deadweight tonnage (DWT), which AIS does not carry at all;
# LOA is the closest proxy derivable from AIS dimension fields (once
# ingested -- see SCHEMA_V31/init_db_v31), so these bands are approximate
# and meant to be replaced with real DWT thresholds if a vessel-registry
# lookup is ever added. Bands drawn from standard tanker-class LOA ranges:
# Panamax ~228m, Aframax ~245m, Suezmax ~275m, VLCC ~330m, ULCC ~350m+.
_TANKER_WEIGHT_CLASSES = (
    (228, "Panamax"),
    (245, "Aframax"),
    (275, "Suezmax"),
    (330, "VLCC"),
    (float("inf"), "ULCC"),
)

# Bulk-carrier weight classes, by LOA -- same DWT-vs-LOA caveat as tankers
# above. Bands: Handysize ~190m, Handymax/Supramax ~200m, Panamax ~225m,
# Capesize ~300m, VLOC (Very Large Ore Carrier) 300m+.
_BULK_CARRIER_WEIGHT_CLASSES = (
    (190, "Handysize"),
    (200, "Handymax/Supramax"),
    (225, "Panamax"),
    (300, "Capesize"),
    (float("inf"), "VLOC"),
)

# Neopanamax (New Panamax, post-2016 expanded locks): ~366m LOA / 49m beam
# ceiling, spans the top of several of the classes above -- checked first
# since it's a beam-gated class the LOA-only bands can't express alone.
_NEOPANAMAX_MAX_LOA_M = 366.0
_NEOPANAMAX_MAX_BEAM_M = 49.0


def _weight_class_from_loa(loa_m: float | None, beam_m: float | None,
                            bands: tuple) -> str:
    """Shared lookup for _tanker_weight_class/_bulk_carrier_weight_class.
    Returns "insufficient_data" when loa_m is missing -- honest today for
    every row, since nothing populates loa_m yet (see SCHEMA_V31).

    Neopanamax is beam-gated (~49m ceiling), not just length-gated, so it
    can't be expressed as one more LOA-only band in the tuple below without
    also silently reclassifying real VLCC/Capesize/VLOC/ULCC hulls that
    happen to share a similar length but are actually too beamy for the
    expanded locks. It's checked as a special case instead, and only when
    beam_m is actually known -- without it, a wide hull can't be told apart
    from a Neopanamax one on length alone, so this deliberately falls
    through to the plain LOA bands rather than guessing."""
    if loa_m is None:
        return "insufficient_data"
    second_largest_max = bands[-2][0]
    if (beam_m is not None and loa_m > second_largest_max
            and loa_m <= _NEOPANAMAX_MAX_LOA_M and beam_m <= _NEOPANAMAX_MAX_BEAM_M):
        return "Neopanamax"
    for max_loa, label in bands:
        if loa_m <= max_loa:
            return label
    return bands[-1][1]


def _tanker_weight_class(loa_m: float | None, beam_m: float | None = None) -> str:
    """See _TANKER_WEIGHT_CLASSES/_weight_class_from_loa docstrings.
    Not yet wired to real data -- see init_db_v31()."""
    return _weight_class_from_loa(loa_m, beam_m, _TANKER_WEIGHT_CLASSES)


def _bulk_carrier_weight_class(loa_m: float | None, beam_m: float | None = None) -> str:
    """See _BULK_CARRIER_WEIGHT_CLASSES/_weight_class_from_loa docstrings.
    Not yet wired to real data -- see init_db_v31()."""
    return _weight_class_from_loa(loa_m, beam_m, _BULK_CARRIER_WEIGHT_CLASSES)


# Standard maritime vessel-name prefixes -- independent signal from the AIS
# ship_type code, and often more reliable in practice since ship_type is
# self-reported and frequently left at a generic/default value, while the
# name prefix is baked into the vessel's registered name itself. Ordered
# longest-first so a two-letter prefix is checked before any shorter
# collision (none currently, kept for safety if more are added later).
_VESSEL_NAME_PREFIXES = ("MV", "MY", "SV", "SY", "PV", "PY")


def _vessel_name_prefix(name: str | None) -> str | None:
    """Extract a standard vessel-name prefix if the vessel's AIS-reported
    name starts with one, space- or period-separated (e.g. "MV FREEDOM OF
    THE SEAS", "M/V FREEDOM..."). Added 2026-08-09 per operator request --
    each of MV (motor vessel), MY (motor yacht), SV (sailing vessel), SY
    (sailing yacht), PV (patrol vessel), PY (pleasure yacht) needs to be
    independently queryable in analyze_vessel_patterns()'s output, not
    folded into a single class. Cruise ships most commonly carry MV (large
    passenger/cargo motor vessels) or occasionally MY: this prefix and the
    ship_type-derived vessel_class are deliberately kept as two separate
    fields since either alone can miss what the other catches (ship_type
    is self-reported and often stale/generic; not every vessel's name
    carries a prefix at all)."""
    if not name:
        return None
    cleaned = name.strip().upper().replace("/", "").replace(".", "")
    first_token = cleaned.split(" ", 1)[0] if cleaned else ""
    if first_token in _VESSEL_NAME_PREFIXES:
        return first_token
    return None


def analyze_vessel_patterns(min_samples: int = 5) -> dict:
    """vessel_events analog of analyze_flight_number_patterns. Vessels have
    no flight-number equivalent, so "route-lock" here means: per-MMSI, does
    one coarse position cluster (rounded to ~0.01 deg, ~1km) dominate --
    e.g. the National Harbor<->Alexandria water taxi run should show up as
    a small, repeated set of clusters rather than scattered positions.
    Only populated for watchlisted vessels seen via the AISHub sweep so
    far (see _check_vessel_aishub in poller/main.py) -- local AIS-catcher
    hardware and the Kpler/MarineTraffic path are not wired into this
    capture yet."""
    from collections import defaultdict

    with conn() as c:
        rows = c.execute("""
            SELECT mmsi, name, lat, lon, ship_type, loa_m, beam_m FROM vessel_events
            WHERE mmsi IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL
        """).fetchall()

    by_mmsi = defaultdict(list)
    for r in rows:
        by_mmsi[r["mmsi"]].append(r)

    route_locks = []
    for mmsi, samples in by_mmsi.items():
        total = len(samples)
        if total < min_samples:
            continue
        cluster_counts: dict = {}
        for s in samples:
            try:
                key = (round(float(s["lat"]), 2), round(float(s["lon"]), 2))
            except (TypeError, ValueError):
                continue
            cluster_counts[key] = cluster_counts.get(key, 0) + 1
        if not cluster_counts:
            continue
        top_cluster, top_count = max(cluster_counts.items(), key=lambda kv: kv[1])
        dominance = top_count / total
        vclass = _vessel_class_for_ship_type(samples[0]["ship_type"])
        loa_m = samples[0]["loa_m"]
        beam_m = samples[0]["beam_m"]
        # Weight class is only meaningful for the two bulk-cargo-carrying
        # classes -- a passenger/sailing/pleasure/patrol vessel doesn't
        # have a Panamax/Capesize equivalent, so this stays None for those
        # rather than reporting a misleading "insufficient_data" on
        # classes it was never meant to apply to.
        if vclass == "tanker":
            weight_class = _tanker_weight_class(loa_m, beam_m)
        elif vclass == "cargo":
            weight_class = _bulk_carrier_weight_class(loa_m, beam_m)
        else:
            weight_class = None
        route_locks.append({
            "mmsi": mmsi, "name": samples[0]["name"],
            "vessel_class": vclass,
            "name_prefix": _vessel_name_prefix(samples[0]["name"]),
            "weight_class": weight_class,
            "dominant_cluster_lat": top_cluster[0], "dominant_cluster_lon": top_cluster[1],
            "dominance": round(dominance, 3), "samples": total,
            "distinct_clusters": len(cluster_counts),
        })
    route_locks.sort(key=lambda x: -x["samples"])

    name_prefix_counts = {p: 0 for p in _VESSEL_NAME_PREFIXES}
    for x in route_locks:
        if x["name_prefix"]:
            name_prefix_counts[x["name_prefix"]] += 1

    return {
        "route_locks": route_locks,
        "passenger_cruise_class_count": sum(
            1 for x in route_locks if x["vessel_class"] == "passenger/cruise-class"
        ),
        # Independently queryable per-prefix counts (MV/MY/SV/SY/PV/PY) --
        # see _vessel_name_prefix docstring for why this is kept separate
        # from vessel_class/passenger_cruise_class_count rather than merged.
        "name_prefix_counts": name_prefix_counts,
        "sample_window": "vessel_events (accumulating from today forward, AISHub-watchlisted sweep only)",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def analyze_disruption_weather_split(days: int = 30, facilities: list[str] | None = None) -> dict:
    """Generalizes the 2026-08-09 ad hoc nas_programs weather-vs-facility
    analysis (see that session's vault note,
    01-Sources/transport-patterns/2026-08-09-30day-facility-weather-
    analysis.md) into reusable code for the new recurring disruption-
    weather digest.

    nas_programs is the only transport-modality source in this platform
    with a genuinely reliable, FAA-sourced, per-event REASON string (e.g.
    "WX:Thunderstorms", "VOL:Compacted Demand", "RWY:Construction").
    Deliberately NOT based on flight_events.status='cancelled' -- that
    field was confirmed contaminated by FDPS flight-PLAN-cancellation
    noise (refiled/amended plans, not real operational cancellations),
    see the same vault note for the full root-cause trace.

    facilities: defaults to the DC-area + major connecting-hub list used
    in the 2026-08-09 session; pass an explicit list to scope elsewhere.
    """
    if facilities is None:
        facilities = ["DCA", "IAD", "BWI", "ORD", "ATL", "EWR", "LGA", "JFK",
                      "MCO", "DFW", "MIA", "FLL", "DEN", "BOS", "MDW", "SFO",
                      "CLT", "PHL", "IAH", "LAS", "LAX", "MSP"]

    placeholders = ",".join("?" for _ in facilities)
    with conn() as c:
        rows = c.execute(f"""
            SELECT facility, json_extract(raw_json,'$.reason') as reason
            FROM nas_programs
            WHERE fetched_at >= strftime('%s','now',?)
              AND facility IN ({placeholders})
        """, (f"-{days} days", *facilities)).fetchall()

    from collections import defaultdict
    stats: dict = defaultdict(lambda: {"total": 0, "weather": 0})
    for r in rows:
        reason = r["reason"] or ""
        stats[r["facility"]]["total"] += 1
        if reason.startswith("WX:"):
            stats[r["facility"]]["weather"] += 1

    facility_breakdown = []
    for facility, s in stats.items():
        total = s["total"]
        weather = s["weather"]
        facility_breakdown.append({
            "facility": facility, "total_programs": total,
            "weather_driven": weather, "facility_or_other": total - weather,
            "pct_weather": round(100.0 * weather / total, 1) if total else None,
        })
    facility_breakdown.sort(key=lambda x: -x["total_programs"])

    return {
        "facility_breakdown": facility_breakdown,
        "lookback_days": days,
        "sample_window": f"nas_programs (real {days}-day FAA/SWIM TFMS history)",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def analyze_train_disruption_summary(days: int = 30, delay_threshold_minutes: int = 15,
                                      nec_facilities: list[str] | None = None) -> dict:
    """Train-side counterpart to analyze_disruption_weather_split(). Real
    delay-rate/severity metrics come straight from train_events.delay_minutes
    (genuinely reported by Amtrak's own amtraker v3 feed).

    A true per-delay weather-vs-non-weather split -- the way
    nas_programs.reason gives flights -- is NOT possible from data this
    platform ingests: confirmed 2026-08-09 that no "cause"/"reason"/
    "delayReason" field exists anywhere in ingest/amtrak.py,
    poller/fetchers/amtrak.py, or train_events' own schema, and
    nws_alerts holds no retained history (current-snapshot-only, actively
    expiring inactive alerts -- see feed_db_integrity_check.py's
    docstring). Fabricating a per-train weather attribution from data
    that doesn't carry one would repeat the exact "cancelled means
    cancelled" mistake already caught and discarded for flight_events
    tonight.

    What this DOES provide instead, explicitly labeled as a REGIONAL
    PROXY rather than a per-train attribution: how many distinct days in
    the lookback window had a confirmed WX:-tagged nas_programs entry at
    a Northeast-Corridor-relevant airport (real FAA-sourced ground truth,
    just for aviation, not rail) -- context for whether the window was
    regionally weather-heavy, not a claim about any specific train
    delay's actual cause."""
    if nec_facilities is None:
        nec_facilities = ["DCA", "BWI", "PHL", "EWR", "JFK", "LGA", "BOS"]

    with conn() as c:
        train_rows = c.execute("""
            SELECT train_number, route_name, delay_minutes
            FROM train_events
            WHERE fetched_at >= strftime('%s','now',?)
              AND delay_minutes IS NOT NULL
        """, (f"-{days} days",)).fetchall()

    from collections import defaultdict
    by_train: dict = defaultdict(list)
    for r in train_rows:
        by_train[(r["train_number"], r["route_name"])].append(r["delay_minutes"])

    delay_summary = []
    for (train_number, route_name), delays in by_train.items():
        total = len(delays)
        if total < 3:
            continue
        avg_delay = sum(delays) / total
        pct_over_threshold = 100.0 * sum(1 for d in delays if d >= delay_threshold_minutes) / total
        delay_summary.append({
            "train_number": train_number, "route_name": route_name,
            "samples": total, "avg_delay_minutes": round(avg_delay, 1),
            "pct_over_threshold": round(pct_over_threshold, 1),
        })
    delay_summary.sort(key=lambda x: -x["pct_over_threshold"])

    placeholders = ",".join("?" for _ in nec_facilities)
    with conn() as c:
        wx_row = c.execute(f"""
            SELECT COUNT(DISTINCT date(fetched_at, 'unixepoch')) as n
            FROM nas_programs
            WHERE fetched_at >= strftime('%s','now',?)
              AND facility IN ({placeholders})
              AND json_extract(raw_json,'$.reason') LIKE 'WX:%'
        """, (f"-{days} days", *nec_facilities)).fetchone()
        wx_days = wx_row["n"] if wx_row else 0

    return {
        "delay_summary": delay_summary,
        "regional_weather_context": {
            "wx_flagged_days": wx_days, "window_days": days,
            "facilities_checked": nec_facilities,
            "note": ("Regional proxy only (aviation WX ground-programs near the NEC), "
                     "NOT a per-train delay-cause attribution -- see docstring."),
        },
        "sample_window": f"train_events (real retained history since 2026-07-28 backfill, {days}-day lookback)",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def analyze_vessel_disruption_summary(days: int = 30) -> dict:
    """Maritime counterpart to analyze_disruption_weather_split()/
    analyze_train_disruption_summary(). Structurally ready, but
    vessel_events has zero rows in production as of 2026-08-09
    (AIS_AISHUB_ID not registered -- see analyze_vessel_patterns
    docstring), so this honestly reports insufficient_data rather than
    fabricating a result from an empty table.

    Once real position data flows, this would compute per-MMSI dwell/
    delay anomalies (e.g. unusually long time in a port-approach cluster
    vs. that vessel's own historical norm) the way train delay_minutes
    does today -- but there is no Amtrak-style pre-computed "delay" field
    for vessels; it would need deriving from position-cluster dwell time.
    That derivation is deliberately not built yet since there is no real
    data to validate it against -- writing untested inference logic
    against an empty table risks exactly the kind of unverified,
    plausible-looking-but-wrong signal this session has repeatedly
    caught and discarded elsewhere (flight_events cancellation noise,
    the operator/nextcloud silent-fallback bug)."""
    with conn() as c:
        row = c.execute("SELECT COUNT(*) as n FROM vessel_events").fetchone()
        total = row["n"] if row else 0

    if total == 0:
        return {
            "status": "insufficient_data",
            "reason": ("vessel_events has zero rows -- AIS_AISHUB_ID is not configured, "
                      "so no position data has ever been captured to analyze."),
            "lookback_days": days,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    return {
        "status": "not_yet_implemented",
        "reason": (f"vessel_events has {total} rows but the dwell-time-anomaly "
                  "derivation logic itself hasn't been built/validated yet."),
        "lookback_days": days,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def update_watchlist_destination(entry_id: str, destination: str) -> None:
    """Persist a confirmed destination change (e.g. an FDPS-detected
    diversion) onto the watchlist entry itself. Without this,
    _check_flight_fdps_cache's destination-change comparison
    (plan.destination vs entry.destination) would never converge -- the
    entry's stored destination never moved, so the same "changed" event
    would re-fire on every tick forever after a genuine diversion."""
    with conn() as c:
        c.execute(
            "UPDATE watchlist_entries SET destination=? WHERE id=?",
            (destination, entry_id),
        )


def update_watchlist_hex_registration(entry_id: str, hex_id: str, registration: str | None,
                                      source: str = "fdps") -> None:
    """Persist a confirmed tail/airframe reassignment (e.g. an FDPS-
    detected aircraftAddress/registration change on the same flight
    plan) onto the watchlist entry itself. Same convergence reasoning as
    update_watchlist_destination() -- without this, _check_flight_fdps_
    cache's hex/registration comparison would never converge and the
    same "tail change" event would re-fire on every tick forever after a
    genuine reassignment.

    2026-08-28: `source` records provenance (hex_source) same as
    set_watchlist_identity() -- see that function's docstring and
    SCHEMA_V39. A real local reassignment detected here also counts as
    corroboration (hex_corroborated_at), since it came from an actual
    fresh FDPS read, not a caller's unverified claim."""
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with conn() as c:
        c.execute(
            "UPDATE watchlist_entries SET hex_id=?, registration=?, hex_source=?, "
            "hex_updated_at=?, hex_corroborated_at=? WHERE id=?",
            (hex_id, registration, source, now, now, entry_id),
        )


def mark_watchlist_hex_corroborated(entry_id: str) -> None:
    """Record that this entry's existing hex_id was just independently
    confirmed by a fresh CALLSIGN-based (not hex-based) local ADS-B/FDPS
    match -- see shared.watchlist.resolve_flight_identity()'s
    corroboration pass. Does not touch hex_id/registration/hex_source
    themselves, only the timestamp -- this is confirmation of an existing
    value, not a new value."""
    with conn() as c:
        c.execute(
            "UPDATE watchlist_entries SET hex_corroborated_at=? WHERE id=?",
            (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), entry_id),
        )


# ============================================================================
# CIFP (Coded Instrument Flight Procedures, ARINC 424) -- DC-area SID/STAR/
# approach legs, holds, and a fix catalog for resolving filed-route waypoint
# idents to real coordinates. Built 2026-09-05 from a real, byte-verified
# parse of CIFP cycle 2609 (CIFP_260903.zip, the same file
# src/poller/skills/faa_cifp_pull.py already fetches automatically). See
# src/poller/skills/faa_cifp_parse.py (the parser that populates these
# tables on each new cycle) and src/common/cifp_lookup.py (the read-only
# query API other modules should use -- never query these tables directly).
# ============================================================================
SCHEMA_V45 = """
CREATE TABLE IF NOT EXISTS cifp_fixes (
    ident           TEXT    NOT NULL,
    icao_region     TEXT    NOT NULL,
    type            TEXT    NOT NULL,
    lat             REAL    NOT NULL,
    lon             REAL    NOT NULL,
    name            TEXT,
    parent_airport  TEXT,
    cycle           TEXT    NOT NULL,
    PRIMARY KEY (ident, icao_region)
);
CREATE INDEX IF NOT EXISTS idx_cifp_fixes_ident
    ON cifp_fixes(ident);

CREATE TABLE IF NOT EXISTS cifp_procedure_legs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    airport         TEXT    NOT NULL,
    proc_type       TEXT    NOT NULL,
    procedure       TEXT    NOT NULL,
    transition      TEXT    NOT NULL,
    seq             INTEGER NOT NULL,
    fix             TEXT,
    fix_region      TEXT,
    fix_type        TEXT,
    path_term       TEXT    NOT NULL,
    turn            TEXT,
    lat             REAL,
    lon             REAL,
    alt_desc        TEXT,
    alt1            TEXT,
    alt2            TEXT,
    speed_limit     TEXT,
    cycle           TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cifp_legs_lookup
    ON cifp_procedure_legs(airport, proc_type, procedure, transition, seq);

CREATE TABLE IF NOT EXISTS cifp_holds (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    airport                 TEXT    NOT NULL,
    proc_type               TEXT    NOT NULL,
    procedure               TEXT    NOT NULL,
    transition              TEXT,
    seq                     INTEGER NOT NULL,
    fix                     TEXT    NOT NULL,
    fix_type                TEXT,
    lat                     REAL,
    lon                     REAL,
    hold_type               TEXT    NOT NULL,
    hold_meaning            TEXT    NOT NULL,
    turn_direction          TEXT,
    inbound_course_mag      REAL,
    leg_time_min            REAL,
    leg_dist_nm             REAL,
    alt_desc                TEXT,
    alt1                    TEXT,
    alt2                    TEXT,
    speed_limit             TEXT,
    cycle                   TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cifp_holds_fix
    ON cifp_holds(fix);
CREATE INDEX IF NOT EXISTS idx_cifp_holds_airport
    ON cifp_holds(airport);

CREATE TABLE IF NOT EXISTS cifp_meta (
    key             TEXT    PRIMARY KEY,
    value           TEXT    NOT NULL
);
"""


def init_db_v45() -> None:
    """Apply v45 schema -- CIFP fixes/procedure-legs/holds + meta."""
    with conn() as c:
        c.executescript(SCHEMA_V45)


# ── TBFM eta arc-type -- SCHEMA_V46, 2026-09-05 ─────────────────────────────
# tbfm_parser._parse_tbfm_air() sets a sequence's `eta` from the first
# available of eta_rwy -> eta_mfx -> eta_dfx -> eta_sfx, but never recorded
# WHICH arc it used. Those are ETAs to genuinely different points:
#
#   eta_rwy  runway threshold  -- already the answer; nothing to add
#   eta_mfx  the meter fix     -- the only one our CIFP fix geometry matches
#   eta_dfx  a descent fix     -- a different point entirely
#   eta_sfx  a speed fix       -- likewise
#
# fdps_parser's arrival_time enrichment treated the stored value as a
# meter-fix ETA unconditionally and added CIFP fix->runway transit time on
# top. When the message actually carried eta_rwy that transit got counted
# TWICE and the estimate ran long; for dfx/sfx the transit was measured
# from the wrong point altogether. Recording the arc makes the enrichment
# able to tell the cases apart instead of guessing.
#
# ALTER TABLE (not a table rebuild) with a duplicate-column guard, so this
# is idempotent and safe to re-run -- same pattern as the other vN
# migrations here. Pre-existing rows keep eta_kind NULL, which callers must
# treat as UNKNOWN (never as "mfx"); TBFM re-upserts every row continuously
# and the consumers all apply a 1800s freshness gate, so the NULL backlog
# ages out on its own within ~30 minutes of deploy.
def init_db_v46() -> None:
    """Apply v46 schema -- tbfm_sequences.eta_kind (which ETA arc TBFM
    actually supplied). See the comment block above."""
    with conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(tbfm_sequences)")}
        if "eta_kind" not in cols:
            c.execute("ALTER TABLE tbfm_sequences ADD COLUMN eta_kind TEXT")


# ── nas_programs.source -- v47, 2026-10-18 (lean-out L1; pg_schema/0076) ────
# Which writer owns a nas_programs row's lifecycle: 'rest' (the FAA NAS
# status REST fetcher, poller/fetchers/nas.py, which deactivates programs
# that leave its list) or 'tfms' (SWIM TFMS, tfms_parser.write_tfms_programs;
# rows end at their own end_time, expire_ended_tfms_programs()). The backfill
# stamps 'rest' on existing rows of the REST program_id shape
# (NAS_REST_SHAPE_SQL) -- a few hundred rows; TFMS rows keep NULL, which every
# reader treats by shape. Same statements as 0076 on Postgres.
def init_db_v47() -> None:
    """Apply v47 schema -- nas_programs.source (+ REST-shape backfill)."""
    with conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(nas_programs)")}
        if "source" not in cols:
            c.execute("ALTER TABLE nas_programs ADD COLUMN source TEXT")
        c.execute(f"UPDATE nas_programs SET source = 'rest' "
                  f"WHERE source IS NULL AND {NAS_REST_SHAPE_SQL}")


# ── TFR push reason + ACARS flags -- v50, 2026-10-18 (pg_schema/0081) ───────
# v48/v49 are left free for the gate/baggage batch (pg_schema/0079-0080) built
# alongside this one; init_db_all() sorts by number, so the gap is harmless.
#
# tfrs.vip_push_reason: why poller.fetchers.tfr classed the TFR VIP-class for
#   the pusher (vip_type | vip_text | security_presidential | security_zdc |
#   security_legal_basis), NULL when it is not. is_vip is unchanged.
# acars_messages.acars_flags: comma-separated message-type flags from
#   acars_watcher.acars_flags (oooi, eta, gate_assign, ...), NULL on rows written
#   before 10-18. Filter with (',' || acars_flags || ',') LIKE '%,<flag>,%'.
def init_db_v50() -> None:
    """Apply v50 schema -- tfrs.vip_push_reason, acars_messages.acars_flags."""
    with conn() as c:
        for table, col in (("tfrs", "vip_push_reason"), ("acars_messages", "acars_flags")):
            cols = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if cols and col not in cols:
                c.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")


# ── gate / baggage assignments -- v48, 2026-10-18 (gate batch; pg_schema/0079) ─
# gate_baggage_observations / _assignments / _assignment_history and the
# aeroapi_gate_calls ledger. The DDL lives with its only writer,
# common.gate_assignments (_SQLITE_DDL), which also runs it lazily on SQLite.
def init_db_v48() -> None:
    """Apply v48 schema -- gate/baggage assignment tables (SQLite twin of 0079)."""
    from common import gate_assignments
    gate_assignments.ensure_tables()


def prune_gate_baggage(days: int = 120) -> int:
    """Gate/baggage evidence, resolved state, history and the AeroAPI ledger."""
    from common import gate_assignments
    return gate_assignments.prune(days)


def cifp_meta_set(key: str, value: str) -> None:
    with conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO cifp_meta (key, value) VALUES (?, ?)",
            (key, value),
        )


def cifp_meta_get(key: str) -> str | None:
    with conn() as c:
        row = c.execute("SELECT value FROM cifp_meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def cifp_replace_all(cycle: str, fixes: list[dict], legs: list[dict],
                      holds: list[dict]) -> dict:
    """Wholesale-replace all three CIFP tables for a new cycle. Refuses an
    empty replace (same lesson as faa_upsert_ladd's C-31 fix) -- a fetch/
    parse failure must never silently wipe the existing, still-valid
    prior-cycle data down to zero."""
    if not fixes or not legs:
        log.error(
            "cifp_replace_all: refusing to replace CIFP data with an "
            "empty result (fixes=%d legs=%d holds=%d) -- leaving the "
            "existing cycle %s in place. A parse producing nothing "
            "usable means the fetch/parse failed, not that the data "
            "should be cleared.",
            len(fixes), len(legs), len(holds), cifp_meta_get("cycle"),
        )
        return {"ok": False, "reason": "empty_result"}

    with conn() as c:
        c.execute("DELETE FROM cifp_fixes")
        c.executemany(
            # 2026-12-25: the key has two columns. INSERT OR REPLACE is translated to ON CONFLICT (<first column>),
            # which Postgres refused here, so no cycle after 260903 loaded.
            """INSERT INTO cifp_fixes
               (ident, icao_region, type, lat, lon, name, parent_airport, cycle)
               VALUES (:ident, :icao_region, :type, :lat, :lon, :name,
                       :parent_airport, :cycle)
               ON CONFLICT (ident, icao_region) DO UPDATE SET
                   type=excluded.type, lat=excluded.lat, lon=excluded.lon, name=excluded.name,
                   parent_airport=excluded.parent_airport, cycle=excluded.cycle""",
            fixes,
        )
        c.execute("DELETE FROM cifp_procedure_legs")
        c.executemany(
            """INSERT INTO cifp_procedure_legs
               (airport, proc_type, procedure, transition, seq, fix,
                fix_region, fix_type, path_term, turn, lat, lon, alt_desc,
                alt1, alt2, speed_limit, cycle)
               VALUES (:airport, :proc_type, :procedure, :transition, :seq,
                       :fix, :fix_region, :fix_type, :path_term, :turn,
                       :lat, :lon, :alt_desc, :alt1, :alt2, :speed_limit,
                       :cycle)""",
            legs,
        )
        c.execute("DELETE FROM cifp_holds")
        if holds:
            c.executemany(
                """INSERT INTO cifp_holds
                   (airport, proc_type, procedure, transition, seq, fix,
                    fix_type, lat, lon, hold_type, hold_meaning,
                    turn_direction, inbound_course_mag, leg_time_min,
                    leg_dist_nm, alt_desc, alt1, alt2, speed_limit, cycle)
                   VALUES (:airport, :proc_type, :procedure, :transition,
                           :seq, :fix, :fix_type, :lat, :lon, :hold_type,
                           :hold_meaning, :turn_direction,
                           :inbound_course_mag, :leg_time_min, :leg_dist_nm,
                           :alt_desc, :alt1, :alt2, :speed_limit, :cycle)""",
                holds,
            )

    cifp_meta_set("cycle", cycle)
    cifp_meta_set("last_full_import", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    return {"ok": True, "cycle": cycle, "fixes": len(fixes), "legs": len(legs),
            "holds": len(holds)}


# ── Watchlist writers drop the read cache (see get_watchlist_entries_cached) ──
# Every function in this module whose SQL writes watchlist_entries. Wrapped
# here, after every definition, so internal calls go through the wrapper too.
_WATCHLIST_WRITERS = (
    "upsert_watchlist_entry", "set_watchlist_identity",
    "set_watchlist_identity_operator_confirmed",
    "extend_watchlist_auto_remove_for_delay", "delete_watchlist_entry",
    "update_watchlist_last_event", "update_watchlist_fdps_confirmation",
    "sweep_expired_watchlist_entries", "update_watchlist_oooi_phase",
    "update_watchlist_fdps_status", "update_watchlist_fids_status",
    "update_train_phase", "update_watchlist_oooi_phase_authoritative",
    "record_oooi_local_track", "update_watchlist_tbfm_status",
    "update_watchlist_uas_phase", "update_watchlist_destination",
    "update_watchlist_hex_registration", "mark_watchlist_hex_corroborated",
)


def _invalidates_watchlist_cache(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        finally:
            invalidate_watchlist_cache()
    wrapper._invalidates_watchlist_cache = True
    return wrapper


for _name in _WATCHLIST_WRITERS:
    globals()[_name] = _invalidates_watchlist_cache(globals()[_name])
del _name
