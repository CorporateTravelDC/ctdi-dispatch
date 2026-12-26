"""NWS storm warnings to wx-alerts, and the ITWS <-> NWS cross-links (operator 2026-12-26).

Synthetic values only: office QZZ, airports QCC (inside the polygon) and QDD (outside), point 10.5,-20.5."""
from __future__ import annotations

import json

import pytest

from common import airport_priority as ap
from ingest import nws_warnings as nw
from ingest.parsers import itws_parser as ip
from shared import wx_crosslink as xl

POLY = "LAT...LON 1040 2040 1060 2040 1060 2060\n      1040 2060"
COORDS = {"KQCC": (10.5, -20.5), "KQDD": (30.0, -40.0), "KQEE": (10.62, -20.5)}


def product(action="NEW", phen="SV", etn="0042", poly=POLY, tags="HAIL...1.00IN\nWIND...60MPH", end="261226T2145Z"):
    return (f"WUUS51 KQZZ 262100\nSVRQZZ\n\nQZC001-262145-\n/O.{action}.KQZZ.{phen}.W.{etn}.261226T2100Z-{end}/\n\n"
            f"BULLETIN - IMMEDIATE BROADCAST REQUESTED\n* AT 400 PM, A SEVERE THUNDERSTORM WAS LOCATED NEAR TESTVILLE.\n\n"
            f"{poly}\nTIME...MOT...LOC 2100Z 270DEG 35KT 1050 2052\n\n{tags}\n\n$$\n")


@pytest.fixture()
def env(monkeypatch, tmp_path):
    p = tmp_path / "tiers.json"
    p.write_text(json.dumps({"stamp": {"generated": "2026-12-26T00:00:00Z", "source": "test",
                                       "sha256": ap.stamp((), ["QCC", "QDD"])},
                             "learned": [], "top_into_dc": ["QCC", "QDD"]}))
    monkeypatch.setenv("AIRPORT_PRIORITY_FILE", str(p))
    monkeypatch.setattr(ap, "watched", lambda now=None: (frozenset(), frozenset()))
    monkeypatch.setattr(xl, "airport_coords", lambda codes: {c: COORDS[c] for c in codes if c in COORDS})
    out = {"wx": [], "itws": []}
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "_fire_ntfy_dual", lambda topic, title, detail, dispatch, priority:
                        out["wx"].append((topic, title, detail, priority)))
    from shared import sector_coalesce as sc
    monkeypatch.setattr(sc, "fire_family_alert", lambda *a, **k: out["itws"].append(a[4]) or {})
    out["now"] = 1_798_318_800.0          # 2026-12-26T21:00Z
    return out


def test_parse_reads_the_event_key_polygon_cell_and_tags():
    s = nw.parse_segments(product())[0]
    assert s["key"] == "QZZ.SV.W.0042" and s["action"] == "NEW" and s["priority"] == 4
    assert s["polygon"][0] == [10.4, -20.4] and len(s["polygon"]) == 4
    assert s["cell"]["at"] == [10.5, -20.52] and s["cell"]["kt"] == 35
    assert (s["hail_in"], s["wind_mph"]) == (1.0, 60)


def test_a_warning_over_a_priority_airport_pushes_once_to_wx_alerts(env):
    assert nw.handle_product(product(), env["now"]) == 1
    topic, title, detail, prio = env["wx"][0]
    assert topic == "wx-alerts" and "KQCC" in title and "KQDD" not in title and prio == 4
    assert "QZZ #0042" in detail and "21:45Z" in detail and "ET)" in detail
    for _ in range(3):                                           # follow-up statements, nothing new
        nw.handle_product(product(action="CON"), env["now"] + 600)
    assert len(env["wx"]) == 1


def test_a_follow_up_pushes_again_only_when_it_escalates(env):
    nw.handle_product(product(), env["now"])
    nw.handle_product(product(action="CON", tags="HAIL...1.00IN\nWIND...60MPH"), env["now"] + 300)
    nw.handle_product(product(action="CON", tags="HAIL...1.75IN\nWIND...70MPH\nTHUNDERSTORM DAMAGE THREAT...DESTRUCTIVE"),
                      env["now"] + 600)
    assert len(env["wx"]) == 2 and "hail 1 -> 1.75 in" in env["wx"][1][2]
    nw.handle_product(product(action="CAN"), env["now"] + 900)
    assert len(env["wx"]) == 2 and xl.active_warnings(env["now"] + 900) == []


def test_a_tornado_warning_is_its_own_event_and_priority_5(env):
    nw.handle_product(product(), env["now"])
    nw.handle_product(product(phen="TO", etn="0007", tags="TORNADO...RADAR INDICATED"), env["now"] + 60)
    assert [w[3] for w in env["wx"]] == [4, 5] and "tornado radar indicated" in env["wx"][1][2]


def test_a_warning_with_no_priority_airport_inside_is_stored_and_not_pushed(env):
    far = "LAT...LON 5040 6040 5060 6040 5060 6060 5040 6060"
    assert nw.handle_product(product(poly=far), env["now"]) == 0 and env["wx"] == []


def test_an_itws_push_names_the_nws_warning_and_an_nws_push_names_the_itws_episode(env, monkeypatch):
    monkeypatch.setattr(ip.time, "time", lambda: env["now"])
    nw.handle_product(product(), env["now"])                     # the NWS warning covers KQCC
    ip.check_itws_alerts([{"airport": "KQCC", "product_type": "SM SEP TRACON Product", "severity": 4,
                           "detail": "Storm cells: 2 tracked near 10.5,-20.5"}])
    assert len(env["itws"]) == 1
    assert "NWS: Severe Thunderstorm Warning QZZ #0042 until 21:45Z (see wx-alerts)" in env["itws"][0]
    nw.handle_product(product(phen="TO", etn="0008", tags="TORNADO...OBSERVED"), env["now"] + 120)
    assert "ITWS: KQCC storm cells (see itws-alerts)" in env["wx"][-1][2]


def test_each_topic_stands_alone_without_the_other_source(env, monkeypatch):
    monkeypatch.setattr(ip.time, "time", lambda: env["now"])
    ip.check_itws_alerts([{"airport": "KQDD", "product_type": "Wind Shear ATIS Product", "severity": 5,
                           "detail": "Wind Shear ATIS: WS ALERT (20 min)"}])
    assert len(env["itws"]) == 1 and "NWS:" not in env["itws"][0]       # no warning: the push is complete alone
    nw.handle_product(product(), env["now"])
    assert "ITWS:" not in env["wx"][0][2]                               # no ITWS episode at KQCC: same


def test_a_cell_just_outside_the_polygon_still_links_but_a_far_one_does_not(env):
    nw.handle_product(product(), env["now"])
    assert xl.nws_line_for_itws("KQDD", (10.7, -20.5), env["now"])      # about 6 nm from the edge
    assert xl.nws_line_for_itws("KQDD", (12.0, -20.5), env["now"]) == ""


def test_point_in_polygon():
    sq = [[0, 0], [0, 1], [1, 1], [1, 0]]
    assert xl.point_in_polygon(0.5, 0.5, sq) and not xl.point_in_polygon(1.5, 0.5, sq)
