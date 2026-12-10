"""2026-12-09 (operator): airplanes.live is asked only BEFORE departure when no FDPS plan exists for the leg, and
never for a private aircraft (one flying under its own registration). Private aircraft are withheld by default:
their identity confirmation carries no tail, hex or link. The hex position link stays for cleared airframes.
Synthetic identifiers (QQQ123, Q-style marks, unassigned hexes; the one N-number shape is built at run time).
"""
from __future__ import annotations

import pytest

from shared import pending_identity as pi
from shared import watchlist as wl

PRIVATE_N = "N" + "1" + "QQ"          # registration shape (N + digit + letters), built at run time, not a real tail


def test_private_means_flying_under_its_own_registration():
    assert wl.is_private_watch({"identifier": PRIVATE_N})
    assert wl.is_private_watch({"identifier": "QQQ123", "registration": "QQQ123"})
    assert wl.is_private_watch({"identifier": "C-QQQQ"})
    assert not wl.is_private_watch({"identifier": "QQQ123", "registration": PRIVATE_N})
    assert not wl.is_private_watch({"identifier": "", "registration": ""})


@pytest.fixture
def plan(monkeypatch):
    from common import fdps_predeparture
    state = {"plan": None, "raise": False}

    def leg_plan(entry, ident=None, now=None, get_plan=None):
        if state["raise"]:
            raise RuntimeError("db down")
        return state["plan"]
    monkeypatch.setattr(fdps_predeparture, "leg_plan", leg_plan)
    return state


def test_gate_rules(plan):
    airline = {"identifier": "QQQ123", "oooi_phase": "pre_departure"}
    assert wl.remote_lookup_allowed(airline)[0] is True
    plan["plan"] = ("QQQ123", "identifier", {"origin": "KMCO"})
    assert wl.remote_lookup_allowed(airline) == (False, "an FDPS plan exists for this leg")
    plan["plan"] = None
    for phase in ("out", "off", "on", "in"):
        assert wl.remote_lookup_allowed({**airline, "oooi_phase": phase})[0] is False
    assert wl.remote_lookup_allowed({"identifier": PRIVATE_N, "oooi_phase": "pre_departure"})[0] is False
    plan["raise"] = True
    assert wl.remote_lookup_allowed(airline) == (False, "plan check unavailable")


@pytest.fixture
def dark(monkeypatch):
    """Every local source dark; record whether airplanes.live would be asked."""
    asked = []
    monkeypatch.setattr(wl, "_local_ac_by_callsign", lambda cs: None)
    monkeypatch.setattr(wl, "_local_ac_by_hex", lambda h: None)
    monkeypatch.setattr(wl, "_local_registry_hex_lookup", lambda cs: None)
    monkeypatch.setattr(wl, "_local_fdps_ac", lambda cs, entry=None: None)
    monkeypatch.setattr(wl, "_remote_ac_by_hex", lambda h: asked.append(("hex", h)) or None)
    monkeypatch.setattr(wl, "_remote_ac_by_callsign", lambda cs: asked.append(("callsign", cs)) or None)
    return asked


def test_airborne_watch_never_asks_airplanes_live(dark, plan):
    wl.resolve_flight_identity({"id": "wl-a", "notes": "", "hex_id": "0f1e2d", "oooi_phase": "off"}, "QQQ123")
    wl.resolve_flight_identity({"id": "wl-b", "notes": "", "oooi_phase": "on"}, "QQQ123")
    assert dark == []


def test_private_watch_never_asks_airplanes_live_even_before_departure(dark, plan):
    wl.resolve_flight_identity({"id": "wl-c", "notes": "", "hex_id": "0f1e2d", "registration": PRIVATE_N,
                                "oooi_phase": "pre_departure"}, PRIVATE_N)
    assert dark == []


def test_pre_departure_airline_with_no_plan_may_ask(dark, plan):
    wl.resolve_flight_identity({"id": "wl-d", "notes": "", "oooi_phase": "pre_departure"}, "QQQ123")
    assert dark and dark[0][0] == "callsign"


def test_pre_departure_airline_with_a_plan_does_not_ask(dark, plan):
    plan["plan"] = ("QQQ123", "identifier", {"origin": "KMCO"})
    wl.resolve_flight_identity({"id": "wl-e", "notes": "", "oooi_phase": "pre_departure"}, "QQQ123")
    assert dark == []


def test_private_identity_confirmation_is_withheld(monkeypatch):
    monkeypatch.setattr(pi, "is_withheld_identity", lambda h, r: False)     # not LADD-listed
    summary, withheld = pi.confirmed_summary("0f1e2d", PRIVATE_N, private=True)
    assert withheld is True and PRIVATE_N not in summary and "0f1e2d" not in summary
    summary, withheld = pi.confirmed_summary("0f1e2d", "Q7K2M")
    assert withheld is False and "0f1e2d" in summary
