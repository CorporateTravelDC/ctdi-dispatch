"""analyze_flight_number_patterns (2026-12-12): counted in SQL over an explicit updated_at window, so the
transport-pattern digest no longer scans all of flight_events (statement timeouts 12-06, 12-09, 12-11)."""
from __future__ import annotations

from common import db

NOW = 1_795_060_000.0
D = 86400.0


def _row(fid, num, origin, dest, age_days):
    db.upsert_flight_event(fid, "UAL", num, origin, dest, None, None, None, "active",
                           None, None, None, None, "<flight/>")
    with db.conn() as c:
        c.execute("UPDATE flight_events SET updated_at = ? WHERE flight_id = ?", (NOW - age_days * D, fid))


def _init():
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()


def test_route_lock_counts_and_dominance():
    _init()
    for i in range(9):
        _row(f"r{i}", "1234", "KEWR", "KIAD", 1 + i)
    _row("r9", "1234", "KEWR", "KDCA", 2)
    out = db.analyze_flight_number_patterns(min_samples=5, dominance_threshold=0.85, now=NOW)
    lock = [x for x in out["route_locks"] if x["flight_num"] == "1234"]
    assert lock == [{"airline": "UAL", "flight_num": "1234", "origin": "KEWR", "destination": "KIAD",
                     "dominance": 0.9, "samples": 10}]
    assert out["block_histogram"]["UAL"]["1000-1999"] == 10


def test_rows_outside_the_window_are_not_counted():
    _init()
    for i in range(6):
        _row(f"w{i}", "4321", "KORD", "KIAD", 40 + i)      # all older than 30 days
    out = db.analyze_flight_number_patterns(now=NOW)
    assert not [x for x in out["route_locks"] if x["flight_num"] == "4321"]
    assert "4000-4999" not in out["block_histogram"].get("UAL", {})
    wide = db.analyze_flight_number_patterns(window_days=60, now=NOW)
    assert [x["samples"] for x in wide["route_locks"] if x["flight_num"] == "4321"] == [6]


def test_below_min_samples_is_not_a_lock():
    _init()
    for i in range(3):
        _row(f"m{i}", "777", "KBOS", "KIAD", 1)
    out = db.analyze_flight_number_patterns(min_samples=5, now=NOW)
    assert not [x for x in out["route_locks"] if x["flight_num"] == "777"]
    assert out["sample_window"] == "flight_events updated in the last 30d"


def test_batch_timeout_is_set_local_on_postgres_only(monkeypatch):
    """2026-12-13: the digest's GROUP BY gets a bounded per-transaction limit on Postgres; sqlite is untouched."""
    import pytest
    from common import db_backend
    seen = []
    class C:
        def execute(self, sql):
            seen.append(sql)
    monkeypatch.setattr(db_backend, "backend", lambda: "sqlite")
    assert db.batch_statement_timeout(C(), "15min") is False and seen == []
    monkeypatch.setattr(db_backend, "backend", lambda: "postgres")
    assert db.batch_statement_timeout(C(), "15min") is True
    assert seen == ["SET LOCAL statement_timeout = '15min'"]
    for bad in ("0", "15", "1h", "15min; DROP"):
        with pytest.raises(ValueError):
            db.batch_statement_timeout(C(), bad)
