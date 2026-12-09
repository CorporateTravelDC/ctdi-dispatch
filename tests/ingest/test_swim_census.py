"""SWIM message-type census (ingest/census.py, 2026-11-19): every type counted, unhandled types warned and
sampled (identifiers redacted), one batched flush, hourly summary, drop alert, FDPS AH/HU written."""
from __future__ import annotations

import logging
import os

import pytest

from ingest import census


HOUR = 1_795_053_600.0   # 2026-11-19 02:00Z


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    census._reset_for_tests()
    monkeypatch.setattr(census, "SAMPLE_DIR", str(tmp_path / "samples"))
    yield
    census._reset_for_tests()


class _FakeDB:
    def __init__(self):
        self.rows = []

    def add_swim_message_census(self, rows):
        self.rows.extend(rows)


def test_counts_are_batched_into_one_flush():
    for _ in range(3):
        census.record("fdps", "FH", True, now=HOUR + 10)
    census.record("fdps", "NP", False, now=HOUR + 11)
    db = _FakeDB()
    assert census.flush(now=HOUR + 20, db=db) == 2
    assert sorted(db.rows) == [(int(HOUR), "fdps", "FH", 1, 3), (int(HOUR), "fdps", "NP", 0, 1)]
    assert census.flush(now=HOUR + 30, db=db) == 0          # nothing pending, nothing written


def test_unhandled_type_warns_once_per_hour(caplog):
    caplog.set_level(logging.WARNING, logger="ingest.census")
    for i in range(5):
        census.record("fdps", "DH", False, now=HOUR + i)
    assert sum("unhandled message type 'DH'" in r.getMessage() for r in caplog.records) == 1
    census.flush(now=HOUR + 3700, db=_FakeDB())              # hour rolls; warning may fire again
    census.record("fdps", "DH", False, now=HOUR + 3700)
    assert sum("unhandled message type 'DH'" in r.getMessage() for r in caplog.records) == 2


def test_samples_are_capped_redacted_and_private():
    xml = ('<flight source="NP" centre="ZNY"><aircraftIdentification>QQQ123</aircraftIdentification>'
           '<aircraft registration="QTEST1" aircraftAddress="000001"/><x>keep</x></flight>')
    for i in range(8):
        census.record("fdps", "NP", False, sample=xml, now=HOUR + i)
    d = os.path.join(census.SAMPLE_DIR, "fdps", "2026-11-19")
    files = sorted(os.listdir(d))
    assert len(files) == census.SAMPLES_PER_TYPE_PER_DAY
    body = open(os.path.join(d, files[0])).read()
    assert "QQQ123" not in body and "QTEST1" not in body and "000001" not in body
    assert "<x>keep</x>" in body and 'centre="ZNY"' in body
    assert oct(os.stat(os.path.join(d, files[0])).st_mode & 0o777) == "0o600"


def test_handled_types_are_not_sampled_by_record():
    census.record("fdps", "FH", True, sample="<flight/>", now=HOUR)
    assert not os.path.exists(os.path.join(census.SAMPLE_DIR, "fdps"))


def test_old_samples_age_out():
    old = os.path.join(census.SAMPLE_DIR, "fdps", "2026-10-01")
    os.makedirs(old)
    open(os.path.join(old, "NP-1.xml"), "w").close()
    census.flush(now=HOUR, db=_FakeDB())
    census.flush(now=HOUR + 3601, db=_FakeDB())              # hour roll runs the age-out
    assert not os.path.exists(old)


def test_dropped_type_over_threshold_alerts_once_per_day(monkeypatch):
    sent = []
    monkeypatch.setattr(census, "_alert", lambda feed, mt, n: sent.append((feed, mt, n)))
    monkeypatch.setattr(census, "DROP_ALERT_PER_HOUR", 3)
    for i in range(4):
        census.record("tfms", "fltd/flightPlanInformation", False, now=HOUR + i)
    census.record("fdps", "TH", True, now=HOUR)              # handled: never alerts
    census.flush(now=HOUR + 10, db=_FakeDB())
    census.flush(now=HOUR + 3601, db=_FakeDB())              # summary of the finished hour
    assert sent == [("tfms", "fltd/flightPlanInformation", 4)]
    for i in range(4):
        census.record("tfms", "fltd/flightPlanInformation", False, now=HOUR + 3700 + i)
    census.flush(now=HOUR + 7300, db=_FakeDB())
    assert len(sent) == 1                                    # same UTC day: no second alert


def test_flush_failure_keeps_counts():
    class Broken:
        def add_swim_message_census(self, rows):
            raise RuntimeError("db down")
    census.record("itws", "Microburst Product", True, now=HOUR)
    census.flush(now=HOUR + 1, db=Broken())
    db = _FakeDB()
    census.flush(now=HOUR + 2, db=db)
    assert db.rows == [(int(HOUR), "itws", "Microburst Product", 1, 1)]


def test_doc_type_reads_root_and_msgtype():
    assert census.doc_type(b'<?xml version="1.0"?><ns5:MessageCollection xmlns:ns5="x">') == "MessageCollection"
    assert census.doc_type(b'<tfmDataService><fltdOutput><fltdMessage msgType="trackInformation">') \
        == "tfmDataService/trackInformation"


def test_census_db_roundtrip():
    from common import db
    db.add_swim_message_census([(int(HOUR), "fdps", "NP", 0, 2)])
    db.add_swim_message_census([(int(HOUR), "fdps", "NP", 0, 3)])
    rows = db.get_swim_message_census(HOUR)
    assert [(r["feed"], r["msg_type"], r["handled"], r["n"]) for r in rows] == [("fdps", "NP", 0, 5)]


def test_fdps_handler_writes_ah_and_hu(monkeypatch):
    from ingest import swim_client
    import ingest.parsers.fdps_parser as fp
    written = []
    monkeypatch.setattr(fp, "parse_fdps_messages",
                        lambda payload: [{"source": s} for s in ("FH", "AH", "HU", "HZ", "RH")])
    merged = []
    monkeypatch.setattr(fp, "write_flight_event", lambda parsed: written.append(parsed["source"]) or True)
    monkeypatch.setattr(fp, "write_flight_event_merge", lambda parsed: merged.append(parsed["source"]) or True)
    monkeypatch.setattr(fp, "check_marine_one", lambda parsed: None)
    monkeypatch.setattr(fp, "check_fdps_watchlist", lambda parsed: None)
    assert swim_client._handle_fdps_message(b"<x/>") is True
    assert written == ["FH", "AH", "HU"]
    # 2026-11-27: HZ (heartbeat) and RH (status merge) now have a handling mode, so they are handled.
    assert merged == ["HZ", "RH"]
    db = _FakeDB()
    census.flush(db=db)
    got = {(r[2], r[3]) for r in db.rows}
    assert ("HZ", 1) in got and ("AH", 1) in got and ("FH", 1) in got and ("RH", 1) in got


def test_fdps_unwritten_codes_stay_unhandled_in_the_census(monkeypatch):
    # A code with no confirmed structure (QZ; LH/HF were mapped 12-03): counted as NOT handled, nothing written.
    from ingest import swim_client
    import ingest.parsers.fdps_parser as fp
    calls = []
    monkeypatch.setattr(fp, "parse_fdps_messages", lambda payload: [{"source": "QZ"}, {"source": "NL"}])
    for name in ("write_flight_event", "write_flight_event_merge", "write_flight_event_if_newer"):
        monkeypatch.setattr(fp, name, lambda parsed, n=name: calls.append(n) or True)
    monkeypatch.setattr(fp, "check_marine_one", lambda parsed: None)
    monkeypatch.setattr(fp, "check_fdps_watchlist", lambda parsed: None)
    assert swim_client._handle_fdps_message(b"<x/>") is False
    assert calls == []
    db = _FakeDB()
    census.flush(db=db)
    got = {(r[2], r[3]) for r in db.rows}
    assert ("QZ", 0) in got and ("NL", 1) in got


def test_unknown_fdps_source_is_counted_not_silent():
    import xml.etree.ElementTree as ET
    import ingest.parsers.fdps_parser as fp
    # 2026-11-27: NP is a known code now; QZ stands in for any code FDPS adds later.
    assert fp._parse_fixm30_flight_element(ET.fromstring('<flight source="QZ" centre="ZNY"/>'), "") is None
    db = _FakeDB()
    census.flush(db=db)
    assert any(r[1] == "fdps" and r[2] == "QZ" and r[3] == 0 for r in db.rows)


def test_bytearray_payload_is_stored_as_xml_not_its_repr():
    # 2026-11-20: the TFDM consumer passes a bytearray; samples were written as "bytearray(b'...')".
    xml = b'<?xml version="1.0"?><f><flightIdentification aircraftIdentification="QQQ123"/><x>keep</x></f>'
    census.sample("tfdm", "ttp:FlightData/FlightAdd", bytearray(xml), now=HOUR)
    d = os.path.join(census.SAMPLE_DIR, "tfdm", "2026-11-19")
    body = open(os.path.join(d, os.listdir(d)[0])).read()
    assert body.startswith("<?xml") and "<x>keep</x>" in body and "QQQ123" not in body


# -- per-destination census (2026-11-21, NAS tripwire Phase 0) ---------------------------------------

def test_destination_counts_and_kib_go_to_the_same_table():
    for _ in range(3):
        census.record_destination("tbfm", "TBFM/All/ZDC/A/oth/int/PER", 1536, now=HOUR + 10)
    census.record_destination("stdds", "ISMC/all/false/DS/QSITE1", 130 * 1024, now=HOUR + 11)
    db = _FakeDB()
    census.flush(now=HOUR + 20, db=db)
    rows = sorted(db.rows)
    assert (int(HOUR), "tbfm@dest", "TBFM/All/ZDC/A/oth/int/PER", 1, 3) in rows
    assert (int(HOUR), "tbfm@dest-kib", "TBFM/All/ZDC/A/oth/int/PER", 1, 4) in rows   # 4608 B: 4 whole KiB
    assert (int(HOUR), "stdds@dest-kib", "ISMC/all/false/DS/QSITE1", 1, 130) in rows
    # the 512-byte remainder is carried, then rounded when the hour closes
    db2 = _FakeDB()
    census.flush(now=HOUR + 3700, db=db2)
    assert (int(HOUR), "tbfm@dest-kib", "TBFM/All/ZDC/A/oth/int/PER", 1, 1) in db2.rows
    assert census._dest_bytes == {} and census._dest_seen == {}


def test_destination_census_only_for_listed_feeds_and_never_alerts(caplog):
    caplog.set_level(logging.WARNING, logger="ingest.census")
    census.record_destination("tfms", "TFMS/whatever", 100, now=HOUR)
    for _ in range(500):
        census.record_destination("fdps", "FDPS/ERGMP", 100, now=HOUR + 1)
    db = _FakeDB()
    census.flush(now=HOUR + 3700, db=db)
    assert not [r for r in db.rows if r[1].startswith("tfms")]
    assert all(r[3] == 1 for r in db.rows)                    # handled=1: no drop alert path
    assert not [r for r in caplog.records if "dropping" in r.getMessage() or "unhandled" in r.getMessage()]


def test_destination_numbers_fold_and_keys_are_capped(monkeypatch):
    assert census.dest_kind("A/12345/B") == "A/#/B"
    assert census.dest_kind(None) == "?"
    assert len(census.dest_kind("x/" * 200)) == census.DEST_MAX_CHARS
    monkeypatch.setattr(census, "DEST_KEYS_PER_FEED_HOUR", 2)
    # 2026-12-08: ISMC destinations are always keyed now (spec v4), so the cap is shown on another family
    for site in ("QA", "QB", "QC", "QD"):
        census.record_destination("stdds", f"SMES/all/false/SE/{site}", 10, now=HOUR)
    db = _FakeDB()
    census.flush(now=HOUR + 20, db=db)
    keys = {r[2] for r in db.rows if r[1] == "stdds@dest"}
    assert keys == {"SMES/all/false/SE/QA", "SMES/all/false/SE/QB", "~other"}
    assert [r for r in db.rows if r[1] == "stdds@dest" and r[2] == "~other"][0][4] == 2


def test_destination_census_never_raises():
    census.record_destination("tbfm", object(), "not-a-number", now=HOUR)   # garbage in: logged, not raised


# --- 2026-11-27, docs/SWIM_PARSER_SPEC.md step 0 (hygiene) -----------------------------------------------------

_TFMS = ('<fltdMessage msgType="trackInformation"><qualifiedAircraftId><aircraftId>QZZ901</aircraftId>'
         '<computerId><facilityIdentifier>KZXX</facilityIdentifier><idNumber>Q7Z</idNumber></computerId>'
         '<igtd>2026-11-27T10:00:00Z</igtd><departurePoint><airport>KQQQ</airport></departurePoint>'
         '</qualifiedAircraftId><nxcm:gufi codeSpace="urn:test">QGUFI-0001</nxcm:gufi><keep>1</keep></fltdMessage>')
_FDPS = ('<fx:flight gufi="QGUFI-0002"><fx:gufi codeSpace="urn:uuid">QGUFI-0003</fx:gufi>'
         '<aircraftIdentification>QQQ456</aircraftIdentification><centre>ZQQ</centre></fx:flight>')


def test_redact_covers_tfms_aircraftid_computerid_igtd_and_gufi():
    out = census.redact(_TFMS)
    for secret in ("QZZ901", "Q7Z", "2026-11-27T10:00:00Z", "QGUFI-0001"):
        assert secret not in out
    assert "<facilityIdentifier>KZXX</facilityIdentifier>" in out and "<airport>KQQQ</airport>" in out
    assert '<nxcm:gufi codeSpace="urn:test">REDACTED</nxcm:gufi>' in out and "<keep>1</keep>" in out


def test_redact_covers_fdps_gufi_attribute_and_element():
    out = census.redact(_FDPS)
    assert "QGUFI-0002" not in out and "QGUFI-0003" not in out and "QQQ456" not in out
    assert 'gufi="REDACTED"' in out and "<centre>ZQQ</centre>" in out


def test_redact_keeps_longer_names_that_share_a_prefix():
    # aircraftId must not eat aircraftIdentification's tag, nor touch an unrelated attribute
    out = census.redact('<a aircraftIdentification="QQ1" aircraftIdType="ICAO"/><aircraftIdentification>QQ2</aircraftIdentification>')
    assert 'aircraftIdType="ICAO"' in out and "QQ1" not in out and "QQ2" not in out


def test_large_rapt_samples_are_kept_whole_but_rationed():
    body = "<x>" + ("a" * (200 * 1024)) + "</x>"
    xml = f'<fiMessage msgType="RAPT">{body}</fiMessage>'
    for i in range(5):
        census.record("tfms", "fi/RAPT", False, sample=xml, now=HOUR + i)
    d = os.path.join(census.SAMPLE_DIR, "tfms", "2026-11-19")
    files = sorted(os.listdir(d))
    assert len(files) == census.LARGE_SAMPLES_PER_TYPE_PER_DAY
    text = open(os.path.join(d, files[0])).read()
    assert text == xml and "truncated" not in text


def test_a_cut_sample_says_so():
    xml = "<y>" + ("b" * (census.SAMPLE_MAX_BYTES + 10)) + "</y>"
    census.record("tfms", "fi/OTHER", False, sample=xml, now=HOUR)
    d = os.path.join(census.SAMPLE_DIR, "tfms", "2026-11-19")
    text = open(os.path.join(d, os.listdir(d)[0])).read()
    assert f"truncated at {census.SAMPLE_MAX_BYTES} of {len(xml)} characters" in text


def test_private_capture_is_0700_0600_redacted_and_tightens_an_old_dir(tmp_path):
    d = tmp_path / "tfms_debug_unknown_msgtype"
    d.mkdir(mode=0o755); os.chmod(d, 0o755)
    path = census.write_private_capture(str(d), "fltd/../x 1.xml", _TFMS.encode())
    assert path is not None and os.path.dirname(path) == str(d)
    assert oct(os.stat(d).st_mode & 0o777) == "0o700"
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    assert "QZZ901" not in open(path).read()


def test_private_capture_never_raises(tmp_path):
    f = tmp_path / "afile"; f.write_text("x")
    assert census.write_private_capture(str(f / "sub"), "a.xml", b"<a/>") is None


def test_tfms_and_itws_debug_writers_go_through_the_private_capture(tmp_path, monkeypatch):
    from ingest.parsers import itws_parser, tfms_parser
    monkeypatch.setattr(tfms_parser, "_UNKNOWN_MSGTYPE_DIR", str(tmp_path / "t"))
    monkeypatch.setattr(tfms_parser, "_unknown_msgtype_count", 0)
    tfms_parser._capture_unknown_msgtype_sample(_TFMS.encode(), "FADT")
    monkeypatch.setattr(itws_parser, "_PRODUCT_SAMPLE_DIR", str(tmp_path / "i"))
    monkeypatch.setattr(itws_parser, "_seen_product_names", set())
    monkeypatch.setattr(itws_parser, "_product_sample_count", 0)
    itws_parser._maybe_capture_product_sample(_FDPS.encode(), "Configured Alerts")
    for sub in ("t", "i"):
        dd = tmp_path / sub
        assert oct(os.stat(dd).st_mode & 0o777) == "0o700"
        (f,) = list(dd.iterdir())
        assert oct(os.stat(f).st_mode & 0o777) == "0o600"
        body = f.read_text()
        assert "QZZ901" not in body and "QGUFI-0002" not in body and "QQQ456" not in body


# 2026-12-08 (census survey): names that went through unredacted, matched on their ending, any case, any prefix
@pytest.mark.parametrize("frag", [
    '<x acAddress="000001"/>', '<x aid="QQQ123"/>', '<aid>QQQ123</aid>', '<aircraftID>QQQ123</aircraftID>',
    '<flightID>UAL9999</flightID>', '<computerID>999</computerID>', '<mode3ACode>7777</mode3ACode>',
    '<reportedBeaconCode>7777</reportedBeaconCode>', '<assignedBeaconCode>7777</assignedBeaconCode>',
    '<ns:eramGufi>x-1</ns:eramGufi>', '<sfdpsGufi>x-2</sfdpsGufi>', '<x cid="999"/>', '<x tmaId="999"/>',
    '<ECID>999</ECID>', '<x sfpn="999"/>'])
def test_identifiers_are_redacted_whatever_their_case_or_prefix(frag):
    out = census.redact(frag)
    assert "REDACTED" in out
    for v in ("000001", "QQQ123", "UAL9999", "7777", "x-1", "x-2", "999"):
        assert v not in out


def test_redaction_keeps_infrastructure_fields():
    x = '<l><name>KTST_RVR</name><linkStatus>Failed</linkStatus><x detail="keep" sta_rwy="1200"/></l>'
    assert census.redact(x) == x


def test_tbfm_destinations_fold_to_kind_and_sync():
    assert census.dest_kind("TBFM/All/ZAB/con/scc/KTST/KTSU/PER/STDCHG/1.1.0") == "TBFM/All/ZAB/con/scc/PER"
    assert census.dest_kind("TBFM/All/ZOA/air/eta/KTST/KTSU") == "TBFM/All/ZOA/air/eta"
    assert census.tbfm_sample_kind("TBFM/All/ZAB/con/scc/KTST/KTSU/RTM/STDCHG/1.1.0") == "con/scc/RTM"
    assert census.tbfm_sample_kind("FDPS/STATUS/status/ZDC") is None


def test_status_kinds_stay_keyed_past_the_cap(monkeypatch):
    census._reset_for_tests()
    monkeypatch.setattr(census, "DEST_KEYS_PER_FEED_HOUR", 1)
    census.record_destination("tbfm", "TBFM/All/ZAB/air/eta/KTST/KTSU", 10, now=1_000_000.0)
    for d in ("TBFM/All/ZAB/oth/int/X/Y/PER", "TBFM/All/ZAB/con/scc/X/Y/PER", "TBFM/All/ZOA/hb/hb"):
        census.record_destination("tbfm", d, 10, now=1_000_000.0)
    keys = {k[2] for k in census._counts if k[1] == "tbfm@dest"}
    assert "~other" not in keys and "TBFM/All/ZAB/con/scc/PER" in keys and "TBFM/All/ZAB/oth/int/PER" in keys


def test_stdds_status_gets_the_large_sample_size():
    assert census.LARGE_SAMPLE_RE.search("doc:STDDSStatus") and census.LARGE_SAMPLE_RE.search("fi/RAPT")
