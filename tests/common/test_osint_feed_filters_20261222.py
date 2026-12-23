"""2026-12-22: the OSINT feed filters on scope type and item age.

The runner Events tile read one newest-first page of 150 items. The two busy scopes filled that page in about a
day, so the events panel showed 2 items and market intel 10 of 43. osint_get_feed now takes scope_types,
exclude_scope_types and max_age_s, so each panel reads its own page. Synthetic rows on an in-memory SQLite
database; example.com URLs only."""
from __future__ import annotations

import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from common import db  # noqa: E402

DAY = 86400.0


def _fixture(monkeypatch):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE osint_scopes (id INTEGER PRIMARY KEY, label TEXT, scope_type TEXT);
        CREATE TABLE osint_items (id INTEGER PRIMARY KEY, scope_id INTEGER, title TEXT, url TEXT,
                                  score INTEGER, published_at REAL, ingested_at REAL);
    """)
    c.executemany("INSERT INTO osint_scopes VALUES (?,?,?)",
                  [(1, "Busy general", "geo"), (2, "Busy EP", "ep_threat"),
                   (3, "Example summit", "event"), (4, "Market", "market_intel")])
    now = time.time()
    rows, n = [], 0
    for scope_id, count in ((1, 40), (2, 40)):          # the busy scopes, all newer than the quiet ones
        for k in range(count):
            n += 1
            rows.append((n, scope_id, f"busy {n}", "https://example.com/a", 5, now - 60 * k, now - 60 * k))
    rows += [(900, 3, "event recent", "https://example.com/e1", 5, now - 5 * DAY, now - 3 * DAY),
             (901, 3, "event old", "https://example.com/e2", 5, now - 900 * DAY, now - 4 * DAY),
             (902, 4, "market one", "https://example.com/m1", 6, now - 2 * DAY, now - 2 * DAY),
             (903, 3, "event low score", "https://example.com/e3", 2, now - 1 * DAY, now - 1 * DAY)]
    c.executemany("INSERT INTO osint_items VALUES (?,?,?,?,?,?,?)", rows)

    @contextmanager
    def fake_conn():
        yield c
    monkeypatch.setattr(db, "conn", fake_conn)
    return c


def test_one_shared_page_starves_the_quiet_scopes(monkeypatch):
    _fixture(monkeypatch)
    page = db.osint_get_feed(min_score=4, limit=50)
    assert {r["scope_type"] for r in page} == {"geo", "ep_threat"}    # the failure the tile showed


def test_scope_types_reads_one_panel(monkeypatch):
    _fixture(monkeypatch)
    rows = db.osint_get_feed(min_score=4, limit=50, scope_types=["event"])
    assert [r["title"] for r in rows] == ["event recent", "event old"]
    rows = db.osint_get_feed(min_score=4, limit=50, scope_types=["market_intel", "event"])
    assert {r["scope_type"] for r in rows} == {"event", "market_intel"}


def test_exclude_scope_types_reads_the_catch_all_panel(monkeypatch):
    _fixture(monkeypatch)
    rows = db.osint_get_feed(min_score=4, limit=200, exclude_scope_types=["ep_threat", "event", "market_intel"])
    assert {r["scope_type"] for r in rows} == {"geo"} and len(rows) == 40


def test_max_age_drops_an_old_article_by_its_published_time(monkeypatch):
    _fixture(monkeypatch)
    rows = db.osint_get_feed(min_score=4, limit=50, scope_types=["event"], max_age_s=60 * DAY)
    assert [r["title"] for r in rows] == ["event recent"]           # ingested 3 days ago, published 900 days ago


def test_min_score_and_limit_still_apply(monkeypatch):
    _fixture(monkeypatch)
    assert "event low score" not in {r["title"] for r in db.osint_get_feed(min_score=4, scope_types=["event"])}
    assert len(db.osint_get_feed(min_score=0, limit=3)) == 3
    assert [r["id"] for r in db.osint_get_feed(scope_id=4, min_score=0)] == [902]
