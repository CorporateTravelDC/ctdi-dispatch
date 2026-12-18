"""2026-12-16 root-cause fixes: the semantic compile, the knowledge graph's stale input, the backup catch-up loop.

Semantic compile (no successful compile from 12-14 11:41Z): the causal setup read whole tables (flight_events is 7.3 GB)
and filtered them in Python while the transaction sat idle past the 10-min limit; the geometry lookup read each flight
number's whole history. Synthetic rows only (Q-mark style identifiers, no real flight numbers or places).
"""
from __future__ import annotations

import importlib
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from second_brain.semantic import compile as sc  # noqa: E402


def _events_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE flight_ooooi_times (airline TEXT, flight_num TEXT, airline_out_time TEXT, airline_off_time TEXT,
                                         airline_on_time TEXT, airline_in_time TEXT, updated_at REAL);
        CREATE TABLE flight_events (airline TEXT, flight_num TEXT, departure_time REAL, arrival_time REAL,
                                    updated_at REAL, position_lat REAL, position_lon REAL,
                                    origin TEXT, destination TEXT);
        CREATE TABLE fdps_diversion_continuations (callsign TEXT, diversion_detected_at TEXT);
        CREATE TABLE train_events (train_number TEXT, scheduled_time TEXT, estimated_time TEXT, fetched_at REAL);
    """)
    return conn


def _brute_force(conn, window_days):
    """The pre-fix reads: every row, filtered by the same cutoff in Python."""
    cutoff = time.time() - window_days * 86400
    out = {}
    for r in conn.execute("SELECT * FROM flight_ooooi_times"):
        for col, kind in (("airline_out_time", "out"), ("airline_off_time", "off"),
                          ("airline_on_time", "on"), ("airline_in_time", "in")):
            ts = sc._parse_event_ts(r[col])
            if ts and ts >= cutoff:
                out.setdefault(f"flight:{r['airline']}{r['flight_num']}", []).append((ts, kind))
    for r in conn.execute("SELECT * FROM flight_events"):
        for col, kind in (("departure_time", "dep"), ("arrival_time", "arr")):
            ts = sc._parse_event_ts(r[col])
            if ts and ts >= cutoff:
                out.setdefault(f"flight:{r['airline']}{r['flight_num']}", []).append((ts, kind))
    for r in conn.execute("SELECT * FROM train_events"):
        ts = sc._parse_event_ts(r["estimated_time"]) or sc._parse_event_ts(r["scheduled_time"])
        if ts and ts >= cutoff:
            out.setdefault(f"train:{r['train_number']}", []).append((ts, "train_stop"))
    for v in out.values():
        v.sort()
    return out


def test_event_times_window_in_sql_gives_the_same_answer_as_the_full_read():
    conn = _events_db()
    now = time.time()
    day = 86400
    for age_days, upd in ((2, 2), (40, 40), (5, None)):        # in window, long gone, never stamped
        t = datetime.fromtimestamp(now - age_days * day, timezone.utc).isoformat()
        conn.execute("INSERT INTO flight_ooooi_times VALUES (?,?,?,?,?,?,?)",
                     ("QQQ", str(100 + age_days), t, None, None, None,
                      None if upd is None else now - upd * day))
    for age_days in (1, 3, 45, 60):
        conn.execute("INSERT INTO flight_events (airline, flight_num, departure_time, arrival_time, updated_at, "
                     "position_lat, position_lon) VALUES (?,?,?,?,?,?,?)",
                     ("QQQ", str(200 + age_days), now - age_days * day, now - age_days * day + 3600,
                      now - age_days * day, None, None))
    for age_days in (1, 50):
        t = datetime.fromtimestamp(now - age_days * day, timezone.utc).isoformat()
        conn.execute("INSERT INTO train_events VALUES (?,?,?,?)", ("QQQ123", t, None, now - age_days * day))
    conn.commit()

    got = sc._entity_event_times(conn, 30)
    assert got == _brute_force(conn, 30)
    assert "flight:QQQ203" in got and "flight:QQQ245" not in got and "flight:QQQ140" not in got
    assert "flight:QQQ105" in got                   # NULL updated_at is never dropped by the SQL bound


def test_flight_lookup_is_bounded_to_the_gate_and_gives_the_same_answer():
    conn = _events_db()
    note = time.time() - 10 * 86400
    gate = sc._FLIGHT_INSTANCE_GATE_SECONDS
    rows = [(note - 3600, 1.0, 2.0), (note + 600, 3.0, 4.0), (note - 30 * 86400, 9.0, 9.0)]
    for upd, lat, lon in rows:
        conn.execute("INSERT INTO flight_events (airline, flight_num, departure_time, arrival_time, updated_at, "
                     "position_lat, position_lon) VALUES (?,?,?,?,?,?,?)", ("QQQ", "1", None, None, upd, lat, lon))
    conn.execute("INSERT INTO flight_events (airline, flight_num, departure_time, arrival_time, updated_at, "
                     "position_lat, position_lon) VALUES (?,?,?,?,?,?,?)", ("QQQ", "2", None, None, note + gate + 60, 5.0, 6.0))
    assert sc._lookup_flight_position(conn, "QQQ", "1", note) == (3.0, 4.0)     # nearest inside the gate
    assert sc._lookup_flight_position(conn, "QQQ", "2", note) is None           # nearest is outside the gate
    assert sc._lookup_flight_position(conn, "QQQ", "3", note) is None


def test_pulse_touches_at_most_once_per_interval(monkeypatch):
    calls = []

    class C:
        def execute(self, sql):
            calls.append(sql)
            return self

        def fetchone(self):
            return (1,)

    clock = [100.0]
    monkeypatch.setattr(sc.time, "monotonic", lambda: clock[0])
    p = sc._Pulse(C(), every=60)
    for _ in range(1000):
        p()
    assert calls == []
    clock[0] += 61
    p(); p()
    assert calls == ["SELECT 1"]


def test_valid_pairs_postgres_path_uses_a_loose_index_scan_and_sqlite_is_unchanged():
    src = (ROOT / "src/second_brain/semantic/compile.py").read_text()
    body = src.split("def _valid_flight_pairs", 1)[1].split("\ndef ", 1)[0]
    assert "WITH RECURSIVE" in body and "(airline, flight_num) > (t.airline, t.flight_num)" in body
    conn = _events_db()
    for a, n in (("QQQ", "1"), ("QQQ", "1"), ("QQQ", "7"), (None, "9")):
        conn.execute("INSERT INTO flight_events (airline, flight_num) VALUES (?,?)", (a, n))
    assert sc._valid_flight_pairs(conn) == {("QQQ", "1"), ("QQQ", "7")}


def test_the_geometry_index_is_built_concurrently_by_pg_maintenance():
    sh = (ROOT / "scripts/pg-maintenance.sh").read_text()
    assert '"idx_flight_events_num_updated|flight_events|public.flight_events (airline, flight_num, updated_at)"' in sh


def test_graph_fails_on_stale_semantic_input(monkeypatch):
    bg = importlib.import_module("second_brain.knowledge_graph.build_graph")
    now = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert bg.semantic_staleness_hours({}, now) is None
    assert bg.semantic_staleness_hours({"semantic_compiled_at": "2026-12-14T11:41:00Z"}, now) > 13
    assert bg.semantic_staleness_hours({"semantic_compiled_at": "2026-12-16T05:00:00+00:00"}, now) == 7.0
    monkeypatch.setenv("SEMANTIC_STALE_HOURS", "bogus")
    assert bg._stale_limit_hours() == bg.SEMANTIC_STALE_HOURS_DEFAULT
    src = (ROOT / "src/second_brain/knowledge_graph/build_graph.py").read_text()
    assert "STALE semantic input" in src and "return 2" in src.split("def main", 1)[1]


def test_backup_compacts_only_after_a_prune_and_skips_the_root_only_report():
    sh = (ROOT / "scripts/backup/ctdi-backup.sh").read_text()
    prune = sh.index("borg prune --keep-daily")
    assert sh.index('touch "${STATE}/compact-pending"', prune) > prune
    rel = sh.split("local_release() {", 1)[1].split("\n}\n", 1)[0]
    assert rel.index('[[ ! -e "${STATE}/compact-pending" ]]') < rel.index("borg compact; then")
    assert rel.index('rm -f "${STATE}/compact-pending"') > rel.index("borg compact; then")
    assert "--exclude /var/lib/corporatetraveldc/device-access-firewall.json" in sh
