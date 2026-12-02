"""NAS tripwire Phase 1, part A (2026-11-25, spec v4 11.0): the JMS destination reaches the fdps/tbfm/stdds/tfdm
handlers, ERGMP destinations are never folded into the census's "~other", and an FDPS document that yields no
flight is counted as noparse:<root>. The ERAM host-status decoder that uses the destination is part B (step 4).
Fixtures are the repo's real FIXM samples or synthetic."""
from __future__ import annotations

from pathlib import Path

from ingest import census
from ingest import swim_client as sc

FIX = Path(__file__).parent / "fixtures"
T0 = 1_795_500_000.0


class _Msg:
    def __init__(self, dest=None, props=None):
        self._d, self._p = dest, props or {}

    def get_destination_name(self):
        return self._d

    def get_property(self, name):
        if name not in self._p:
            raise KeyError(name)                         # an SDK quirk must never escape
        return self._p[name]


class _FakeDB:
    def __init__(self):
        self.rows = []

    def add_swim_message_census(self, rows):
        self.rows.extend(rows)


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


def test_fdps_flight_path_unchanged_with_a_destination(monkeypatch):
    """The real TH fixture through the handler with and without the new header: identical calls."""
    import ingest.parsers.fdps_parser as fp
    calls = {"with": [], "without": []}
    bucket = {"k": "with"}
    monkeypatch.setattr(fp, "write_flight_event", lambda p: calls[bucket["k"]].append(
        (p.get("source"), p.get("gufi"))) or True)
    monkeypatch.setattr(fp, "check_marine_one", lambda p: None)
    monkeypatch.setattr(fp, "check_fdps_watchlist", lambda p: None)
    payload = (FIX / "fdps_fixm30_real" / "TH_sample_21.xml").read_bytes()
    r1 = sc._handle_fdps_message(payload, {"destination": "FDPS/TH/ZDC/BATCH_TH_FIXM"})
    bucket["k"] = "without"
    r2 = sc._handle_fdps_message(payload)
    assert r1 == r2 and calls["with"] == calls["without"] and calls["with"]


def test_fdps_document_without_a_flight_is_counted_as_noparse(monkeypatch):
    seen = []
    monkeypatch.setattr(sc._census, "record", lambda feed, key, handled: seen.append((feed, key, handled)))
    doc = b'<?xml version="1.0"?><ns2:StatusMessage xmlns:ns2="urn:example:status"><ns2:x/></ns2:StatusMessage>'
    assert sc._handle_fdps_message(doc, {"destination": "FDPS/STATUS/x"}) is False
    assert len(seen) == 1 and seen[0][0] == "fdps" and seen[0][1].startswith("noparse:") and seen[0][2] is True


def test_ergmp_destination_is_never_folded_into_other(monkeypatch):
    monkeypatch.setattr(census, "DEST_KEYS_PER_FEED_HOUR", 2)
    for d in ("FDPS/TH/A", "FDPS/TH/B", "FDPS/TH/C", "FDPS/ERGMP/ZDC"):
        census.record_destination("fdps", d, 10, now=T0)
    db = _FakeDB()
    census.flush(now=T0 + 20, db=db)
    keys = {r[2] for r in db.rows if r[1] == "fdps@dest"}
    assert keys == {"FDPS/TH/A", "FDPS/TH/B", "~other", "FDPS/ERGMP/ZDC"}
