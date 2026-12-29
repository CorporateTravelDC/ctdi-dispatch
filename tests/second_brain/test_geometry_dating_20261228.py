"""2026-12-28 (operator: geometry dating): a note's time is its front-matter `original_mtime` when it has one, so a
bulk rewrite (the front-matter backfills reset ~23,500 mtimes) no longer piles every note into one time window.
Synthetic identifiers only (TST drone ids), the same shapes as test_geometry_budget_20261227.py."""
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from second_brain.semantic import compile as sc  # noqa: E402

REWRITE = "Mon, 28 Dec 2026 05:00:00 GMT"            # one bulk-rewrite time for every note


def _fm(orig):
    return f'---\ntitle: t\ntitle_generated: true\noriginal_mtime: "{orig}"\n---\n'


def _index(with_original: bool, n=4):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("CREATE TABLE vault_documents (path TEXT,mtime TEXT,indexed_at TEXT);"
                    "CREATE TABLE vault_notes_fulltext (path TEXT,title TEXT,content TEXT);")
    for i in range(n):
        orig = f"Tue, {1 + 3 * i:02d} Sep 2026 10:00:00 GMT"          # 3 days apart: no time pair between them
        body = (_fm(orig) if with_original else "") + f"UAS ID TST{i:05d}"
        c.execute("INSERT INTO vault_documents VALUES (?,?,?)", (f"n{i}", REWRITE, "2026-12-28T05:00:00+00:00"))
        c.execute("INSERT INTO vault_notes_fulltext VALUES (?, '', ?)", (f"n{i}", body))
    sc._create_schema(c)
    return c


def _stub(monkeypatch):
    monkeypatch.setattr(sc, "_valid_flight_pairs", lambda c: set())
    monkeypatch.setattr(sc, "_known_station_codes", lambda c: {})
    monkeypatch.setattr(sc, "_lookup_drone_position", lambda *a: None)


def test_original_mtime_is_read_from_front_matter_only():
    assert sc._note_original_mtime(_fm("Tue, 11 Aug 2026 22:43:48 GMT") + "body") == "Tue, 11 Aug 2026 22:43:48 GMT"
    assert sc._note_original_mtime('no front matter\noriginal_mtime: "Tue, 11 Aug 2026 22:43:48 GMT"\n') is None
    assert sc._note_original_mtime('---\ntitle: t\n---\noriginal_mtime: "Tue, 11 Aug 2026 22:43:48 GMT"\n') is None
    assert sc._note_original_mtime('---\noriginal_mtime: "not a date"\n---\n') is None
    assert sc._note_original_mtime(None) is None


def test_resolve_prefers_original_mtime_and_falls_back():
    dt, s = sc._resolve_note_ts(REWRITE, None, "Tue, 11 Aug 2026 22:43:48 GMT")
    assert (dt.month, dt.day, s) == (8, 11, "Tue, 11 Aug 2026 22:43:48 GMT")
    dt, s = sc._resolve_note_ts(REWRITE, None, None)
    assert (dt.month, dt.day) == (12, 28)


def test_bulk_rewrite_no_longer_makes_time_pairs(monkeypatch):
    _stub(monkeypatch)
    assert sc.assign_geometry(_index(with_original=False), budget_s=600) == 4 * 3   # all in one window
    _stub(monkeypatch)
    assert sc.assign_geometry(_index(with_original=True), budget_s=600) == 0        # dated days apart


def test_instance_refs_carry_the_original_time(monkeypatch):
    _stub(monkeypatch)
    c = _index(with_original=True)
    sc.assign_geometry(c, budget_s=600)
    cols = [r[1] for r in c.execute("PRAGMA table_info(semantic_note_instance_refs)")]
    rows = [dict(zip(cols, r)) for r in c.execute("SELECT * FROM semantic_note_instance_refs")]
    assert rows and all("Sep 2026" in str(r.get("note_ts", "")) for r in rows)


def test_original_mtimes_map_reads_the_fulltext_table():
    c = _index(with_original=True, n=2)
    m = sc._original_mtimes(c)
    assert m == {"n0": "Tue, 01 Sep 2026 10:00:00 GMT", "n1": "Tue, 04 Sep 2026 10:00:00 GMT"}
