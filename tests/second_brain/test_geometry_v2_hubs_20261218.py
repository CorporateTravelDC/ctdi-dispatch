"""2026-12-18: geometry v2, phase 1 -- hubs, links and pairs within a hub, written as their own index version.

Synthetic notes only. Flights use the fixture callsign family QQQ with made-up Q airport codes (no ICAO region
starts with Q); station codes and coordinates are public reference data, as in test_geometry_places_20261217.py."""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from second_brain.semantic import compile as sc  # noqa: E402

STATIONS = {"WAS": (38.8973, -77.0063), "NYP": (40.7506, -73.9935)}


def _db(notes, flights=()):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("CREATE TABLE vault_documents (path TEXT,mtime TEXT,indexed_at TEXT);"
                    "CREATE TABLE vault_notes_fulltext (path TEXT,title TEXT,content TEXT);"
                    "CREATE TABLE flight_events (airline TEXT, flight_num TEXT, updated_at REAL,"
                    " position_lat REAL, position_lon REAL, origin TEXT, destination TEXT);")
    for name, at, text in notes:
        c.execute("INSERT INTO vault_documents VALUES (?,?,?)", (name, at, at))
        c.execute("INSERT INTO vault_notes_fulltext VALUES (?, '', ?)", (name, text))
    for f in flights:
        c.execute("INSERT INTO flight_events VALUES (?,?,?,?,?,?,?)", f)
    sc._create_schema(c)
    return c


def _v2(c, relation=None):
    rows = [dict(r) for r in c.execute(
        "SELECT path, relation, target, evidence FROM semantic_note_derivations WHERE kind=? "
        "ORDER BY path, relation, target, evidence", (sc.GEOMETRY_V2_KIND,))]
    return [r for r in rows if relation is None or r["relation"] == relation]


def _epoch(iso):
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def _setup(monkeypatch, pairs=()):
    monkeypatch.setattr(sc, "_valid_flight_pairs", lambda c: set(pairs))
    monkeypatch.setattr(sc, "_known_station_codes", lambda c: STATIONS)
    for k in list(os.environ):
        if k.startswith("SEMANTIC_HUB_"):
            monkeypatch.delenv(k)


def test_station_members_link_once_and_pair_only_inside_the_delay_limit(monkeypatch):
    _setup(monkeypatch)
    c = _db([("a", "2026-10-01T12:00:00+00:00", "Train 10 (Regional): WAS->NYP"),
             ("b", "2026-10-01T12:40:00+00:00", "Train 11 (Regional): WAS->NYP"),
             ("c", "2026-10-08T12:00:00+00:00", "Train 12 (Regional): WAS->NYP")])
    sc.assign_geometry(c)
    links = _v2(c, "member_of_hub")
    assert [(r["path"], r["target"]) for r in links] == [("a", "hub:station:WAS"), ("b", "hub:station:WAS"),
                                                         ("c", "hub:station:WAS")]
    assert sc._HUB_EVIDENCE_RE.match(links[0]["evidence"]).group("role") == "anchor"
    pairs = _v2(c, "follows_in_hub")
    assert [(r["path"], r["target"]) for r in pairs] == [("a", "b")]       # c is a week later: a link, no pair
    m = sc._FOLLOWS_EVIDENCE_RE.match(pairs[0]["evidence"])
    assert m.group("hub") == "station:WAS" and m.group("delay") == "40.0" and m.group("rank") == "1"


def test_pairs_are_directed_and_capped_at_k_later_members(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setenv("SEMANTIC_HUB_PAIR_K", "2")
    notes = [(f"n{i}", f"2026-10-01T12:{5 * i:02d}:00+00:00", f"Train {20 + i} (Regional): WAS->NYP")
             for i in range(5)]
    c = _db(notes)
    sc.assign_geometry(c)
    pairs = [(r["path"], r["target"]) for r in _v2(c, "follows_in_hub")]
    assert ("n0", "n1") in pairs and ("n0", "n2") in pairs and ("n0", "n3") not in pairs
    assert all(int(a[1:]) < int(b[1:]) for a, b in pairs)                  # earlier note to later note only
    assert len(pairs) == 2 + 2 + 2 + 1                                     # never all 10 pairs


def test_the_delay_limit_is_a_setting_per_hub_type(monkeypatch):
    _setup(monkeypatch)
    monkeypatch.setenv("SEMANTIC_HUB_DELAY_STATION_MIN", "30")
    c = _db([("a", "2026-10-01T12:00:00+00:00", "Train 10 (Regional): WAS->NYP"),
             ("b", "2026-10-01T12:40:00+00:00", "Train 11 (Regional): WAS->NYP")])
    sc.assign_geometry(c)
    assert _v2(c, "follows_in_hub") == []


def test_a_flight_joins_its_carrier_airports_and_city_pair(monkeypatch):
    _setup(monkeypatch, pairs={("QQQ", "123")})
    at = "2026-10-01T12:00:00+00:00"
    c = _db([("f", at, "QQQ123 held for a ground stop")],
            flights=[("QQQ", "123", _epoch(at) + 600, None, None, "QZZA", "QZZB")])
    sc.assign_geometry(c)
    hubs = {(r["target"], sc._HUB_EVIDENCE_RE.match(r["evidence"]).group("role")) for r in _v2(c, "member_of_hub")}
    assert hubs == {("hub:carrier:QQQ", "operator"), ("hub:airport:QZZA", "origin"),
                    ("hub:airport:QZZB", "destination"), ("hub:route:QZZA-QZZB", "city_pair")}


def test_the_same_flight_in_two_notes_is_not_a_pair(monkeypatch):
    _setup(monkeypatch, pairs={("QQQ", "123")})
    a, b = "2026-10-01T12:00:00+00:00", "2026-10-01T12:30:00+00:00"
    c = _db([("x", a, "QQQ123 pushed back"), ("y", b, "QQQ123 airborne")],
            flights=[("QQQ", "123", _epoch(a), None, None, "QZZA", "QZZB")])
    sc.assign_geometry(c)
    assert _v2(c, "follows_in_hub") == []                                  # one real instance, not a connection


def test_v1_rows_are_unchanged_and_v2_is_its_own_version(monkeypatch):
    _setup(monkeypatch)
    c = _db([("a", "2026-10-01T12:00:00+00:00", "Train 10 (Regional): WAS->NYP"),
             ("b", "2026-10-01T12:20:00+00:00", "Train 11 (Regional): WAS->NYP")])
    sc.assign_geometry(c)
    v1 = [dict(r) for r in c.execute("SELECT relation FROM semantic_note_derivations WHERE kind='geometric'")]
    assert sorted(r["relation"] for r in v1) == ["located_at", "located_at", "proximate_to", "proximate_to"]
    sc.assign_geometry(c)                                                  # a rerun replaces, never stacks
    assert len(_v2(c)) == 3


def test_flight_context_keeps_the_position_answer():
    c = _db([])
    note = _epoch("2026-10-01T12:00:00+00:00")
    c.execute("INSERT INTO flight_events VALUES (?,?,?,?,?,?,?)", ("QQQ", "1", note + 60, None, None, "QZZA", "QZZB"))
    c.execute("INSERT INTO flight_events VALUES (?,?,?,?,?,?,?)", ("QQQ", "1", note + 900, 3.0, 4.0, "QZZA", "QZZB"))
    ctx = sc._lookup_flight_context(c, "QQQ", "1", note)
    assert ctx == {"pos": (3.0, 4.0), "origin": "QZZA", "destination": "QZZB"}
    assert sc._lookup_flight_position(c, "QQQ", "1", note) == (3.0, 4.0)
    c.execute("INSERT INTO flight_events VALUES (?,?,?,?,?,?,?)", ("QQQ", "2", note, None, None, "QZZA", None))
    assert sc._lookup_flight_context(c, "QQQ", "2", note) == {"pos": None, "origin": "QZZA", "destination": None}
    assert sc._lookup_flight_position(c, "QQQ", "2", note) is None
