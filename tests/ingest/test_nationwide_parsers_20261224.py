"""Nationwide parsers with priority tiers (operator 2026-12-24): every parser stores the whole NAS, alerts follow
common.airport_priority (dc_metro / learned / top_into_dc / national). Placeholders only (docs/SYNTHETIC_FIXTURES.md):
QAA stands in for the tier-1 (DC metro) airport, QBB is learned, QCC is top_into_dc, QDD is national; QZZ/QZY are
centres; QQQ1nn are callsigns. Every value is made up."""
from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from unittest.mock import patch

import pytest

from common import airport_priority as ap


@pytest.fixture(autouse=True)
def tier_one(monkeypatch):
    """QAA is the tier-1 airport in every set that names the DC airports."""
    from ingest.parsers import itws_parser as ip, smes_parser as sp, tfms_parser as tp
    from common import gate_assignments as ga
    monkeypatch.setattr(ap, "DC_METRO", frozenset({"QAA"}))
    monkeypatch.setattr(sp, "SMES_AIRPORTS", frozenset({"KQAA"}))
    monkeypatch.setattr(sp, "_NATIONAL_LAST_WRITE", {})
    monkeypatch.setattr(sp, "_STDDS_REGIONAL_AIRPORTS", frozenset({"KQAA"}))
    monkeypatch.setattr(ip, "ITWS_AIRPORTS", frozenset({"KQAA"}))
    monkeypatch.setattr(tp, "_DICE_DC_AIRPORTS", frozenset({"QAA"}))
    monkeypatch.setattr(ga, "DC_AIRPORTS", frozenset({"QAA"}))
    monkeypatch.setattr(ap, "watched", lambda now=None: (frozenset(), frozenset()))


def tiers(tmp_path, monkeypatch, learned=(), top=()):
    """Write a valid stamped tier file and point airport_priority at it."""
    p = tmp_path / "tiers.json"
    p.write_text(json.dumps({"stamp": {"generated": "2026-12-24T00:00:00Z", "source": "test",
                                       "sha256": ap.stamp(learned, top)},
                             "learned": list(learned), "top_into_dc": list(top)}))
    monkeypatch.setenv("AIRPORT_PRIORITY_FILE", str(p))
    return p


ASDEX = b"""<asdexMsg xmlns="urn:x"><airport>QDD</airport>
<positionReport><track>7</track><flightId><aircraftId>QQQ123</aircraftId></flightId>
<position><latitude>10.5</latitude><longitude>-20.5</longitude></position></positionReport></asdexMsg>"""


# -- ASDE-X (item 4: parse, log, then discard) ------------------------------------------------------------------
def test_asdex_national_airport_is_parsed_and_stored(monkeypatch, tmp_path):
    from ingest.parsers import smes_parser as sp
    tiers(tmp_path, monkeypatch)
    tracks = sp.parse_smes_message(ASDEX)
    assert [t["airport"] for t in tracks] == ["KQDD"]               # national: no SMES_AIRPORTS gate any more
    counted = []
    monkeypatch.setattr("common.feed_retention.count", lambda feed, apt, n=1, **k: counted.append((feed, apt, n)))
    with patch.object(sp.db, "upsert_surface_track") as up:
        assert sp.write_surface_tracks(tracks) == 1
        up.assert_called_once()
    assert counted == [("asdex", "KQDD", 1)]                         # the per-minute log row


def test_national_position_writes_are_throttled_tier_and_watched_are_not(monkeypatch, tmp_path):
    from ingest.parsers import smes_parser as sp
    tiers(tmp_path, monkeypatch, top=["QCC"])
    monkeypatch.setattr(ap, "watched", lambda now=None: (frozenset(), frozenset({"QQQ190"})))
    monkeypatch.setattr(sp, "_NATIONAL_LAST_WRITE", {})
    monkeypatch.delenv("ASDEX_NATIONAL_WRITE_INTERVAL_S", raising=False)
    t = lambda apt, tid, cs=None: {"airport": apt, "track_id": tid, "callsign": cs}   # noqa: E731
    batch = [t("KQDD", "1"), t("KQCC", "2"), t("KQDD", "3", "QQQ190")]
    assert len(sp._national_write_throttle(batch, now=1000.0)) == 3
    again = sp._national_write_throttle(batch, now=1005.0)
    assert [x["track_id"] for x in again] == ["2", "3"]              # national track held 15 s; tier 3 + watched not
    assert len(sp._national_write_throttle(batch, now=1016.0)) == 3
    monkeypatch.setenv("ASDEX_NATIONAL_WRITE_INTERVAL_S", "0")
    assert len(sp._national_write_throttle(batch, now=1017.0)) == 3   # 0 = every report


# -- TDES / TDLS / RVR / D-ATIS (items 1, 4, 5) --------------------------------------------------------------------
def _rec(kind, **kw):
    base = {"kind": kind, "airport": "KQDD", "last_seen": "2026-12-24T10:00:00Z"}
    base.update(kw)
    return base


def test_national_rvr_and_datis_are_stored(monkeypatch, tmp_path):
    from ingest.parsers import smes_parser as sp
    tiers(tmp_path, monkeypatch)
    rw = {"runway": "01", "touchdown_rvr_ft": 2400, "touchdown_trend": "S", "midpoint_rvr_ft": None,
          "midpoint_trend": None, "rollout_rvr_ft": None, "rollout_trend": None, "edge_light_setting": None,
          "centerline_light_setting": None}
    with patch("common.db_swim.upsert_stdds_rvr") as up:
        assert sp.handle_tdes_apds_record(_rec("rvr", runways=[rw])) is True
        up.assert_called_once()
    with patch("common.db_swim.upsert_datis_snapshot") as up:
        assert sp.handle_tdes_apds_record(_rec("datis", atis_code="Q", body="TEST")) is True
        up.assert_called_once()


def test_national_tdls_and_tdes_are_stored_but_gate_evidence_stays_local(monkeypatch, tmp_path):
    from ingest.parsers import smes_parser as sp
    from common import gate_assignments as ga
    tiers(tmp_path, monkeypatch)
    monkeypatch.setattr(sp, "_match_watchlist_flight", lambda rec: None)
    with patch("common.db_swim.insert_tdls_message") as ins:
        assert sp.handle_tdes_apds_record(_rec("tdls", callsign="QQQ124", destination_airport="KQCC")) is True
        ins.assert_called_once()
    called = []
    monkeypatch.setattr(ga, "record_tdes", lambda rec: called.append(rec) or (None, None))
    with patch("common.db_swim.insert_tdes_departure_event", return_value=True) as ins:
        assert sp.handle_tdes_apds_record(_rec("tdes_departure", callsign="QQQ125", event_time="2026-12-24T10:00:00Z",
                                               parking_gate="Q1", destination_airport="KQCC")) is True
        ins.assert_called_once()
    assert called == []                                              # gate_assignments is kept local
    with patch("common.db_swim.insert_tdes_departure_event", return_value=True):
        sp.handle_tdes_apds_record(_rec("tdes_departure", airport="KQAA", callsign="QQQ126",
                                        event_time="2026-12-24T10:00:00Z", parking_gate="Q2"))
    assert len(called) == 1                                          # a tier-1 airport still records gate evidence


# -- STDDS zones and priority (item 3) -----------------------------------------------------------------------------
def test_any_airport_gets_its_centre_zone_and_tier_priority(monkeypatch, tmp_path):
    from ingest.parsers import smes_parser as sp
    from common import nas_infra
    tiers(tmp_path, monkeypatch, top=["QCC"])
    monkeypatch.setattr(sp, "_STDDS_AIRPORT_TOPIC_ZONES", frozenset({"qzz"}))   # QZZ stands in for a priority centre
    monkeypatch.setattr(nas_infra, "centre_of", lambda f: {"QDD": "QZY", "QCC": "QZZ"}.get(f))
    assert sp._stdds_sector_for("KQDD") == "qzy"                      # national: zone from the responsible centre
    assert sp._stdds_sector_for("KQBB") is None                       # no centre known: no zone
    assert sp._stdds_sector_for("KQCC") == "qzz"
    assert sp._stdds_airport_topics("KQCC", "qzz") == ("stdds-qcc",)  # tier 3 in a priority centre: own topic
    assert sp._stdds_airport_topics("KQDD", "qzz") == ()             # national: zone topic only
    assert sp._stdds_priority("KQAA", 3) == 3
    assert sp._stdds_priority("KQCC", 3) == 2                          # top_into_dc
    assert sp._stdds_priority("KQDD", 3) == 1                          # national


def test_missing_tier_file_falls_back_to_tier_one_and_national():
    from ingest.parsers import smes_parser as sp
    assert ap.priority_codes() == frozenset({"QAA"})
    assert ap.tier_for("QCC") == "national" and ap.tier_for("KQAA") == "dc_metro"
    assert sp._stdds_priority("KQCC", 3) == 1


# -- ITWS (item 2) -------------------------------------------------------------------------------------------------
def _itws(site: str) -> bytes:
    return (f"<itws_msg><product_header><product_header_msg_id><product_msg_name>Microburst ATIS Product"
            f"</product_msg_name></product_header_msg_id><product_header_airports>{site}</product_header_airports>"
            f"</product_header></itws_msg>").encode()


def test_itws_national_site_is_parsed_and_not_alerted_top_site_is_alerted(monkeypatch, tmp_path):
    from ingest.parsers import itws_parser as ip
    from shared import sector_coalesce as sc
    tiers(tmp_path, monkeypatch, top=["QCC"])
    monkeypatch.setattr(ip, "_PRODUCT_HANDLERS", {"Microburst ATIS Product": lambda root: (5, "test microburst")})
    monkeypatch.setattr(ip, "_RECORDING_HANDLERS", {})
    monkeypatch.setattr("common.feed_retention.count", lambda *a, **k: None)
    nat = ip.parse_itws_message(_itws("QDD"))
    top = ip.parse_itws_message(_itws("QCC"))
    assert nat and nat[0]["airport"] == "KQDD" and top[0]["airport"] == "KQCC"   # both parsed (and stored)
    pushed, family = [], []
    monkeypatch.setattr(ip, "_fire_ntfy_dual", lambda *a, **k: pushed.append(a[1]))
    monkeypatch.setattr(sc, "fire_family_alert", lambda *a, **k: family.append(a[2]) or {})
    monkeypatch.setattr(ip._itws_dedup, "should_push_periodic", lambda *a: True)
    monkeypatch.setattr(ip._itws_dedup, "record", lambda *a: None)
    ip.check_itws_alerts(nat + top)
    assert family == ["KQCC"] and len(pushed) == 1
    monkeypatch.setenv("ITWS_SCOPE", "priority")                     # the load fallback: tiers 1-3 only
    assert ip.parse_itws_message(_itws("QDD")) == [] and ip.parse_itws_message(_itws("QCC"))


# -- TFMS DICE (item 6) --------------------------------------------------------------------------------------------
def _dice(apt: str, status: str) -> ET.Element:
    return ET.fromstring(f"<fiMessage msgType='DICE'><deicingMessage><airport>{apt}</airport>"
                         f"<status>{status}</status><facility>QZZ</facility></deicingMessage></fiMessage>")


def test_dice_change_alerts_for_tiers_one_to_three_only(monkeypatch, tmp_path):
    from ingest.parsers import tfms_parser as tp
    from shared import sector_coalesce as sc
    tiers(tmp_path, monkeypatch, top=["QCC"])
    fired = []
    monkeypatch.setattr(tp.db, "upsert_tfms_deicing_status", lambda *a, **k: None)
    monkeypatch.setattr(sc, "fire_family_alert", lambda *a, **k: fired.append((a[2], k.get("base_priority"))) or {})
    monkeypatch.setattr(tp._DICE_ALERT_DEDUP, "should_push", lambda *a: True)
    monkeypatch.setattr(tp._DICE_ALERT_DEDUP, "record", lambda *a: None)
    for apt in ("QAA", "QCC", "QDD"):
        tp._DICE_LAST.pop(apt, None)
        tp._handle_dice(_dice(apt, "1"))
        tp._handle_dice(_dice(apt, "2"))
    assert fired == [("QAA", 3), ("QCC", 2)]                           # national QDD: stored only


# -- AIM watch set (item 7) ----------------------------------------------------------------------------------------
def test_aim_watch_set_adds_tier_airports_and_keeps_the_dc_fields(monkeypatch, tmp_path):
    from ingest.parsers import aim_parser as aim
    base = aim._get_facility_filter()
    assert aim._PERMANENT_AIRPORTS <= base and "KQCC" not in base
    tiers(tmp_path, monkeypatch, learned=["QBB"], top=["QCC"])
    got = aim._get_facility_filter()
    assert {"KQAA", "KQBB", "KQCC"} <= got and aim._PERMANENT_AIRPORTS <= got and "KQDD" not in got
