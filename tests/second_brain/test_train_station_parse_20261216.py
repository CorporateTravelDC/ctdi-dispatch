"""2026-12-16: train mentions take the station written beside them, matched as a code (upper case, whole token).

Before: station codes were matched in text.upper(), so the words "was" and "met" read as two station codes, and every
train in a note took the note's first station. The geometry got 2,195,468 space-only edges, almost all trains.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("NEXTCLOUD_ADMIN_USER", "corporatetraveldc")

from second_brain.semantic import compile as sc  # noqa: E402

KNOWN = {"WAS": (38.9, -77.0), "MET": (40.6, -74.3), "NYP": (40.75, -73.99), "BAL": (39.3, -76.6),
         "PHL": (39.96, -75.18)}


def test_english_words_are_not_station_codes():
    text = "Train 9 was late. We met at noon.\nIt was a long day."
    assert sc._extract_station_codes_in_text(text, KNOWN) == set()
    assert sc._train_station_anchors(text, KNOWN) == {"9": None}


def test_each_train_takes_the_station_on_its_own_line():
    text = ("## Trains\n"
            "- Train 9 (Regional): WAS->NYP (90% of 20 observations)\n"
            "- Train 10 (Keystone): PHL->NYP (80% of 10 observations)\n"
            "- DRIFT: train 11 at BAL shifted +4.0 min\n")
    assert sc._train_station_anchors(text, KNOWN) == {"9": "WAS", "10": "PHL", "11": "BAL"}


def test_station_header_anchors_the_trains_under_it():
    text = "Current departures:\n\nStation: BAL\n  Train 9 → New York dep 10:00 | on time\n\nStation: PHL\n  Train 10 → ? dep TBD | unknown\n"
    assert sc._train_station_anchors(text, KNOWN) == {"9": "BAL", "10": "PHL"}


def test_shouted_heading_is_prose_but_a_route_arrow_still_counts():
    assert sc._train_station_anchors("TRAIN 9 WAS LATE AGAIN TODAY\n", KNOWN) == {"9": None}
    assert sc._train_station_anchors("TRAIN 9 WAS->NYP DELAYED\n", KNOWN) == {"9": "WAS"}


def test_no_station_means_no_position():
    assert sc._train_station_anchors("Train 9 is on the board.\n", KNOWN) == {"9": None}
    assert sc._train_station_anchors("", KNOWN) == {}


def test_station_named_elsewhere_in_the_note_is_not_borrowed():
    text = "Notes from WAS this morning.\n\nTrain 9 ran fine.\n"
    assert sc._train_station_anchors(text, KNOWN) == {"9": None}


def test_full_station_names_from_the_ops_brief_count():
    text = "Train 9 (Regional) Washington Union Station → New York Penn Station +5min Active at departure\n"
    assert sc._train_station_anchors(text, KNOWN) == {"9": "WAS"}
    assert sc._train_station_anchors("Train 9 left Washington late.\n", KNOWN) == {"9": None}
