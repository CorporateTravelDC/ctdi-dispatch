"""2026-11-27 (docs/SWIM_PARSER_SPEC.md, TFMS): the types the census saw arriving with no handler --
flightPlanInformation, boundaryCrossingUpdate, FlightSectors (watched only), DICE and RAPT (aggregates,
write on change), FXASF (known, unhandled) -- plus the sample gate that stops re-serialising every
unhandled fltdMessage. Synthetic documents only: every identifier below is made up (Q-marks, test
callsigns), shaped after the redacted census samples' structure."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from ingest.parsers import tfms_parser as tp  # noqa: E402
from common import push_policy_registry as ppr  # noqa: E402

WATCH = {"id": "w-test-1", "identifier": "TST101", "entry_type": "flight"}


class _Dedup:
    """Stands in for PushDedup (which keeps state on disk): content-keyed, in memory."""
    def __init__(self):
        self.seen = {}

    def should_push(self, key, content):
        return self.seen.get(key) != content

    def record(self, key, content):
        self.seen[key] = content


@pytest.fixture
def env(monkeypatch):
    calls = {"hits": [], "ooooi": [], "census": [], "dice": [], "rapt": [], "alerts": [], "captured": []}
    monkeypatch.setattr(tp, "_maybe_capture_debug_sample", lambda b: None)
    monkeypatch.setattr(tp, "_capture_unknown_msgtype_sample", lambda b, t: calls["captured"].append(t))
    monkeypatch.setattr(tp, "_note_plan_removal_activity", lambda m, t: None)
    monkeypatch.setattr(tp, "_maybe_sweep_removals", lambda: None)
    monkeypatch.setattr(tp, "_fire_tfms_watchlist_hit", lambda e, s, d, priority=3: calls["hits"].append((s, d, priority)))
    monkeypatch.setattr(tp.db, "upsert_flight_ooooi", lambda **kw: calls["ooooi"].append(kw))
    monkeypatch.setattr(tp.db, "upsert_tfms_deicing_status", lambda *a: calls["dice"].append(a))
    monkeypatch.setattr(tp.db, "upsert_tfms_rapt_route_status", lambda *a: calls["rapt"].append(a))
    monkeypatch.setattr(tp._census, "record", lambda feed, mt, handled, sample=None, now=None:
                        calls["census"].append((mt, handled, sample)))
    import shared.sector_coalesce as sc
    monkeypatch.setattr(sc, "fire_family_alert", lambda *a, **kw: calls["alerts"].append(a))
    monkeypatch.setattr(tp, "_FPI_DEDUP", _Dedup())
    monkeypatch.setattr(tp, "_DICE_ALERT_DEDUP", _Dedup())
    monkeypatch.setattr(tp, "_DICE_LAST", {})
    monkeypatch.setattr(tp, "_RAPT_LAST", {})
    monkeypatch.setattr(tp, "_SECTORS_LATEST", {})
    monkeypatch.setattr(tp, "_BOUNDARY_LATEST", {})
    monkeypatch.setattr(tp, "_SAMPLE_GATE", {})
    watched = {"TST101"}
    monkeypatch.setattr(tp, "_match_watchlist_flight",
                        lambda ident, **kw: WATCH if ident in watched else None)
    calls["watched"] = watched
    return calls


def _qid():
    return ("<qualifiedAircraftId aircraftCategory='JET' userCategory='SCHEDULED'>"
            "<aircraftId>TST101</aircraftId><computerId><facilityIdentifier>KZDC</facilityIdentifier>"
            "<idNumber>123</idNumber></computerId><gufi>QAAAAA</gufi><igtd>2026-11-27T14:00:00Z</igtd>"
            "<departurePoint><airport>KDCA</airport></departurePoint>"
            "<arrivalPoint><airport>KORD</airport></arrivalPoint></qualifiedAircraftId>")


def _fltd(msg_type, body, acid="TST101"):
    return (f"<tfmDataService><fltdOutput><fltdMessage acid='{acid}' airline='TST' depArpt='KDCA' "
            f"arrArpt='KORD' msgType='{msg_type}' sourceFacility='ZDC' sourceTimeStamp='2026-11-27T13:00:00Z'"
            f" fdTrigger='X' flightRef='1' major='Y' cdmPart='N' sensitivity='A'>{body}</fltdMessage>"
            "</fltdOutput></tfmDataService>").encode()


def _fi(msg_type, body):
    return (f"<tfmDataService><fiOutput><fiMessage msgType='{msg_type}' sourceFacility='DCC' "
            f"sourceTimeStamp='2026-11-27T13:00:00Z' sensitivity='A' destinationCodes='X'>{body}</fiMessage>"
            "</fiOutput></tfmDataService>").encode()


FPI = ("<flightPlanInformation>" + _qid() + "<ncsmRouteData>"
       "<etd etdType='PROPOSED' timeValue='2026-11-27T14:05:00Z'/>"
       "<eta etaType='ESTIMATED' timeValue='2026-11-27T16:10:00Z'/>"
       "<diversionIndicator>NO_DIVERSION</diversionIndicator>"
       "<dp routeName='QSID1' routeType='SID'/><dpTransitionFix>QFIXA</dpTransitionFix>"
       "<star routeName='QSTR2' routeType='STAR'/><starTransitionFix>QFIXB</starTransitionFix>"
       "<arrivalFixAndTime arrTime='2026-11-27T15:50:00Z' fixName='QARRV'/>"
       "</ncsmRouteData></flightPlanInformation>")


def test_registries():
    assert {"RAPT", "DICE", "FXASF"} <= tp._KNOWN_MSG_TYPES
    assert "RAPT" not in tp._KNOWN_UNHANDLED_FLTD_TYPES
    assert tp._MSG_TYPE_HANDLERS["RAPT"] is tp._handle_rapt and tp._MSG_TYPE_HANDLERS["DICE"] is tp._handle_dice
    for t in ("flightPlanInformation", "boundaryCrossingUpdate", "FlightSectors"):
        assert t in tp._FLTD_MSG_TYPE_HANDLERS
    assert ("aviation", "tfms_flight_plan_info") in ppr.KINDS


def test_flight_plan_info_persists_eta_and_fires_once_per_route(env):
    tp.parse_tfms_message(_fltd("flightPlanInformation", FPI))
    assert env["ooooi"] == [dict(gufi="QAAAAA", callsign="TST101", origin="KDCA", destination="KORD",
                                 tfms_eta="2026-11-27T16:10:00Z", tfms_eta_type="ESTIMATED")]
    assert len(env["hits"]) == 1
    summary, detail, _ = env["hits"][0]
    assert "QSID1" in summary and "QSTR2" in summary
    assert detail["arrival_fix"] == "QARRV" and detail["arrival_fix_time"] == "2026-11-27T15:50:00Z"
    assert "arrival_time" not in detail                       # a fix time is never an arrival time
    tp.parse_tfms_message(_fltd("flightPlanInformation", FPI))
    assert len(env["hits"]) == 1                              # same route: no second hit
    assert len(env["ooooi"]) == 2                             # the ETA still refreshes
    tp.parse_tfms_message(_fltd("flightPlanInformation", FPI.replace("QSTR2", "QSTR3")))
    assert len(env["hits"]) == 2


def test_unwatched_flight_plan_info_touches_nothing(env):
    tp.parse_tfms_message(_fltd("flightPlanInformation", FPI.replace("TST101", "TST999"), acid="TST999"))
    assert env["ooooi"] == [] and env["hits"] == []
    assert ("fltd/flightPlanInformation", True, None) in env["census"]


SECTORS = ("<ncsmFlightSectors>" + _qid() + "<flightTraversalData2>"
           "<fix sequenceNumber='1'>QFX</fix>"
           "<waypoint latitudeDecimal='38.0' longitudeDecimal='-77.0' sequenceNumber='2'/>"
           "<center elapsedEntryTime='0' sequenceNumber='3'>ZDC</center>"
           "<sector elapsedEntryTime='4' sequenceNumber='4'>ZDC12</sector>"
           "<airway sequenceNumber='5'>J6</airway>"
           "</flightTraversalData2></ncsmFlightSectors>")


def test_flight_sectors_unwatched_is_one_probe(env, monkeypatch):
    def boom(*a, **kw):
        raise AssertionError("an unwatched FlightSectors body must not be walked")
    monkeypatch.setattr(tp, "_qualified_aircraft_id", boom)
    tp.parse_tfms_message(_fltd("FlightSectors", SECTORS.replace("TST101", "TST999"), acid="TST999"))
    assert tp._SECTORS_LATEST == {}


def test_flight_sectors_watched_kept_in_memory_only(env):
    tp.parse_tfms_message(_fltd("FlightSectors", SECTORS))
    rec = tp.get_flight_sectors(gufi="QAAAAA")
    assert [s["name"] for s in rec["sectors"]] == ["ZDC", "ZDC12"]
    assert rec["sectors"][1]["elapsed_entry"] == "4"
    assert tp.get_flight_sectors(watch_id="w-test-1")["gufi"] == "QAAAAA"
    assert env["ooooi"] == [] and env["hits"] == []           # never a row, never a push


def test_timeline_store_is_bounded(env, monkeypatch):
    monkeypatch.setattr(tp, "_TIMELINE_MAX", 3)
    for i in range(5):
        tp._timeline_put(tp._SECTORS_LATEST, f"k{i}", {"watch_id": i})
    assert len(tp._SECTORS_LATEST) == 3 and "k4" in tp._SECTORS_LATEST


BOUNDARY = ("<boundaryCrossingUpdate>" + _qid() +
            "<flightAircraftSpecs equipmentQualifier='L'>B738</flightAircraftSpecs>"
            "<speed><filedTrueAirSpeed>450</filedTrueAirSpeed></speed>"
            "<reportedAltitude><simpleAltitude>350</simpleAltitude></reportedAltitude>"
            "<boundaryPosition boundaryCrossingTime='2026-11-27T14:40:00Z'><latLong>"
            "<latitude><latitudeDMS degrees='39' minutes='30' direction='NORTH'/></latitude>"
            "<longitude><longitudeDMS degrees='80' minutes='15' direction='WEST'/></longitude>"
            "</latLong></boundaryPosition></boundaryCrossingUpdate>")


def test_boundary_crossing_timeline_no_push(env):
    tp.parse_tfms_message(_fltd("boundaryCrossingUpdate", BOUNDARY))
    rec = tp.get_boundary_crossing(gufi="QAAAAA")
    assert rec["centre"] == "ZDC" and rec["crossing_time"] == "2026-11-27T14:40:00Z"
    assert rec["altitude_fl"] == "350" and round(rec["latitude"], 2) == 39.5 and round(rec["longitude"], 2) == -80.25
    assert env["hits"] == [] and env["ooooi"] == []


def _dice(airport, status, remarks=""):
    return _fi("DICE", f"<deicingMessage><eventTime>2026-11-27T12:00:00Z</eventTime><entryTime>"
                       f"2026-11-27T12:01:00Z</entryTime><facility>ZDC</facility><airport>{airport}</airport>"
                       f"<status>{status}</status><remarks>{remarks}</remarks></deicingMessage>")


def test_dice_writes_on_change_and_alerts_dc_only(env):
    tp.parse_tfms_message(_dice("IAD", "2"))
    tp.parse_tfms_message(_dice("IAD", "2"))
    assert len(env["dice"]) == 1                               # a refresh of the same status is no write
    assert env["alerts"] == []                                 # first sighting is not a change
    tp.parse_tfms_message(_dice("IAD", "1"))
    assert len(env["dice"]) == 2 and len(env["alerts"]) == 1
    tp.parse_tfms_message(_dice("SLC", "2"))
    tp.parse_tfms_message(_dice("SLC", "1"))
    assert len(env["dice"]) == 4 and len(env["alerts"]) == 1   # outside DC: stored, not alerted
    assert ("fi/DICE", True, None) in env["census"] and env["captured"] == []


def _rapt(statuses):
    blocks = "".join(f"<RAPTBlockageData><SequenceNumber>{i}</SequenceNumber><DepartureTime>02:{i:02d}"
                     f"</DepartureTime><BlockageStatus>{s}</BlockageStatus><BlockagePhase>CLIMB</BlockagePhase>"
                     f"<EchoTop>{i * 5}</EchoTop></RAPTBlockageData>" for i, s in enumerate(statuses))
    return _fi("RAPT", "<raptTimelineMessage><RAPTData><Metroplex>PCT</Metroplex><CIWSProductTime>"
                       "2026-11-27T01:55:00Z</CIWSProductTime><RAPTTimelineData><RouteName>QRTE-J1</RouteName>"
                       f"<RouteTrend>STABLE</RouteTrend><PIGTimer>-1</PIGTimer>{blocks}</RAPTTimelineData>"
                       "</RAPTData></raptTimelineMessage>")


def test_rapt_aggregate_write_on_change(env):
    tp.parse_tfms_message(_rapt(["DARK_GREEN", "YELLOW", "LIGHT_GREEN"]))
    assert len(env["rapt"]) == 1
    metroplex, route, worst, blob, product_time = env["rapt"][0]
    assert (metroplex, route, worst) == ("PCT", "QRTE-J1", "YELLOW") and '"worst_departure": "02:01"' in blob
    tp.parse_tfms_message(_rapt(["DARK_GREEN", "YELLOW", "LIGHT_GREEN"]))
    assert len(env["rapt"]) == 1
    tp.parse_tfms_message(_rapt(["RED"]))
    assert env["rapt"][-1][2] == "RED"
    assert env["captured"] == []                               # no longer the unknown-type path


def test_rapt_unknown_colour_ranks_as_most_blocked(env):
    tp.parse_tfms_message(_rapt(["RED", "QPURPLE"]))
    assert env["rapt"][-1][2] == "QPURPLE"


def test_fxasf_known_unhandled(env):
    tp.parse_tfms_message(_fi("FXASF", "<x/>"))
    assert env["census"] and env["census"][0][0] == "fi/FXASF" and env["census"][0][1] is False
    assert env["captured"] == []


def test_unhandled_fltd_serialised_only_while_the_census_quota_lasts(env):
    for _ in range(9):
        tp.parse_tfms_message(_fltd("QUnknownType", "<x/>"))
    samples = [s for mt, h, s in env["census"] if mt == "fltd/QUnknownType"]
    assert len(samples) == 9
    assert sum(s is not None for s in samples) == tp._census.SAMPLES_PER_TYPE_PER_DAY
