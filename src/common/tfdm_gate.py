"""common.tfdm_gate -- arrival gate pressure from TFDM (operator 2026-12-14).

TFDM's arrival records carry no gate or stand (tag census 2026-12-13: 1.15 M flight records, none), but they do carry
predictedGateConflict, the ramp region the arrival is heading for (predicted/actualArrivalSpot@spotRegion) and TFDM's own
taxi-in estimates (runway to ramp, ramp to gate). This module keeps them per airline, airport and ramp region so the
platform can answer when and where an airline runs short of gates, and how that lines up with ground delays, ground
stops, weather and cascades (the analysis reads these tables with nas_programs, nas_disruption_events and
metar_history; it is a later step).

What is stored, and what is not:
  * Only the DESTINATION aerodrome's own publication of an arrival (the same rule as the arrival stand), and only
    airline-style callsigns (three letters, then digits): private and FBO traffic is never stored, as with every
    withheld default. No callsign, registration, address or leg key is stored; a conflict episode is keyed by a
    salted hash of its stable fields (aerodrome, callsign, TFDM id or scheduled off-block), never a timestamp.
  * tfdm_gate_conflicts: one row per conflict EPISODE (opened when TFDM first predicts a conflict for that arrival,
    closed when a later record no longer does).
  * tfdm_arrival_hours: per UTC hour of TFDM's estimated runway arrival (else the hour it was first seen), airport,
    carrier and ramp region: arrivals seen, conflict episodes opened, and the sum/count of TFDM's FIRST taxi-in
    estimates (total and ramp). Counters live in memory and are flushed every FLUSH_S; a restart loses at most that.
Never raises into the feed handler.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict

log = logging.getLogger("common.tfdm_gate")

FLUSH_S = float(os.environ.get("TFDM_GATE_FLUSH_S", "300"))
_SEEN_MAX = 200_000                       # arrivals remembered (first-sight dedupe + open episodes)
_AIRLINE_CS = re.compile(r"^([A-Z]{3})(\d{1,4})[A-Z]?$")
_SALT = os.environ.get("TFDM_GATE_KEY_SALT", "tfdm-gate-v1")

_lock = threading.Lock()
_seen: "OrderedDict[str, dict]" = OrderedDict()      # event key hash -> {"conflict": bool, "hour": int}
_hours: dict[tuple, list] = {}                         # (hour_epoch, airport, carrier, region) -> [arr, conf, tsum, tn, rsum, rn]
_last_flush = time.monotonic()


def carrier_of(callsign: str | None) -> str | None:
    m = _AIRLINE_CS.match((callsign or "").strip().upper())
    return m.group(1) if m else None


def event_hash(rec: dict) -> str:
    stable = "|".join(str(rec.get(k) or "") for k in ("aerodrome", "callsign", "tfdm_id", "sched_off_block"))
    return hashlib.sha256(f"{_SALT}|{stable}".encode()).hexdigest()[:24]


def _hour_of(rec: dict, now: float) -> int:
    from common.flight_instance import to_epoch
    t = None
    try:
        t = to_epoch(rec.get("runway_arrival_estimated")) if rec.get("runway_arrival_estimated") else None
    except Exception:
        t = None
    return int((t or now) // 3600 * 3600)


def _ensure(c) -> None:
    from common import db_backend
    if db_backend.backend() == "postgres":
        return                                                     # pg_schema/0105_tfdm_gate.sql
    c.execute("""CREATE TABLE IF NOT EXISTS tfdm_gate_conflicts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, episode_key TEXT NOT NULL, airport TEXT NOT NULL, carrier TEXT NOT NULL,
        spot_region TEXT, opened_at REAL NOT NULL, closed_at REAL, runway_eta REAL, taxi_in_total_s INTEGER,
        taxi_in_ramp_s INTEGER, UNIQUE (episode_key, opened_at))""")
    c.execute("""CREATE TABLE IF NOT EXISTS tfdm_arrival_hours (
        hour_utc REAL NOT NULL, airport TEXT NOT NULL, carrier TEXT NOT NULL, spot_region TEXT NOT NULL,
        arrivals INTEGER NOT NULL DEFAULT 0, conflicts INTEGER NOT NULL DEFAULT 0,
        taxi_in_total_sum INTEGER NOT NULL DEFAULT 0, taxi_in_total_n INTEGER NOT NULL DEFAULT 0,
        taxi_in_ramp_sum INTEGER NOT NULL DEFAULT 0, taxi_in_ramp_n INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (hour_utc, airport, carrier, spot_region))""")


def observe(rec: dict, now: float | None = None) -> str | None:
    """Fold one destination-published arrival record in. Returns what happened (for tests and logs):
    None (not stored), 'seen', 'opened', 'closed' or 'unchanged'. Never raises."""
    try:
        return _observe(rec, time.time() if now is None else now)
    except Exception as e:
        log.debug("tfdm gate: %s", type(e).__name__)
        return None


def _observe(rec: dict, now: float) -> str | None:
    carrier = carrier_of(rec.get("callsign"))
    airport = (rec.get("aerodrome") or "").upper()
    if not carrier or not airport:
        return None
    from common.flight_instance import airports_agree
    if airports_agree(airport, rec.get("destination_airport")) is not True:
        return None                                   # only the destination's own publication of the arrival
    key = event_hash(rec)
    region = rec.get("arrival_spot_region") or "-"
    conflict = rec.get("gate_conflict")
    result = "unchanged"
    open_row = close_row = None
    with _lock:
        st = _seen.get(key)
        if st is None:
            hour = _hour_of(rec, now)
            st = {"conflict": False, "hour": hour, "region": region}
            _seen[key] = st
            if len(_seen) > _SEEN_MAX:
                _seen.popitem(last=False)
            b = _hours.setdefault((hour, airport, carrier, region), [0, 0, 0, 0, 0, 0])
            b[0] += 1
            if rec.get("taxi_in_total_s") is not None:
                b[2] += int(rec["taxi_in_total_s"]); b[3] += 1
            if rec.get("taxi_in_ramp_s") is not None:
                b[4] += int(rec["taxi_in_ramp_s"]); b[5] += 1
            result = "seen"
        else:
            _seen.move_to_end(key)
        if conflict is True and not st["conflict"]:
            st["conflict"], st["opened_at"] = True, now
            b = _hours.setdefault((st["hour"], airport, carrier, st["region"]), [0, 0, 0, 0, 0, 0])
            b[1] += 1
            open_row = (key, airport, carrier, region if region != "-" else None, now, rec)
            result = "opened"
        elif conflict is not True and st["conflict"]:
            st["conflict"] = False
            close_row = (key, st.get("opened_at"), now)
            result = "closed"
    if open_row or close_row:
        _write_episode(open_row, close_row)
    _maybe_flush(now)
    return result


def _write_episode(open_row, close_row) -> None:
    from common import db
    from common.flight_instance import to_epoch
    with db.conn() as c:
        _ensure(c)
        if open_row:
            key, airport, carrier, region, at, rec = open_row
            eta = None
            try:
                eta = to_epoch(rec.get("runway_arrival_estimated")) if rec.get("runway_arrival_estimated") else None
            except Exception:
                eta = None
            c.execute("INSERT INTO tfdm_gate_conflicts (episode_key, airport, carrier, spot_region, opened_at, "
                      "runway_eta, taxi_in_total_s, taxi_in_ramp_s) VALUES (?,?,?,?,?,?,?,?) "
                      "ON CONFLICT (episode_key, opened_at) DO NOTHING",
                      (key, airport, carrier, region, at, eta, rec.get("taxi_in_total_s"), rec.get("taxi_in_ramp_s")))
        if close_row:
            key, opened, at = close_row
            c.execute("UPDATE tfdm_gate_conflicts SET closed_at = ? WHERE episode_key = ? AND closed_at IS NULL",
                      (at, key))


def _maybe_flush(now: float, force: bool = False) -> int:
    global _last_flush
    mono = time.monotonic()
    with _lock:
        if not force and mono - _last_flush < FLUSH_S:
            return 0
        _last_flush = mono
        rows = list(_hours.items())
        _hours.clear()
    if not rows:
        return 0
    try:
        from common import db
        with db.conn() as c:
            _ensure(c)
            for (hour, airport, carrier, region), b in rows:
                c.execute(
                    "INSERT INTO tfdm_arrival_hours (hour_utc, airport, carrier, spot_region, arrivals, conflicts, "
                    "taxi_in_total_sum, taxi_in_total_n, taxi_in_ramp_sum, taxi_in_ramp_n) VALUES (?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT (hour_utc, airport, carrier, spot_region) DO UPDATE SET "
                    "arrivals = tfdm_arrival_hours.arrivals + excluded.arrivals, "
                    "conflicts = tfdm_arrival_hours.conflicts + excluded.conflicts, "
                    "taxi_in_total_sum = tfdm_arrival_hours.taxi_in_total_sum + excluded.taxi_in_total_sum, "
                    "taxi_in_total_n = tfdm_arrival_hours.taxi_in_total_n + excluded.taxi_in_total_n, "
                    "taxi_in_ramp_sum = tfdm_arrival_hours.taxi_in_ramp_sum + excluded.taxi_in_ramp_sum, "
                    "taxi_in_ramp_n = tfdm_arrival_hours.taxi_in_ramp_n + excluded.taxi_in_ramp_n",
                    (hour, airport, carrier, region, *b))
        return len(rows)
    except Exception as e:
        log.warning("tfdm gate: hourly counters not flushed (%s); %d bucket(s) dropped", type(e).__name__, len(rows))
        return 0


def flush(now: float | None = None) -> int:
    """Write the in-memory hourly counters now (tests; shutdown)."""
    return _maybe_flush(time.time() if now is None else now, force=True)


def reset() -> None:
    global _last_flush
    with _lock:
        _seen.clear()
        _hours.clear()
        _last_flush = time.monotonic()
