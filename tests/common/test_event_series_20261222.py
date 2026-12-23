"""2026-12-22: events detected from the intel feeds, grouped by series (common/event_series.py, pg_schema/0109).

The 19 fixed 2026 event scopes matched 4 items, and osint_items keeps 30 days. The builder finds event names in
every OSINT item, groups editions into one series, copies each mention for 400 days, and gives it a lifecycle stage
and a highlight reason. Synthetic names ("Example Summit", "Examplecorp") and example.com URLs only; an in-memory
SQLite database built by the SQLite twin db.init_db_v55."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from common import db, event_series as es  # noqa: E402

DAY = 86400.0
NOW = 1798000000.0          # 2026-12-23T04:26:40Z, fixed so the month and quarter counts are stable


# ── detection ──────────────────────────────────────────────────────────

def test_editions_of_one_event_share_a_series_key():
    assert es.series_key("Example Summit 2026") == es.series_key("Example Summit 2027") == "example summit"
    assert es.series_key("105th Annual Example Conference") == "example conference"
    assert es.series_key("EXA26") == es.series_key("EXA27") == "exa"


def test_find_events_reads_names_years_and_acronyms():
    found = es.find_events("Save the Date: The Example Summit 2027 returns to Washington, D.C.")
    assert [(e["name"], e["year"]) for e in found] == [("Example Summit 2027", 2027)]
    found = es.find_events("Sample Forum on Cities opens; EXA26 dates set")
    assert {e["key"] for e in found} == {"sample forum", "exa"}
    assert next(e for e in found if e["key"] == "exa")["year"] == 2026


def test_find_events_ignores_bare_words_and_short_acronyms():
    assert es.find_events("Summit talks stall") == []
    assert es.find_events("FY26 budget week") == []
    assert es.find_events("Annual Week") == []


def test_the_stage_rules_apply_in_order():
    assert es.stage_of("Example Summit postponed; registration open again") == "date_change"
    assert es.stage_of("Registration open for Example Summit") == "registration_open"
    assert es.stage_of("Example Summit announces keynote speakers") == "speakers"
    assert es.stage_of("Save the date for Example Summit") == "save_the_date"
    assert es.stage_of("Highlights from Example Summit") == "post_event"
    assert es.stage_of("Example Summit") == "mention"


def test_local_terms():
    assert es.is_local("held in Arlington next spring")
    assert es.is_local("Washington, D.C. hosts")
    assert not es.is_local("held in a far city")


# ── highlight ─────────────────────────────────────────────────────────

def _state(tmp_path, cutoff_ok=True):
    day = time.strftime("%Y-%m-%d", time.gmtime(NOW - (2 if cutoff_ok else 30) * DAY))
    state = {"aviation": {
        "examplecorp": {"display": "Examplecorp", "status": "novel_pending", "mentions": [
            {"date": day, "signal_type": "first_mover_jv"}]},
        "sampleco": {"display": "Sampleco", "status": "promoted", "promoted": True,
                     "promoted_at": day + "T00:00:00+00:00", "mentions": [{"date": day, "signal_type": "routine"}]},
        "oldco": {"display": "Oldco", "status": "sub_threshold", "mentions": [{"date": day, "signal_type": "routine"}]},
    }}
    p = tmp_path / "tracker.json"
    p.write_text(json.dumps(state))
    return str(p)


def test_entity_signals_from_the_tracker_state(tmp_path):
    sig = es.load_entity_signals(_state(tmp_path), NOW)
    assert sig == {"examplecorp": "first_mover", "sampleco": "auto_promoted"}
    assert es.load_entity_signals(str(tmp_path / "missing.json"), NOW) == {}


def test_highlight_reasons(tmp_path):
    sig = es.load_entity_signals(_state(tmp_path), NOW)
    assert es.highlight_of("Examplecorp to sponsor Example Summit", 3, "", sig, set()) == (True, "first_mover: examplecorp")
    assert es.highlight_of("Example Summit", 3, "https://example.com/p", {}, {"https://example.com/p"}) == (True, "newsdesk_pick")
    assert es.highlight_of("Example Summit", 7, "", {}, set()) == (True, "push_threshold: score 7")
    assert es.highlight_of("Example Summit", 6, "", {}, set()) == (False, "")


# ── the pass on a database ────────────────────────────────────────────

def _db(monkeypatch):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("""
        CREATE TABLE osint_scopes (id INTEGER PRIMARY KEY, label TEXT, scope_type TEXT, event_name TEXT,
                                   genre TEXT, enabled INTEGER);
        CREATE TABLE osint_items (id INTEGER PRIMARY KEY, scope_id INTEGER, title TEXT, url TEXT, source_name TEXT,
                                  published_at REAL, ingested_at REAL, score INTEGER, narrative TEXT);
    """)

    @contextmanager
    def fake_conn():
        yield c
    monkeypatch.setattr(db, "conn", fake_conn)
    db.init_db_v55()
    return c


def _items(c, rows):
    c.executemany("INSERT INTO osint_items (id, scope_id, title, url, source_name, published_at, ingested_at, score,"
                  " narrative) VALUES (?,?,?,?,?,?,?,?,?)", rows)


def test_run_pass_groups_editions_and_keeps_operator_series(monkeypatch, tmp_path):
    c = _db(monkeypatch)
    c.executemany("INSERT INTO osint_scopes VALUES (?,?,?,?,?,?)",
                  [(1, "General", "geo", "", "", 1), (2, "Sample Gala 2026", "event", "Sample Gala 2026", "gala", 1)])
    _items(c, [
        (1, 1, "Save the date: Example Summit 2026 in Arlington", "https://example.com/1", "Example News",
         NOW - 380 * DAY, NOW - 380 * DAY, 5, ""),
        (2, 1, "Example Summit 2027 registration open", "https://example.com/2", "Example News",
         NOW - 3 * DAY, NOW - 3 * DAY, 5, ""),
        (3, 1, "Example Summit 2027 announces keynote speakers", "https://example.com/3", "Example Wire",
         NOW - 1 * DAY, NOW - 1 * DAY, 7, ""),
        (4, 2, "Tickets on sale for the gala", "https://example.com/4", "Example Wire", NOW - 2 * DAY, NOW - 2 * DAY, 4, ""),
        (5, 1, "Council budget vote", "https://example.com/5", "Example News", NOW - 2 * DAY, NOW - 2 * DAY, 6, ""),
    ])
    out = es.run_pass(now=NOW, entity_state_path=str(tmp_path / "none.json"), snapshot_path=str(tmp_path / "none"))
    assert out["items"] == 5 and out["mentions"] == 4
    series = {r["series_key"]: dict(r) for r in c.execute("SELECT * FROM event_series")}
    assert set(series) == {"example summit", "sample gala"}
    assert series["sample gala"]["origin"] == "operator" and series["example summit"]["origin"] == "detected"
    years = sorted(r["edition_year"] for r in c.execute(
        "SELECT edition_year FROM event_editions WHERE series_id=?", (series["example summit"]["id"],)))
    assert years == [2026, 2027]
    stages = {r["url"]: (r["stage"], r["highlight_reason"]) for r in c.execute("SELECT * FROM event_mentions")}
    assert stages["https://example.com/2"] == ("registration_open", "")
    assert stages["https://example.com/3"] == ("speakers", "push_threshold: score 7")
    assert stages["https://example.com/4"][0] == "registration_open"     # operator scope item with no event name
    # a rerun adds nothing
    again = es.run_pass(now=NOW, entity_state_path=str(tmp_path / "none.json"), snapshot_path=str(tmp_path / "none"))
    assert again["mentions"] == 0 and c.execute("SELECT COUNT(*) FROM event_mentions").fetchone()[0] == 4


def test_mentions_outlive_the_osint_prune_and_expire_at_400_days(monkeypatch, tmp_path):
    c = _db(monkeypatch)
    c.execute("INSERT INTO osint_scopes VALUES (1, 'General', 'geo', '', '', 1)")
    _items(c, [(1, 1, "Example Summit 2026 recap", "https://example.com/1", "X", NOW - 40 * DAY, NOW - 40 * DAY, 5, "")])
    es.run_pass(now=NOW, entity_state_path=str(tmp_path / "n"), snapshot_path=str(tmp_path / "n"))
    c.execute("DELETE FROM osint_items")                                  # what osint_prune_items does at 30 days
    es.run_pass(now=NOW + 300 * DAY, entity_state_path=str(tmp_path / "n"), snapshot_path=str(tmp_path / "n"))
    assert c.execute("SELECT COUNT(*) FROM event_mentions").fetchone()[0] == 1
    es.run_pass(now=NOW + 361 * DAY, entity_state_path=str(tmp_path / "n"), snapshot_path=str(tmp_path / "n"))
    assert c.execute("SELECT COUNT(*) FROM event_mentions").fetchone()[0] == 0


def test_newsdesk_picks_become_highlighted_mentions(monkeypatch, tmp_path):
    c = _db(monkeypatch)
    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps({"newsdesk": [{"date": "2026-12-20", "line": "Sample Forum 2027 sets new dates",
                                              "link": "https://example.com/nd", "source": "Example", "lane": "x"}]}))
    out = es.run_pass(now=NOW, entity_state_path=str(tmp_path / "n"), snapshot_path=str(snap))
    assert out["mentions"] == 1
    r = dict(c.execute("SELECT * FROM event_mentions").fetchone())
    assert (r["source_kind"], r["stage"], r["highlight_reason"]) == ("newsdesk", "date_change", "newsdesk_pick")


# ── tiles ─────────────────────────────────────────────────────────────

def test_tiles_have_a_timeline_trends_and_cross_links(monkeypatch, tmp_path):
    c = _db(monkeypatch)
    c.execute("INSERT INTO osint_scopes VALUES (1, 'General', 'geo', '', '', 1)")
    _items(c, [
        (1, 1, "Save the date: Example Summit 2026 in Arlington", "https://example.com/1", "X", NOW - 380 * DAY, NOW - 380 * DAY, 5, ""),
        (2, 1, "Example Summit 2027 registration open", "https://example.com/2", "X", NOW - 3 * DAY, NOW - 3 * DAY, 5, ""),
        (3, 1, "Example Summit 2027 announces keynote speakers", "https://example.com/3", "X", NOW - 1 * DAY, NOW - 1 * DAY, 7, ""),
    ])
    es.run_pass(now=NOW, entity_state_path=str(tmp_path / "n"), snapshot_path=str(tmp_path / "n"))
    rows = [dict(r) for r in c.execute("SELECT * FROM event_mentions")]
    series = [dict(r) for r in c.execute("SELECT * FROM event_series")]
    eds = [dict(r) for r in c.execute("SELECT * FROM event_editions")]
    related = [{"title": "Example Summit organisers add a second hall", "url": "https://example.com/r",
                "source_name": "X"}]
    articles = [{"title": "What an Example Summit week means for a car service", "description": "",
                 "kicker": "", "canonical_url": "https://example.com/a"}]
    (t,) = es.build_tiles(rows, series, eds, related, articles, now=NOW)
    assert [e["year"] for e in t["editions"]] == [2026, 2027]
    assert [(s["year"], s["stage"]) for s in t["timeline"]] == [(2026, "save_the_date"), (2027, "registration_open"),
                                                              (2027, "speakers")]
    assert t["stage"] == "speakers" and t["local"] is True
    assert t["trends"]["mom"] == {"this": 2, "last": 0}                 # both 2027 mentions are in December 2026
    assert t["trends"]["yoy"]["this"] == 2 and t["trends"]["yoy"]["last"] == 1
    assert t["highlights"] == [{"title": "Example Summit 2027 announces keynote speakers",
                                "url": "https://example.com/3", "why": "push_threshold: score 7"}]
    assert t["related"][0]["url"] == "https://example.com/r"
    assert t["articles"][0]["url"] == "https://example.com/a" and "example" in t["articles"][0]["why"]


def test_the_migration_and_its_twin_define_the_same_tables():
    root = Path(__file__).resolve().parents[2]
    sql = (root / "src/common/pg_schema/0109_event_series.sql").read_text()
    for t in ("event_series", "event_editions", "event_mentions"):
        assert f"CREATE TABLE IF NOT EXISTS {t}" in sql
    from common import db_backend
    assert {"event_series", "event_editions", "event_mentions"} <= db_backend.PG_TABLES
