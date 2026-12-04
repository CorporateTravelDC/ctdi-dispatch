"""tests/ingest/test_fdps_merge.py -- 2026-11-27: the remaining FDPS record codes (docs/SWIM_PARSER_SPEC.md).

Every fixture here is SYNTHETIC: element and attribute names follow the real FIXM 3.0 samples' structure,
the values are invented (Q-prefixed callsigns, documentation GUFIs). The DB is the per-test sqlite file
tests/conftest.py provides; never the live database."""
from __future__ import annotations

import time
from datetime import datetime, timezone

import pytest

import common.db as db
from common import db_swim
from ingest import census
from ingest.parsers import fdps_parser as fp

GUFI = "us.fdps.2026-11-27T00:00:00Z.000/00/000"


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def flight(source: str, inner: str = "", ts: float | None = None, cs: str = "QQQ101",
           dep: str = "KDCA", arr: str = "KBOS") -> bytes:
    ts = time.time() if ts is None else ts
    return f"""<ns5:MessageCollection xmlns:ns5="http://www.faa.aero/nas/3.0"><message>
<flight centre="ZDC" source="{source}" system="SLC" timestamp="{iso(ts)}" type="ns5:NasFlightType">
<gufi codeSpace="urn:uuid">{GUFI}</gufi>
<flightIdentification aircraftIdentification="{cs}" computerId="000" siteSpecificPlanId="1" type="x"/>
<flightStatus fdpsFlightStatus="ACTIVE" type="x"/>
<departure departurePoint="{dep}" type="x">{inner.split('|')[0] if '|' in inner else ''}</departure>
<arrival arrivalPoint="{arr}" type="x">{inner.split('|')[1] if '|' in inner else ''}</arrival>
{inner.split('|')[2] if inner.count('|') >= 2 else inner if '|' not in inner else ''}
</flight></message></ns5:MessageCollection>""".encode()


def rwy(kind: str, t: float) -> str:
    return f"<runwayPositionAndTime><runwayTime><{kind} time=\"{iso(t)}\"/></runwayTime></runwayPositionAndTime>"


@pytest.fixture
def row():
    db.init_db_all()
    db_swim.init_db_swim_v41()
    db_swim.init_db_swim_fdps_merge()
    census._reset_for_tests()
    db.upsert_flight_event(flight_id=GUFI, airline="QQQ", flight_num="101", origin="KDCA",
                           destination="KBOS", aircraft_type="B738", departure_time=None,
                           arrival_time=None, status="active", position_lat=None, position_lon=None,
                           altitude_ft=None, ground_speed_kt=None, raw_json="<flight/>")
    db_swim.update_flight_event_extras(GUFI, squawk="1200", registration="NQ1001",
                                       controlling_facility="ZDC")
    yield GUFI


def get(col: str):
    with db.conn() as c:
        return c.execute(f"SELECT {col} FROM flight_events WHERE flight_id=?", (GUFI,)).fetchone()[0]


def parse_one(xml: bytes) -> dict:
    out = fp.parse_fdps_messages(xml)
    assert len(out) == 1
    return out[0]


# ── parsing ───────────────────────────────────────────────────────────────────

def test_every_census_code_is_parsed_and_has_a_handling_mode():
    codes = ["DH", "HV", "NU", "NP", "RE", "BA", "DBRTFPI", "RH", "ET", "HH", "HT", "PT", "IH",
             "HZ", "HX", "LH", "HF", "NL", "NI"]
    for c in codes:
        assert c in fp._KNOWN_SOURCES_FIXM30, c
        assert c in fp.FDPS_HANDLING, c
    assert fp.fdps_handling("QZ") == "unwritten"
    assert fp.fdps_handling("LH") == "merge" and fp.fdps_handling("HF") == "merge"   # 2026-12-03, from samples


def test_lh_and_hf_merge_the_arrival_estimate_only_never_off():
    t = time.time() - 600
    for code in ("LH", "HF"):
        p = parse_one(flight(code, rwy("actual", t) + "|" + rwy("estimated", t + 3600)))
        assert p["source"] == code and p["actual_departure"] == iso(t)
        assert fp._merge_fields(p) == {"arrival_time": fp._iso_epoch(iso(t + 3600))}
    assert fp.fdps_handling("NL") == "no_write" and fp.fdps_handling("HZ") == "heartbeat"


def test_dh_actual_departure_and_nu_assigned_altitude_are_extracted():
    t = time.time() - 600
    p = parse_one(flight("DH", rwy("actual", t) + "|" + rwy("estimated", t + 3600)))
    assert p["actual_departure"] == iso(t) and p["eta_estimated"] == iso(t + 3600)
    p = parse_one(flight("NU", rwy("actual", t) + "||<assignedAltitude><simple uom=\"FT\">35000</simple></assignedAltitude>"))
    assert p["assigned_altitude_ft"] == 35000 and p["actual_departure"] == iso(t)


def test_re_keeps_previous_code_out_of_squawk_and_hh_hold_fields():
    p = parse_one(flight("RE", "||<enRoute><beaconCodeAssignment><currentBeaconCode>4321</currentBeaconCode>"
                               "<previousBeaconCode>1234</previousBeaconCode></beaconCodeAssignment></enRoute>"))
    assert p["squawk"] == "4321" and p["previous_squawk"] == "1234"
    efc = time.time() + 900
    p = parse_one(flight("HH", f'||<agreed><route type="x"><holdFix fix="QQFIX" type="x"/></route></agreed>'
                               f'<enRoute><expectedFurtherClearanceTime time="{iso(efc)}"/></enRoute>'))
    assert p["hold_fix"] == "QQFIX" and p["efc_time"] == iso(efc)


def test_et_controlled_time_and_pointout_units():
    t = time.time() + 1800
    p = parse_one(flight("ET", rwy("estimated", t - 600).replace("</runwayTime>",
                                   f'<controlled time="{iso(t)}"/></runwayTime>') + "|"))
    assert p["controlled_departure"] == iso(t)
    p = parse_one(flight("HT", '||<enRoute><pointout><originatingUnit sectorIdentifier="10" unitIdentifier="ZDC" type="x"/>'
                               '<receivingUnit sectorIdentifier="25" unitIdentifier="ZNY" type="x"/></pointout></enRoute>'))
    assert p["pointout_unit"] == "ZNY" and p["pointout_sector"] == "25"


# ── merge writer ──────────────────────────────────────────────────────────────

def test_merge_never_nulls_fields_and_never_inserts(row):
    t = time.time() - 300
    assert fp.write_flight_event_merge(parse_one(flight("NP", "||<enRoute><beaconCodeAssignment>"
                                                        "<currentBeaconCode>4321</currentBeaconCode></beaconCodeAssignment></enRoute>",
                                                        ts=t)))
    assert get("squawk") == "4321"
    # the filed plan's fields survive the partial record
    assert get("origin") == "KDCA" and get("aircraft_type") == "B738" and get("registration") == "NQ1001"
    other = flight("NP", "||<enRoute><beaconCodeAssignment><currentBeaconCode>7777</currentBeaconCode>"
                         "</beaconCodeAssignment></enRoute>").replace(GUFI.encode(), b"us.fdps.other")
    assert fp.write_flight_event_merge(parse_one(other)) is False
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM flight_events").fetchone()[0] == 1


def test_an_older_message_cannot_overwrite_a_newer_one(row):
    now = time.time()
    newer = flight("NP", "||<enRoute><beaconCodeAssignment><currentBeaconCode>4321</currentBeaconCode>"
                         "</beaconCodeAssignment></enRoute>", ts=now)
    older = flight("NP", "||<enRoute><beaconCodeAssignment><currentBeaconCode>1111</currentBeaconCode>"
                         "</beaconCodeAssignment></enRoute>", ts=now - 120)
    assert fp.write_flight_event_merge(parse_one(newer))
    assert fp.write_flight_event_merge(parse_one(older)) is False
    assert get("squawk") == "4321"


def test_hv_sets_actual_on_and_closes_the_row(row):
    t = time.time() - 120
    p = parse_one(flight("HV", rwy("actual", t - 3600) + "|" + rwy("actual", t)))
    assert fp.write_flight_event_merge(p)
    assert get("actual_on_at") == pytest.approx(t, abs=1) and get("actual_off_at") == pytest.approx(t - 3600, abs=1)
    assert get("status") == "landed"


def test_ht_departure_time_is_not_trusted_as_off(row):
    t = time.time() - 120
    p = parse_one(flight("HT", rwy("actual", t) + "||<enRoute><pointout><receivingUnit sectorIdentifier=\"25\" "
                               "unitIdentifier=\"ZNY\" type=\"x\"/></pointout></enRoute>"))
    assert fp.write_flight_event_merge(p)
    assert get("actual_off_at") is None and get("sector") == "25" and get("controlling_facility") == "ZNY"


def test_hz_touches_updated_at_only(row):
    with db.conn() as c:
        c.execute("UPDATE flight_events SET updated_at=0 WHERE flight_id=?", (GUFI,))
    p = parse_one(flight("HZ", "||<enRoute><beaconCodeAssignment><currentBeaconCode>0001</currentBeaconCode>"
                               "</beaconCodeAssignment></enRoute>"))
    assert fp.write_flight_event_merge(p)
    assert get("updated_at") > 0 and get("squawk") == "1200"


def test_hh_records_a_hold_once(row):
    efc = time.time() + 900
    xml = flight("HH", f'||<agreed><route type="x"><holdFix fix="QQFIX" type="x"/></route></agreed>'
                       f'<enRoute><expectedFurtherClearanceTime time="{iso(efc)}"/></enRoute>')
    assert fp.write_flight_event_merge(parse_one(xml))
    assert fp.write_flight_event_merge(parse_one(xml)) is False
    with db.conn() as c:
        rows = c.execute("SELECT hold_fix FROM fdps_holds WHERE flight_id=?", (GUFI,)).fetchall()
    assert [r[0] for r in rows] == ["QQFIX"]


def test_merge_refuses_unknown_columns(row):
    with pytest.raises(ValueError):
        db_swim.merge_flight_event(GUFI, {"registration": "NQ9"}, None)


def test_dbrtfpi_full_plan_only_when_newer(row, monkeypatch):
    writes = []
    monkeypatch.setattr(fp, "write_flight_event", lambda parsed: writes.append(parsed["source"]) or True)
    now = time.time()
    assert fp.write_flight_event_merge(parse_one(flight("NP", "||<enRoute><beaconCodeAssignment>"
                                                        "<currentBeaconCode>4321</currentBeaconCode>"
                                                        "</beaconCodeAssignment></enRoute>", ts=now)))
    assert fp.write_flight_event_if_newer(parse_one(flight("DBRTFPI", ts=now - 600))) is False
    assert fp.write_flight_event_if_newer(parse_one(flight("DBRTFPI", ts=now + 1))) is True
    assert writes == ["DBRTFPI"] and get("fdps_msg_at") == pytest.approx(now + 1, abs=1)


# ── watched-flight OOOI ───────────────────────────────────────────────────────

def _watch(monkeypatch, calls):
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "get_active_entries", lambda **k: [{"id": "w1", "identifier": "QQQ101"}])
    monkeypatch.setattr(wl, "watchlist_event_hit", lambda *a, **k: calls.append(("hit", a[1])))
    import common.flight_instance as fi
    monkeypatch.setattr(fi, "match_watch_entry", lambda entries, cs, **k: entries[0] if cs == "QQQ101" else None)
    monkeypatch.setattr(db, "update_watchlist_oooi_phase_authoritative",
                        lambda eid, phase, source, updated_at: calls.append((phase, source)) or True)


def test_dh_asserts_off_through_the_gate_as_fdps(monkeypatch):
    calls = []
    _watch(monkeypatch, calls)
    fp.check_fdps_watchlist(parse_one(flight("DH", rwy("actual", time.time() - 300) + "|")))
    assert ("off", "fdps") in calls and any(c[0] == "hit" and "departed" in c[1] for c in calls)


def test_hv_asserts_on(monkeypatch):
    calls = []
    _watch(monkeypatch, calls)
    t = time.time() - 60
    fp.check_fdps_watchlist(parse_one(flight("HV", rwy("actual", t - 3600) + "|" + rwy("actual", t))))
    assert ("on", "fdps") in calls


def test_stale_or_future_actual_time_is_ignored(monkeypatch):
    calls = []
    _watch(monkeypatch, calls)
    fp.check_fdps_watchlist(parse_one(flight("DH", rwy("actual", time.time() - 4 * 3600) + "|")))
    fp.check_fdps_watchlist(parse_one(flight("DH", rwy("actual", time.time() + 3600) + "|")))
    assert calls == []


def test_unwatched_flight_gets_no_oooi(monkeypatch):
    calls = []
    _watch(monkeypatch, calls)
    fp.check_fdps_watchlist(parse_one(flight("DH", rwy("actual", time.time() - 300) + "|", cs="QQQ999")))
    assert calls == []
