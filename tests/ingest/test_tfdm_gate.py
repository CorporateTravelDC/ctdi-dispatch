"""TFDM arrival gate pressure (2026-12-14, operator): predictedGateConflict, ramp region and TFDM's taxi-in estimates.

Every value is SYNTHETIC (docs/SYNTHETIC_FIXTURES.md: callsign QQQ123; ZZZA/ZZZB are placeholder aerodromes, ZZZZ
being ICAO's own "no code"). The XML follows the live TTP arrival shape (arrivalTaxiTime, predictedArrivalSpot
@spotRegion); the gate-conflict element has no live sample yet, so its reading is tested tolerantly.
"""
import pytest

from common import tfdm_gate as tg
from common import tfdm_authority as ta
from common import flight_instance as fi
from ingest.parsers import tfdm_parser as tp

XML = """<nas:NasMessage xmlns:nas="http://www.faa.aero/nas/4.1" xmlns:fx="http://www.fixm.aero/flight/4.0">
 <nas:flight>
  <fx:departure departurePointText="ZZZA">
   <nas:offBlockTime><nas:scheduled>2026-11-18T18:30:00.000Z</nas:scheduled></nas:offBlockTime>
  </fx:departure>
  <fx:arrival destinationPointText="ZZZB" type="X">
   <nas:runwayArrivalTime><nas:estimated source="X"><nas:time>2026-11-18T20:10:00.000Z</nas:time></nas:estimated>
   </nas:runwayArrivalTime>
   <nas:arrivalTaxiTime>
    <nas:estimatedArrivalMovementAreaTransitTime>PT8M</nas:estimatedArrivalMovementAreaTransitTime>
    <nas:estimatedArrivalRampTransitTime>PT5M</nas:estimatedArrivalRampTransitTime>
    <nas:totalEstimatedTaxiInTime>PT13M</nas:totalEstimatedTaxiInTime>
   </nas:arrivalTaxiTime>
   <nas:predictedArrivalSpot spotRegion="R1" source="X">S1</nas:predictedArrivalSpot>
   {conflict}
  </fx:arrival>
  <nas:flightIdentification aircraftIdentification="{cs}"/>
 </nas:flight>
</nas:NasMessage>"""


def rec(conflict="", cs="QQQ123", aerodrome="ZZZB"):
    r = tp.parse_ttp_message(XML.format(conflict=conflict, cs=cs).encode(),
                             {"DATA_GROUP": "FlightData", "AERODROME": aerodrome})["flights"][0]
    return r


@pytest.fixture(autouse=True)
def clean():
    tg.reset()
    ta._gate_pushed.clear()
    yield
    tg.reset()


def test_parser_reads_region_taxi_times_and_eta():
    r = rec()
    assert r["arrival_spot_region"] == "R1"
    assert (r["taxi_in_total_s"], r["taxi_in_ramp_s"], r["taxi_in_movement_s"]) == (780, 300, 480)
    assert r["runway_arrival_estimated"].startswith("2026-11-18T20:10")
    assert r["gate_conflict"] is None


@pytest.mark.parametrize("el,want", [
    ("<nas:predictedGateConflict/>", True),
    ("<nas:predictedGateConflict>true</nas:predictedGateConflict>", True),
    ("<nas:predictedGateConflict>false</nas:predictedGateConflict>", False),
    ('<nas:predictedGateConflict value="N"/>', False),
])
def test_gate_conflict_read_tolerantly(el, want):
    assert rec(el)["gate_conflict"] is want


def test_episode_opens_once_and_closes(monkeypatch):
    written = []
    monkeypatch.setattr(tg, "_write_episode", lambda o, c: written.append((o is not None, c is not None)))
    on = "<nas:predictedGateConflict/>"
    assert tg.observe(rec(on), now=1000.0) == "opened"         # first sight AND a conflict
    assert tg.observe(rec(on), now=1010.0) == "unchanged"
    assert tg.observe(rec(""), now=1020.0) == "closed"
    assert written == [(True, False), (False, True)]


def test_only_airline_callsigns_and_the_destination_publication():
    assert tg.observe(rec(cs="N000TS")) is None                  # private / registration-style: never stored
    assert tg.observe(rec(aerodrome="ZZZA")) is None             # the origin's copy of the arrival
    assert tg.observe(rec()) == "seen"


def test_hourly_counters_flush_to_the_table():
    from common import db
    tg.observe(rec("<nas:predictedGateConflict/>"), now=1000.0)
    tg.observe(rec(cs="QQQ124"), now=1000.0)
    assert tg.flush() == 1                                       # one (hour, airport, carrier, region) bucket
    with db.conn() as c:
        row = c.execute("SELECT arrivals, conflicts, taxi_in_total_sum, taxi_in_total_n FROM tfdm_arrival_hours "
                        "WHERE airport = 'ZZZB' AND carrier = 'QQQ' AND spot_region = 'R1'").fetchone()
        ep = c.execute("SELECT airport, carrier, spot_region, taxi_in_total_s FROM tfdm_gate_conflicts").fetchall()
    assert tuple(row) == (2, 1, 1560, 2)
    assert [tuple(e) for e in ep] == [("ZZZB", "QQQ", "R1", 780)]


def test_nothing_identifying_is_stored():
    from common import db
    tg.observe(rec("<nas:predictedGateConflict/>"), now=1000.0)
    tg.flush()
    with db.conn() as c:
        rows = [tuple(r) for r in c.execute("SELECT * FROM tfdm_gate_conflicts").fetchall()]
    assert rows and not any("QQQ123" in str(v) for r in rows for v in r)


def _entry(**kw):
    e = {"id": "wl-flight-qqq123-20261118", "identifier": "QQQ123", "origin": "ZZZA", "destination": "ZZZB",
         "entry_type": "flight", "oooi_phase": "off"}
    e.update(kw)
    return e


@pytest.fixture
def hits(monkeypatch):
    out = []
    monkeypatch.setattr(ta, "_hit", lambda e, s, d, p: out.append((s, d, p)))
    return out


def test_watched_arrival_gets_one_predicted_and_one_cleared_push(hits):
    now = fi.to_epoch("2026-11-18T19:30:00Z")
    on = rec("<nas:predictedGateConflict/>")
    assert ta.gate_alerts(_entry(), on, now) == ["tfdm_gate_conflict"]
    assert ta.gate_alerts(_entry(), on, now) == []                # already said
    assert ta.gate_alerts(_entry(), rec(""), now) == []          # absent says nothing
    assert ta.gate_alerts(_entry(), rec("<nas:predictedGateConflict>false</nas:predictedGateConflict>"), now) \
        == ["tfdm_gate_conflict"]
    assert [(d["state"], p) for _s, d, p in hits] == [("predicted", 4), ("cleared", 3)]
    assert "taxi-in estimate 13 min" in hits[0][0] and "ramp region R1" in hits[0][0]


def test_arrival_occurrence_fails_closed():
    now = fi.to_epoch("2026-11-18T19:30:00Z")
    assert ta.arrival_occurrence(_entry(), rec(aerodrome="ZZZA"), now) == "not_the_destination_publication"
    r = rec()
    r["runway_arrival_estimated"] = None
    assert ta.arrival_occurrence(_entry(), r, now) == "record_has_no_runway_eta"
    assert ta.arrival_occurrence(_entry(origin="ZZZC"), rec(), now) == "origin_disagrees"


def test_kind_registered_on_state():
    from common.push_policy_registry import KINDS
    assert KINDS[("aviation", "tfdm_gate_conflict")].identity == ("state",)
