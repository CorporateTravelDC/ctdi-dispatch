"""2026-12-09 (operator: flight alerts were not P4/P5 on landing).

TFMS airline OUT/OFF/ON/IN times are tier 40, so they usually take the OOOI phase lock first. The poller's later
same-phase write is then rejected by the authority gate, and its P4/P5 milestone never fired; the only push was
TFMS's own "OOOI update" at P3. Now the phase a TFMS message ADVANCES fires the milestone itself, with the poller's
wording and priorities (OUT 4, OFF 5, ON 5, IN 4), once per phase. Plain time updates stay P3.
Also: the TFMS inbound check (tfms_track_approach) is P4 on its own, and an airborne TFMS diversion is P4.
SYNTHETIC values (QQQ470, hex 000001, SYN-GUFI).
"""
from __future__ import annotations

import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import pytest

from common import db, push_policy
from ingest.parsers import tfms_parser as tp


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _msg(on_minutes_ago=None, in_minutes_ago=None, status="ACTIVE") -> ET.Element:
    now = datetime.now(timezone.utc)
    on = now - timedelta(minutes=on_minutes_ago) if on_minutes_ago is not None else now + timedelta(minutes=30)
    attrs = (f'airlineOutTime="{_iso(now - timedelta(hours=2))}" '
             f'airlineOffTime="{_iso(now - timedelta(hours=1, minutes=45))}" airlineOnTime="{_iso(on)}"')
    if in_minutes_ago is not None:
        attrs += f' airlineInTime="{_iso(now - timedelta(minutes=in_minutes_ago))}"'
    return ET.fromstring(
        "<fltdMessage><ncsmFlightModify><airlineData>"
        f"<flightStatusAndSpec><flightStatus>{status}</flightStatus></flightStatusAndSpec>"
        f"<flightTimeData {attrs}/></airlineData></ncsmFlightModify></fltdMessage>")


@pytest.fixture
def rig(monkeypatch):
    state = {"phase": "off"}
    hits = []
    entry = {"id": "wl-flight-qqq470-test", "identifier": "QQQ470", "hex_id": "000001", "origin": "KMCO",
             "destination": "KDCA"}

    def match(cs, **kw):
        return {**entry, "oooi_phase": state["phase"]}

    def write(eid, phase, source=None, updated_at=None):
        state["phase"] = phase
        return True

    monkeypatch.setattr(tp, "_qualified_aircraft_id", lambda m: ("QQQ470", "SYN-GUFI", "KMCO", "KDCA"))
    monkeypatch.setattr(tp, "_leg_context", lambda m, o, d: {})
    monkeypatch.setattr(tp, "_match_watchlist_flight", match)
    monkeypatch.setattr(tp, "_fire_tfms_watchlist_hit",
                        lambda e, s, d, priority=3: hits.append((d["watchlist_trigger"], priority, s)))
    monkeypatch.setattr(db, "upsert_flight_ooooi", lambda **kw: None)
    monkeypatch.setattr(db, "update_watchlist_oooi_phase_authoritative", write)
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "extend_auto_remove_for_delay", lambda *a, **k: None)
    return state, hits


def test_tfms_landing_fires_the_on_milestone_at_p5(rig):
    state, hits = rig
    tp._handle_flight_times(_msg(on_minutes_ago=2))
    assert state["phase"] == "on"
    assert hits == [("oooi_on", 5, "QQQ470 ON — wheels down / landed -- TFMS airline time "
                     + hits[0][2].rsplit(" ", 1)[-1])]


def test_tfms_at_gate_fires_the_in_milestone_at_p4(rig):
    state, hits = rig
    state["phase"] = "on"
    tp._handle_flight_times(_msg(on_minutes_ago=12, in_minutes_ago=1))
    assert [(k, p) for k, p, _ in hits] == [("oooi_in", 4)]


def test_same_phase_again_is_only_a_p3_time_update(rig):
    state, hits = rig
    tp._handle_flight_times(_msg(on_minutes_ago=2))
    tp._handle_flight_times(_msg(on_minutes_ago=2))           # resent: phase already ON
    assert [(k, p) for k, p, _ in hits] == [("oooi_on", 5), ("tfms_ooooi", 3)]


def test_future_estimates_never_fire_a_milestone(rig):
    state, hits = rig
    tp._handle_flight_times(_msg())                            # ON still 30 min ahead; OFF already held
    assert [(k, p) for k, p, _ in hits] == [("tfms_ooooi", 3)]


def test_registry_priorities(monkeypatch):
    store = {}
    monkeypatch.setattr(push_policy, "_load", lambda v, k, e, s: store.get((v, k, e, s)))
    monkeypatch.setattr(push_policy, "_store", lambda v, k, e, s, h, values, p, now:
                        store.__setitem__((v, k, e, s), {"semantic_hash": h, "values": values, "priority": p,
                                                         "decided_at": now}))
    now = time.time()
    approach = {"gufi": "SYN-GUFI", "destination": "KDCA", "eta": _iso(datetime.now(timezone.utc)),
                "minutes_out": 18.0}
    assert push_policy.decide("aviation", "tfms_track_approach", "e1", approach, 3, now=now).priority == 4
    assert push_policy.decide("aviation", "tfms_track_approach", "e1", approach, 3, now=now + 60).priority is None
    div = {"diversion_kind": "airborne", "destination": "KBWI", "star_name": None}
    assert push_policy.decide("aviation", "tfms_diversion", "e2", div, 4, now=now).priority == 4
    times = {"airlineOnTime": _iso(datetime.now(timezone.utc) + timedelta(minutes=30))}
    assert push_policy.decide("aviation", "tfms_ooooi", "e3", times, 3, now=now).priority == 3
    for phase, want in (("out", 4), ("in", 4)):
        assert push_policy.decide("aviation", f"oooi_{phase}", f"e-{phase}", {"phase": phase}, want,
                                  now=now).priority == 4
    for phase in ("off", "on"):
        assert push_policy.decide("aviation", f"oooi_{phase}", f"e-{phase}", {"phase": phase}, 5,
                                  now=now).priority == 5
