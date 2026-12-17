"""2026-12-17: pairing -> linking for station-anchored geometry, and causal co-location only on time AND place.

Synthetic notes only; station codes and coordinates are public reference data (the platform's station table)."""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from second_brain.semantic import compile as sc  # noqa: E402

STATIONS = {"WAS": (38.8973, -77.0063), "NCR": (38.9480, -76.8717), "NYP": (40.7506, -73.9935)}


def _db(notes):
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.executescript("CREATE TABLE vault_documents (path TEXT,mtime TEXT,indexed_at TEXT);"
                    "CREATE TABLE vault_notes_fulltext (path TEXT,title TEXT,content TEXT);")
    for name, at, text in notes:
        c.execute("INSERT INTO vault_documents VALUES (?,?,?)", (name, at, at))
        c.execute("INSERT INTO vault_notes_fulltext VALUES (?, '', ?)", (name, text))
    sc._create_schema(c)
    return c


def _rows(c):
    return [dict(r) for r in c.execute("SELECT path, relation, target, evidence FROM semantic_note_derivations "
                                       "WHERE kind='geometric' ORDER BY path, relation, target")]


def test_same_station_weeks_apart_is_one_hub_not_pairs(monkeypatch):
    monkeypatch.setattr(sc, "_valid_flight_pairs", lambda c: set())
    monkeypatch.setattr(sc, "_known_station_codes", lambda c: STATIONS)
    notes = [(f"n{i}", f"2026-10-{1 + 7 * i:02d}T12:00:00+00:00", f"Train {10 + i} (Regional): WAS->NYP")
             for i in range(4)]
    c = _db(notes)
    sc.assign_geometry(c)
    rows = _rows(c)
    assert [r for r in rows if r["relation"] == "proximate_to"] == []          # 4 notes: 6 pairs before, none now
    links = [r for r in rows if r["relation"] == "located_at"]
    assert len(links) == 4 and {r["target"] for r in links} == {"place:station:WAS"}
    assert all(r["evidence"].endswith("distance_km=0.00;method=station_anchor") for r in links)


def test_same_station_within_30_minutes_keeps_its_direct_pair(monkeypatch):
    monkeypatch.setattr(sc, "_valid_flight_pairs", lambda c: set())
    monkeypatch.setattr(sc, "_known_station_codes", lambda c: STATIONS)
    c = _db([("a", "2026-10-01T12:00:00+00:00", "Train 10 (Regional): WAS->NYP"),
             ("b", "2026-10-01T12:20:00+00:00", "Train 11 (Regional): WAS->NYP")])
    sc.assign_geometry(c)
    pairs = [r for r in _rows(c) if r["relation"] == "proximate_to"]
    assert len(pairs) == 2 and all(r["evidence"].endswith("matched=both") for r in pairs)


def test_a_free_position_links_to_each_station_in_range(monkeypatch):
    monkeypatch.setattr(sc, "_valid_flight_pairs", lambda c: set())
    monkeypatch.setattr(sc, "_known_station_codes", lambda c: STATIONS)
    monkeypatch.setattr(sc, "_lookup_drone_position", lambda c, ident, epoch: (38.92, -76.95))
    c = _db([("d", "2026-10-01T12:00:00+00:00", "UAS ID TST00001")])
    sc.assign_geometry(c)
    near = sorted(r["target"] for r in _rows(c) if r["relation"] == "near_place")
    assert near == ["place:station:NCR", "place:station:WAS"]                  # NYP is far away


def test_causal_counts_only_time_and_place_matches():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    c.execute("CREATE TABLE semantic_note_derivations (path TEXT, relation TEXT, target TEXT, evidence TEXT, kind TEXT)")
    for matched in ("both", "space_only", "time_only"):
        c.execute("INSERT INTO semantic_note_derivations VALUES ('a','proximate_to','b',?,'geometric')",
                  (f"self=train:1;target=train:2;distance_km=0.00;time_delta_min=5.0;method=haversine;matched={matched}",))
    c.execute("INSERT INTO semantic_note_derivations VALUES ('a','located_at','place:station:WAS',"
              "'self=train:1;place=station:WAS;distance_km=0.00;method=station_anchor','geometric')")
    got = [r["evidence"] for r in c.execute(
        "SELECT evidence FROM semantic_note_derivations WHERE kind='geometric' AND relation='proximate_to' "
        f"AND evidence LIKE '%matched={sc.CAUSAL_MATCH}'")]
    assert len(got) == 1 and got[0].endswith("matched=both")
    src = (ROOT / "src/second_brain/semantic/compile.py").read_text()
    assert "f\"AND evidence LIKE '%matched={CAUSAL_MATCH}'\"" in src                # the causal query uses this filter


def test_block_shows_places_with_other_note_counts():
    res = {"computed_at": "2026-10-22T00:00:00+00:00",
           "geometric": {"threshold_km": 25.0, "threshold_min": 30, "candidates_evaluated": 3, "matches": [],
                         "places": [{"self": "train:10", "place": "station:WAS", "distance_km": 0.0, "other_notes": 3}]},
           "causal": [], "cluster": [], "conceptual": None}
    block = sc.format_all_angles_block(res)
    assert "Place 1 — train:10 at station:WAS: 3 other notes reference this place." in block
