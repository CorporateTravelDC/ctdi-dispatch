"""NAS tripwire Phase 1 (2026-11-24, spec v4 11.0 + 11.3): the JMS destination reaches the fdps/tbfm/stdds
handlers, and SFDPS ERAM host status (topic ERGMP) is classified, decoded and stored as per-centre transitions
in nas_status_transitions. Fixtures are synthetic, shaped per the spec; centre ids are the public ARTCC
identifiers, versions and remarks are made up."""
from __future__ import annotations

from pathlib import Path

import pytest

from common import nas_status
from ingest import census
from ingest import swim_client as sc
from ingest.parsers import eram_status_parser as ep

FIX = Path(__file__).parent / "fixtures"
T0 = 1_795_500_000.0

# namespace-qualified root; the default namespace contains "flightdata" (spec 11.3)
HS_ZDC_ON = b"""<?xml version="1.0" encoding="UTF-8"?>
<ns2:ERGMPMessage xmlns="urn:example:flightdata:eram" xmlns:ns2="urn:example:flightdata:ergmp">
  <ns2:HS>
    <propSourceFacility>KZDC</propSourceFacility>
    <propSentTime>2026-11-24T04:10:00Z</propSentTime>
    <operationalNativeStatus_140a>ON2</operationalNativeStatus_140a>
    <plannedShutdownStatus_140b>NO</plannedShutdownStatus_140b>
    <switchOverStatus_140c>NO</switchOverStatus_140c>
    <meteringStatus_140d>DON</meteringStatus_140d>
    <RVSMStatus_140e>ON</RVSMStatus_140e>
    <systemTypeId_168a>EAS</systemTypeId_168a>
    <CMSVersionNo_169a>QQ99</CMSVersionNo_169a>
    <CMSReleaseInformation_169b>QREL-0</CMSReleaseInformation_169b>
  </ns2:HS>
</ns2:ERGMPMessage>"""


def _hs(facility="KZDC", sent="2026-11-24T05:30:00Z", on="INA", met="DOF"):
    return f"""<?xml version="1.0"?>
<ns2:ERGMPMessage xmlns="urn:example:flightdata:eram" xmlns:ns2="urn:example:flightdata:ergmp">
  <ns2:HS><propSourceFacility>{facility}</propSourceFacility><propSentTime>{sent}</propSentTime>
    <operationalNativeStatus_140a>{on}</operationalNativeStatus_140a>
    <plannedShutdownStatus_140b>NO</plannedShutdownStatus_140b>
    <switchOverStatus_140c>NO</switchOverStatus_140c>
    <meteringStatus_140d>{met}</meteringStatus_140d>
    <RVSMStatus_140e>ON</RVSMStatus_140e>
    <systemTypeId_168a>EAS</systemTypeId_168a><CMSVersionNo_169a>QQ99</CMSVersionNo_169a>
    <CMSReleaseInformation_169b>QREL-0</CMSReleaseInformation_169b></ns2:HS>
</ns2:ERGMPMessage>""".encode()


# a collection of two records, attribute-carried fields, an unqualified root without "ERGMP" in its name
COLLECTION = b"""<StatusCollection xmlns="urn:example:flightdata">
  <record propSourceFacility="ZNY" propSentTime="1795500000000" operationalNativeStatus_140a="ON2"
          meteringStatus_140d="DON"/>
  <record propSourceFacility="ZOB" propSentTime="1795500001000" switchOverStatus_140c="YES"/>
</StatusCollection>"""

GH = b"""<ERGMP xmlns="urn:example:flightdata"><GH>
  <propSourceFacility>ZID</propSourceFacility><propSentTime>2026-11-24T12:00:00Z</propSentTime>
  <remarks_11c>  QTEST REMARK   ONE  </remarks_11c></GH></ERGMP>"""


@pytest.fixture(autouse=True)
def _fresh():
    nas_status._reset_for_tests()
    census._reset_for_tests()
    yield
    nas_status._reset_for_tests()
    census._reset_for_tests()


# -- 11.0: the destination reaches the handlers ----------------------------------------------------

class _Msg:
    def __init__(self, dest=None, props=None):
        self._d, self._p = dest, props or {}

    def get_destination_name(self):
        return self._d

    def get_property(self, name):
        if name not in self._p:
            raise KeyError(name)                         # an SDK quirk must never escape
        return self._p[name]


def test_message_headers_carry_the_destination_and_ttp_only_when_asked():
    m = _Msg("FDPS/ERGMP/x", {"DATA_GROUP": "FlightData"})
    assert sc._message_headers(m, dest="FDPS/ERGMP/x", ttp=False) == {"destination": "FDPS/ERGMP/x"}
    assert sc._message_headers(m, dest="FDPS/ERGMP/x") == {"destination": "FDPS/ERGMP/x",
                                                          "DATA_GROUP": "FlightData"}
    assert sc._message_headers(m) == {"DATA_GROUP": "FlightData"}      # old call shape unchanged
    assert sc._message_headers(m, dest="  ", ttp=False) == {}


def test_headers_on_for_fdps_tbfm_stdds_and_tfdm_only():
    assert sc._HEADER_FEEDS == frozenset({"fdps", "tbfm", "stdds", "tfdm"})
    assert sc._TTP_HEADER_FEEDS == frozenset({"tfdm"})


def test_stdds_and_tbfm_handlers_accept_headers_through_the_census_wrap(monkeypatch):
    import ingest.parsers.tbfm_parser as tp
    monkeypatch.setattr(tp, "parse_tbfm_message", lambda p: [])
    wrapped = sc._census_wrap("tbfm", sc._handle_tbfm_message)
    assert wrapped(b"<x/>", {"destination": "TBFM/All/ZDC/A/oth/int/PER"}) is False
    assert wrapped(b"<x/>") is False
    import ingest.parsers.smes_parser as sp
    for name in ("parse_smes_message", "parse_tais_message", "parse_safety_logic_message",
                 "parse_surface_movement_event_message", "parse_tdes_apds_message"):
        monkeypatch.setattr(sp, name, lambda p: None)
    assert sc._census_wrap("stdds", sc._handle_stdds_message)(b"<x/>", {"destination": "ISMC/x"}) is False


def test_fdps_flight_path_unchanged_with_a_flight_destination(monkeypatch):
    """The real TH fixture through the handler with and without the new header: identical calls."""
    import ingest.parsers.fdps_parser as fp
    calls = {"with": [], "without": []}
    bucket = {"k": "with"}
    monkeypatch.setattr(fp, "write_flight_event", lambda p: calls[bucket["k"]].append(
        (p.get("source"), p.get("gufi"))) or True)
    monkeypatch.setattr(fp, "check_marine_one", lambda p: None)
    monkeypatch.setattr(fp, "check_fdps_watchlist", lambda p: None)
    payload = (FIX / "fdps_fixm30_real" / "TH_sample_21.xml").read_bytes()
    assert not ep.is_ergmp("FDPS/TH/ZDC/BATCH_TH_FIXM", payload)
    r1 = sc._handle_fdps_message(payload, {"destination": "FDPS/TH/ZDC/BATCH_TH_FIXM"})
    bucket["k"] = "without"
    r2 = sc._handle_fdps_message(payload)
    assert r1 == r2 and calls["with"] == calls["without"] and calls["with"]


def test_every_flight_fixture_is_not_ergmp():
    for f in list((FIX / "fdps_fixm30_real").glob("*.xml")) + list(FIX.glob("fdps_*.xml")):
        assert not ep.is_ergmp(None, f.read_bytes()), f.name


# -- 11.3: classification and decode ---------------------------------------------------------------

def test_classify_on_destination_then_root_local_name():
    assert ep.is_ergmp("FDPS/ERGMP/ZDC", b"<anything/>")
    assert ep.is_ergmp("fdps/ergmp", b"<anything/>")
    assert ep.is_ergmp(None, HS_ZDC_ON)                  # ns-qualified root, local name has ERGMP
    assert ep.is_ergmp(None, GH)
    assert not ep.is_ergmp(None, COLLECTION)             # needs the destination
    assert ep.is_ergmp("FDPS/ERGMP", COLLECTION)
    # "flightdata" in the default namespace must not decide anything
    assert not ep.is_ergmp(None, b'<MessageCollection xmlns="urn:x:flightdata"/>')


def test_decode_hs_keeps_the_eram_field_numbers():
    [r] = ep.decode(HS_ZDC_ON)
    assert r["kind"] == "HS" and r["facility"] == "ZDC"
    assert r["operationalNativeStatus_140a"] == "ON2" and r["meteringStatus_140d"] == "DON"
    assert r["CMSVersionNo_169a"] == "QQ99" and r["remarks_11c"] is None
    assert r["sent_at"] == pytest.approx(1795493400.0)    # 2026-11-24T04:10:00Z


def test_decode_collection_with_attributes_and_epoch_ms():
    recs = ep.decode(COLLECTION)
    assert [(r["facility"], r["kind"]) for r in recs] == [("ZNY", "HS"), ("ZOB", "HS")]
    assert recs[0]["sent_at"] == pytest.approx(1795500000.0)
    assert recs[1]["switchOverStatus_140c"] == "YES" and recs[1]["meteringStatus_140d"] is None


def test_decode_gh_remarks():
    [r] = ep.decode(GH)
    assert r["kind"] == "GH" and r["facility"] == "ZID" and r["remarks_11c"] == "QTEST REMARK ONE"


def test_decode_is_safe_on_junk():
    assert ep.decode(b"not xml") == []
    assert ep.decode(b"<ERGMP><HS><propSentTime>x</propSentTime></HS></ERGMP>") == []   # no facility
    assert ep.decode(b"<ERGMP><HS><propSourceFacility>ZDC</propSourceFacility></HS></ERGMP>") == []


# -- storage: transitions only --------------------------------------------------------------------

def _rows():
    return nas_status.get_transitions(0)


def test_first_hs_is_initial_then_only_changes_are_stored():
    assert ep.handle(HS_ZDC_ON, "FDPS/ERGMP/ZDC", received_at=T0)
    first = _rows()
    assert len(first) == 8 and {r["change_kind"] for r in first} == {"initial"}
    assert {r["facility"] for r in first} == {"ZDC"} and {r["system"] for r in first} == {"ERAM"}
    # the same body again (re-delivery) and a later unchanged HS: nothing new
    assert ep.handle(HS_ZDC_ON, "FDPS/ERGMP/ZDC", received_at=T0 + 5)
    assert ep.handle(_hs(sent="2026-11-24T04:20:00Z", on="ON2", met="DON"), received_at=T0 + 60)
    assert len(_rows()) == 8
    # overnight INA + metering off: two transitions, prev -> new, both times kept
    assert ep.handle(_hs(sent="2026-11-24T05:30:00Z", on="INA", met="DOF"), received_at=T0 + 4000)
    new = [r for r in _rows() if r["change_kind"] == "change"]
    got = {(r["field"], r["prev_state"], r["new_state"]) for r in new}
    assert got == {("operationalNativeStatus_140a", "ON2", "INA"), ("meteringStatus_140d", "DON", "DOF")}
    assert all(r["source_time"] == pytest.approx(1795498200.0) and r["received_at"] == T0 + 4000 for r in new)


def test_an_older_replayed_body_never_rewinds_state():
    ep.handle(_hs(sent="2026-11-24T05:30:00Z", on="INA"), received_at=T0)
    ep.handle(_hs(sent="2026-11-24T05:00:00Z", on="ON2"), received_at=T0 + 10)   # older body
    on = [r for r in _rows() if r["field"] == "operationalNativeStatus_140a"]
    assert [(r["prev_state"], r["new_state"]) for r in on] == [(None, "INA")]


def test_restart_seeds_state_from_the_table():
    ep.handle(HS_ZDC_ON, received_at=T0)
    nas_status._reset_for_tests()                        # a process restart
    ep.handle(HS_ZDC_ON, received_at=T0 + 30)
    assert len(_rows()) == 8
    ep.handle(_hs(sent="2026-11-24T06:00:00Z", on="INA", met="DON"), received_at=T0 + 60)
    assert [r["prev_state"] for r in _rows() if r["change_kind"] == "change"] == ["ON2"]


def test_silence_and_absent_fields_are_not_transitions():
    ep.handle(COLLECTION, "FDPS/ERGMP", received_at=T0)
    zob = [r for r in _rows() if r["facility"] == "ZOB"]
    assert [r["field"] for r in zob] == ["switchOverStatus_140c"]   # nothing invented for absent fields


def test_store_failure_is_logged_not_raised(monkeypatch):
    from common import db

    def boom(*a, **k):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "conn", boom)
    assert nas_status.record_transitions("eram_status", "ZDC", "ERAM", {"x": "y"}, received_at=T0) == []
    assert ep.handle(HS_ZDC_ON, received_at=T0) is True


# -- the fdps handler and the census --------------------------------------------------------------

class _FakeDB:
    def __init__(self):
        self.rows = []

    def add_swim_message_census(self, rows):
        self.rows.extend(rows)


def test_fdps_handler_routes_ergmp_and_counts_it(monkeypatch):
    import ingest.parsers.fdps_parser as fp
    monkeypatch.setattr(fp, "parse_fdps_messages", lambda p: pytest.fail("ERGMP must not hit the flight parser"))
    assert sc._handle_fdps_message(HS_ZDC_ON, {"destination": "FDPS/ERGMP/ZDC"}) is True
    db = _FakeDB()
    census.flush(db=db)
    assert any(r[1] == "fdps" and r[2] == "ERGMP:HS" and r[3] == 1 for r in db.rows)
    assert len(_rows()) == 8


def test_undecodable_ergmp_falls_through_to_the_flight_path(monkeypatch):
    import ingest.parsers.fdps_parser as fp
    seen = []
    monkeypatch.setattr(fp, "parse_fdps_messages", lambda p: seen.append(p) or [])
    assert sc._handle_fdps_message(b"<ERGMP/>", {"destination": "FDPS/ERGMP"}) is False
    assert seen == [b"<ERGMP/>"]
    db = _FakeDB()
    census.flush(db=db)
    types = {(r[2], r[3]) for r in db.rows}
    assert ("ERGMP:undecoded", 0) in types and ("noparse:ERGMP", 1) in types


def test_ergmp_destination_is_never_folded_into_other(monkeypatch):
    monkeypatch.setattr(census, "DEST_KEYS_PER_FEED_HOUR", 2)
    for d in ("FDPS/TH/A", "FDPS/TH/B", "FDPS/TH/C", "FDPS/ERGMP/ZDC"):
        census.record_destination("fdps", d, 10, now=T0)
    db = _FakeDB()
    census.flush(now=T0 + 20, db=db)
    keys = {r[2] for r in db.rows if r[1] == "fdps@dest"}
    assert keys == {"FDPS/TH/A", "FDPS/TH/B", "~other", "FDPS/ERGMP/ZDC"}
