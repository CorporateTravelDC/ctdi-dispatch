"""2026-12-27: the geometry phase has a wall-clock budget. Past it, its writes roll back to a savepoint, the phase
is reported as skipped, and the compile still commits. Synthetic identifiers only (TST drone ids, coordinates near
0,0), the same shapes as tests/second_brain/test_compile_memory_bounds.py."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from second_brain.semantic import compile as sc  # noqa: E402


def _index(n=6):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("CREATE TABLE vault_documents (path TEXT,mtime TEXT,indexed_at TEXT);"
                    "CREATE TABLE vault_notes_fulltext (path TEXT,title TEXT,content TEXT);")
    for i in range(n):
        at = "2026-10-01T00:00:00+00:00"
        c.execute("INSERT INTO vault_documents VALUES (?,?,?)", (f"n{i}", at, at))
        c.execute("INSERT INTO vault_notes_fulltext VALUES (?, '', ?)", (f"n{i}", f"UAS ID TST{i:05d}"))
    sc._create_schema(c)
    c.execute("INSERT INTO semantic_note_derivations VALUES ('keep','preceded_by','x','e','chronological')")
    return c


def _stub(monkeypatch):
    monkeypatch.setattr(sc, "_valid_flight_pairs", lambda c: set())
    monkeypatch.setattr(sc, "_known_station_codes", lambda c: {})
    monkeypatch.setattr(sc, "_lookup_drone_position", lambda *a: None)


def _geo_rows(c):
    return c.execute("SELECT COUNT(*) FROM semantic_note_derivations WHERE kind LIKE 'geometric%'").fetchone()[0]


def test_within_budget_writes_edges_and_reports_not_skipped(monkeypatch):
    _stub(monkeypatch)
    c = _index()
    assert sc.assign_geometry(c, budget_s=600) == 6 * 5
    assert sc.last_geometry_report == {"skipped": False}
    assert _geo_rows(c) == 30


def test_spent_budget_rolls_back_geometry_and_keeps_earlier_rows(monkeypatch, capsys):
    _stub(monkeypatch)
    monkeypatch.setattr(sc, "_GEOMETRY_CHECK_EVERY", 1)
    c = _index()
    ticks = iter(range(0, 10_000, 50))       # each clock read is 50 s later than the one before
    monkeypatch.setattr(sc.time, "monotonic", lambda: float(next(ticks)))
    assert sc.assign_geometry(c, budget_s=200) == 0
    assert sc.last_geometry_report["skipped"] is True
    assert "budget 200s spent" in sc.last_geometry_report["reason"]
    assert _geo_rows(c) == 0
    assert c.execute("SELECT COUNT(*) FROM semantic_note_instance_refs").fetchone()[0] == 0
    # Rows written before the savepoint survive the rollback.
    assert c.execute("SELECT COUNT(*) FROM semantic_note_derivations WHERE kind='chronological'").fetchone()[0] == 1
    assert "WARNING geometry skipped" in capsys.readouterr().err


def test_zero_budget_means_no_limit(monkeypatch):
    _stub(monkeypatch)
    monkeypatch.setattr(sc, "_GEOMETRY_CHECK_EVERY", 1)
    c = _index()
    ticks = iter(range(0, 10**9, 10_000))
    monkeypatch.setattr(sc.time, "monotonic", lambda: float(next(ticks)))
    assert sc.assign_geometry(c, budget_s=0) == 30
    assert sc.last_geometry_report == {"skipped": False}


def test_budget_env_override(monkeypatch):
    monkeypatch.delenv("SEMANTIC_GEOMETRY_BUDGET_S", raising=False)
    assert sc._geometry_budget_s() == 1200.0
    monkeypatch.setenv("SEMANTIC_GEOMETRY_BUDGET_S", "90")
    assert sc._geometry_budget_s() == 90.0
    monkeypatch.setenv("SEMANTIC_GEOMETRY_BUDGET_S", "not-a-number")
    assert sc._geometry_budget_s() == 1200.0


def test_densest_window_counts_facts_inside_one_window():
    f = lambda e: ("p", "drone", "TST00001", None, e, None, None, None, "")   # noqa: E731
    facts = [f(0), f(60), f(1700), f(1801), f(5000)]
    assert sc._densest_window(facts) == 3        # 0, 60 and 1700 s sit inside one 30-min window
    assert sc._densest_window([]) == 0


def test_compile_layer_commits_and_records_skip(monkeypatch, tmp_path):
    """End to end on the sqlite double: a skipped geometry phase still gives an ok run, with the skip in meta."""
    monkeypatch.setenv("CTDC_ALLOW_SQLITE_FOR_TESTS", "1")
    from second_brain.semantic import compile as sc2
    from common import db_backend
    monkeypatch.setattr(db_backend, "sqlite_allowed_for_tests", lambda: True)

    def skipping(conn):
        sc2.last_geometry_report.update(skipped=True, reason="budget 1s spent (stage=extract)")
        return 0
    for stage in ("assign_causal_associations", "assign_clusters"):
        monkeypatch.setattr(sc2, stage, lambda conn: 0)
    monkeypatch.setattr(sc2, "assign_geometry", skipping)
    db = tmp_path / "index.db"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE vault_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL,
            filename TEXT NOT NULL, category TEXT, size_bytes INTEGER,
            mtime TEXT, etag TEXT, indexed_at TEXT NOT NULL, tags TEXT,
            ingest_method TEXT, compile_status TEXT DEFAULT 'raw');
        CREATE VIRTUAL TABLE vault_notes_fulltext USING fts5(
            path UNINDEXED, title, content, tags, tokenize='porter');
    """)
    conn.commit()
    conn.close()
    r = sc2.compile_layer(db_path=str(db), sentinel_dir=str(tmp_path / "t"))
    assert r["geometry_skipped"].startswith("budget 1s spent")
    conn = sqlite3.connect(db)
    meta = dict(conn.execute("SELECT key, value FROM semantic_meta"))
    runs = conn.execute("SELECT ok FROM semantic_compile_runs").fetchall()
    conn.close()
    assert meta["geometry_skipped"].startswith("budget 1s spent")
    assert runs == [(1,)]
