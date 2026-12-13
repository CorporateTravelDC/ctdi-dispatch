"""common/nas_status.py -- NAS infrastructure status TRANSITIONS store (2026-11-24, NAS disruption tripwire
Phase 1; spec v4 sections 3 and 11.3).

One row per changed field per facility in nas_status_transitions (pg_schema/0097; _ensure() below is the
SQLite twin for the test suite only). Phase 1's only writer is the SFDPS ERAM host-status decoder
(ingest/parsers/eram_status_parser.py, source 'eram_status'); the STDDS ISMC and TBFM decoders of later phases
write here too.

Rules:
  - Event-driven. A row is written only when a field's value changes from the last stored value for
    (source, facility, field), or on its first sighting (change_kind 'initial'). A field absent from a message
    is not a transition: silence never means down.
  - Replays never rewind state: a message whose source time is older than the stored state's is ignored.
  - Restart-safe: the last state per (source, facility, field) is seeded from the table on first use, so a
    restart re-emits nothing; transition_key UNIQUE makes a re-delivered message a no-op.
  - Fail-soft: a store error drops the in-memory state (re-seeded on the next call) and is logged; it never
    raises into the ingest loop.

No alerting, escalation or learned windows here (later phases).
"""
from __future__ import annotations

import json
import logging
import threading
import time

log = logging.getLogger(__name__)

DETAIL_MAX_CHARS = 4000
STATE_MAX_CHARS = 500

_lock = threading.Lock()
# (source, facility, field) -> (state, source_time)
_state: dict[tuple[str, str, str], tuple[str | None, float | None]] = {}
_seeded: set[str] = set()


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                           # pg_schema/0097_nas_status_transitions.sql
    c.execute("""CREATE TABLE IF NOT EXISTS nas_status_transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, facility TEXT NOT NULL,
        system TEXT NOT NULL, field TEXT NOT NULL, prev_state TEXT, new_state TEXT,
        change_kind TEXT NOT NULL, msg_kind TEXT, source_time REAL, received_at REAL NOT NULL,
        detail TEXT, transition_key TEXT NOT NULL UNIQUE)""")


_EPISODE_SOURCES = frozenset({"tbfm_iface", "stdds_ls", "stdds_link"})


def _seed(source: str) -> None:
    """Load the last stored value per (facility, field) for `source` (caller holds _lock)."""
    from common import db
    with db.conn() as c:
        _ensure(c)
        rows = c.execute("""SELECT facility, field, new_state, source_time FROM nas_status_transitions
                            WHERE source = ? ORDER BY received_at, id""", (source,)).fetchall()
    for r in rows:
        r = dict(r)
        _state[(source, r["facility"], r["field"])] = (r["new_state"], r["source_time"])
    _seeded.add(source)


def _key(source: str, facility: str, field: str, t: float | None, value: str | None) -> str:
    ts = f"{t:.3f}" if t is not None else "-"
    return f"{source}|{facility}|{field}|{ts}|{value if value is not None else ''}"[:1000]


def record_transitions(source: str, facility: str, system: str, values: dict,
                       source_time: float | None = None, received_at: float | None = None,
                       msg_kind: str | None = None, detail: dict | None = None) -> list[dict]:
    """Store the fields of `values` whose value changed for (source, facility). Returns the rows written
    (empty when nothing changed). Values that are None are ignored. Never raises."""
    if not source or not facility or not values:
        return []
    now = time.time() if received_at is None else received_at
    try:
        detail_txt = json.dumps(detail, sort_keys=True, default=str)[:DETAIL_MAX_CHARS] if detail else None
    except (TypeError, ValueError):
        detail_txt = None
    with _lock:
        try:
            if source not in _seeded:
                _seed(source)
            rows: list[dict] = []
            for field, value in values.items():
                if value is None:
                    continue
                value = str(value)[:STATE_MAX_CHARS]
                prev = _state.get((source, facility, field))
                if prev is not None:
                    prev_state, prev_t = prev
                    if prev_state == value:
                        if source_time is not None and (prev_t is None or source_time > prev_t):
                            _state[(source, facility, field)] = (value, source_time)   # memory only
                        continue
                    if source_time is not None and prev_t is not None and source_time < prev_t:
                        continue                         # replay of an older body: never rewinds state
                rows.append({
                    "source": source, "facility": facility, "system": system, "field": field,
                    "prev_state": prev[0] if prev else None, "new_state": value,
                    "change_kind": "change" if prev else "initial", "msg_kind": msg_kind,
                    "source_time": source_time, "received_at": now, "detail": detail_txt,
                    "transition_key": _key(source, facility, field,
                                           source_time if source_time is not None else now, value),
                })
            if not rows:
                return []
            from common import db
            with db.conn() as c:
                _ensure(c)
                for r in rows:
                    c.execute("""INSERT INTO nas_status_transitions
                        (source, facility, system, field, prev_state, new_state, change_kind, msg_kind,
                         source_time, received_at, detail, transition_key)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT (transition_key) DO NOTHING""",
                              (r["source"], r["facility"], r["system"], r["field"], r["prev_state"],
                               r["new_state"], r["change_kind"], r["msg_kind"], r["source_time"],
                               r["received_at"], r["detail"], r["transition_key"]))
            for r in rows:
                _state[(source, facility, r["field"])] = (r["new_state"], source_time)
            if source in _EPISODE_SOURCES:      # 2026-12-12 (spec v4 0103): failures also become episodes
                try:
                    from common import nas_infra
                    nas_infra.episodes_from_transitions(rows)
                except Exception as e:   # noqa: BLE001 -- the transition is stored; the episode is best effort
                    log.warning("nas_status: episode fold for %s failed: %s", source, type(e).__name__)
            return rows
        except Exception as e:
            # state may now disagree with the table: forget it and re-seed on the next call
            _state.clear()
            _seeded.clear()
            log.warning("nas_status: storing %s transitions for %s failed: %s", source, facility, e)
            return []


def get_transitions(since: float, source: str | None = None, facility: str | None = None,
                    limit: int = 500) -> list[dict]:
    """Read helper: transitions received at or after `since` (epoch), newest first."""
    from common import db
    sql = ("SELECT source, facility, system, field, prev_state, new_state, change_kind, msg_kind, "
           "source_time, received_at, detail FROM nas_status_transitions WHERE received_at >= ?")
    args: list = [since]
    if source:
        sql += " AND source = ?"
        args.append(source)
    if facility:
        sql += " AND facility = ?"
        args.append(facility)
    sql += " ORDER BY received_at DESC, id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 5000)))
    with db.conn() as c:
        _ensure(c)
        return [dict(r) for r in c.execute(sql, tuple(args)).fetchall()]


def _reset_for_tests() -> None:
    with _lock:
        _state.clear()
        _seeded.clear()
