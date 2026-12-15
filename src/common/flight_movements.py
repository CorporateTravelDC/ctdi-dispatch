"""common.flight_movements -- actual takeoffs and landings, every flight TFMS carries (NAS tripwire spec v4, 2026-12-14).

WHY: the departure-collapse tripwire counted flight_events rows with a departure time in the last 30 min, and 88% of
those rows have no departure time at all, so the count was thin and noisy (a false NAS WATCH at 04:31 ET on 12-14).
flight_ooooi_times is not the answer either: TFMS's airlineOut/Off/On/InTime are the airline's times, revised as the
flight goes (one regional's wheels-off read 11:26, 11:29 and 11:43Z before it flew at 11:29Z), so a stopped flight
keeps a past estimate and would count as departed.

TFMS's departureInformation / arrivalInformation messages carry timeOfDeparture / timeOfArrival with
estimated="true|false". Only estimated="false" is kept here: the actual takeoff or landing. The parser used them for
watched flights only and dropped the rest; it now records every one before its watchlist check.

flight_movements: one row per (gufi, phase), phase 'dep' or 'arr', the actual time, origin and destination. A
repeat of the same message updates the row (never double-counts). Kept RETENTION_DAYS (the tripwire's trailing
window is 7). Postgres: pg_schema/0107_flight_movements.sql; _ensure() is the SQLite twin (tests only).
"""
from __future__ import annotations

import datetime as dt
import logging
import time

log = logging.getLogger(__name__)

RETENTION_DAYS = 14
_FUTURE_SLACK_S = 15 * 60          # an "actual" time this far ahead of now is bad data
_PAST_LIMIT_S = 2 * 86400          # a late replay older than this is not news for the tripwire
PHASES = ("dep", "arr")


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0107_flight_movements.sql
    c.execute("""CREATE TABLE IF NOT EXISTS flight_movements (
        gufi TEXT NOT NULL, phase TEXT NOT NULL, at REAL NOT NULL, origin TEXT, destination TEXT,
        recorded_at REAL NOT NULL, PRIMARY KEY (gufi, phase))""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_flight_movements_phase_at ON flight_movements (phase, at)")


def parse_time(text: str | None) -> float | None:
    """Epoch seconds from TFMS's ISO time ('2026-12-14T11:29:00Z'); None when absent or unreadable."""
    if not text:
        return None
    try:
        t = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


def record(gufi: str | None, phase: str, time_text: str | None, estimated: bool,
           origin: str | None = None, destination: str | None = None, now: float | None = None) -> bool:
    """Store one actual takeoff ('dep') or landing ('arr'). Estimates, unreadable or implausible times and rows
    without a GUFI are skipped. Returns True when stored. Never raises (the feed must keep flowing)."""
    try:
        if estimated or not gufi or phase not in PHASES:
            return False
        at = parse_time(time_text)
        now = time.time() if now is None else now
        if at is None or at > now + _FUTURE_SLACK_S or at < now - _PAST_LIMIT_S:
            return False
        from common import db
        with db.conn() as c:
            _ensure(c)
            c.execute("""INSERT INTO flight_movements (gufi, phase, at, origin, destination, recorded_at)
                         VALUES (?, ?, ?, ?, ?, ?)
                         ON CONFLICT (gufi, phase) DO UPDATE SET at = excluded.at, recorded_at = excluded.recorded_at,
                             origin = COALESCE(excluded.origin, flight_movements.origin),
                             destination = COALESCE(excluded.destination, flight_movements.destination)""",
                      (gufi, phase, at, (origin or "").upper() or None, (destination or "").upper() or None, now))
        return True
    except Exception as e:   # noqa: BLE001
        log.warning("flight movements: not recorded (%s)", type(e).__name__)
        return False


def counts(c, now: float, window_s: float) -> tuple[int, int]:
    """(actual takeoffs, actual landings) with a time in [now - window_s, now]; the (phase, at) index bounds it."""
    _ensure(c)
    out = {"dep": 0, "arr": 0}
    for r in c.execute("SELECT phase, COUNT(*) AS n FROM flight_movements WHERE at >= ? AND at <= ? GROUP BY phase",
                       (now - window_s, now)).fetchall():
        out[r["phase"]] = int(r["n"])
    return out["dep"], out["arr"]


def prune(c, now: float) -> int:
    """Drop rows older than RETENTION_DAYS; returns the count removed."""
    _ensure(c)
    cur = c.execute("DELETE FROM flight_movements WHERE at < ?", (now - RETENTION_DAYS * 86400,))
    return int(cur.rowcount or 0)
