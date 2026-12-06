"""
2026-11-29 (operator: "make sure watch lists check the operating carrier, not just the
marketing carrier, on all watchlist adds").

Every add path now looks for THIS leg's FDPS plan across every identity the watch can
fly under (fdps_predeparture.leg_plan): the number as given, its codeshare links, and
the regional partners with the same number. Before, the single add tried the operating
carrier only when the marketing number had no plan at all (another day's plan hid it),
the batch add never tried it, and the pending-identity sweep could expire a watch
"no plan filed" while the operating carrier's plan was on file. A partner counts only
when its plan is this occurrence's and both airports agree. Callsigns are synthetic.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from common import db  # noqa: E402
from common import fdps_predeparture as g  # noqa: E402
from common import flight_instance as fi  # noqa: E402


def ep(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


SCHED = "2026-11-18T18:35:00Z"
ENTRY = {"id": "wl-flight-dal9001-20261118", "identifier": "DAL9001", "origin": "KATL",
         "destination": "KDCA", "scheduled_departure": SCHED, "entry_type": "flight"}
NOW = ep("2026-11-18T17:00:00Z")
# another day's plan under the marketing number (arrived 11-16)
STALE = {"flight_id": "s", "airline": "DAL", "flight_num": "9001", "origin": "KATL", "destination": "KDCA",
         "status": "active", "departure_time": ep("2026-11-16T18:40:00Z"),
         "arrival_time": ep("2026-11-16T20:30:00Z"), "updated_at": ep("2026-11-16T20:31:00Z")}
# today's plan, filed under the regional partner
TODAY_EDV = {**STALE, "flight_id": "t", "airline": "EDV", "departure_time": ep("2026-11-18T18:40:00Z"),
             "arrival_time": ep("2026-11-18T20:30:00Z"), "updated_at": ep("2026-11-18T16:50:00Z")}


@pytest.fixture
def no_links(monkeypatch):
    monkeypatch.setattr(db, "get_codeshare_mapping_by_marketing", lambda *a, **k: [])
    monkeypatch.setattr(db, "get_codeshare_mapping_by_operating", lambda *a, **k: [])
    fi.clear_alias_cache()
    yield
    fi.clear_alias_cache()


def plans(**by_cs):
    return lambda cs: by_cs.get(cs)


def test_stale_marketing_plan_never_hides_the_operating_partners_plan(no_links):
    leg = g.leg_plan(ENTRY, now=NOW, get_plan=plans(DAL9001=STALE, EDV9001=TODAY_EDV))
    assert leg is not None
    assert leg[0] == "EDV9001" and leg[1] == "partner_fallback"
    assert leg[2]["flight_id"] == "t"


def test_leg_plan_records_the_shadow_score_once_and_binds_as_before(no_links, caplog):
    """2026-12-06 (operator): the shadow match score is logged once per (watch, plan) where the
    plan binds; the returned leg is unchanged (shadow mode)."""
    import logging
    g._scored.clear()
    with caplog.at_level(logging.INFO, logger="common.fdps_predeparture"):
        for _ in range(3):
            leg = g.leg_plan(ENTRY, now=NOW, get_plan=plans(DAL9001=STALE, EDV9001=TODAY_EDV))
    assert leg[0] == "EDV9001" and leg[2]["flight_id"] == "t"
    lines = [r.getMessage() for r in caplog.records if "flight_match shadow" in r.getMessage()]
    assert len(lines) == 1 and f"watch {ENTRY['id']} plan t score 92.5" in lines[0]
    assert "not enforced" in lines[0]
    g._scored.clear()


def test_same_day_plan_under_the_number_itself_wins_first(no_links):
    today_dal = {**TODAY_EDV, "airline": "DAL", "flight_id": "d"}
    leg = g.leg_plan(ENTRY, now=NOW, get_plan=plans(DAL9001=today_dal, EDV9001=TODAY_EDV))
    assert leg[0] == "DAL9001" and leg[1] == "identifier"


def test_partner_on_another_route_is_never_taken(no_links):
    elsewhere = {**TODAY_EDV, "origin": "KMSP"}
    assert g.leg_plan(ENTRY, now=NOW, get_plan=plans(DAL9001=STALE, EDV9001=elsewhere)) is None


def test_partner_with_an_unknown_airport_is_not_a_match(no_links):
    # a fallback needs both airports to agree positively; unknown is not agreement
    unknown = {**TODAY_EDV, "origin": None}
    assert g.leg_plan(ENTRY, now=NOW, get_plan=plans(EDV9001=unknown)) is None


def test_only_another_days_plans_gives_none(no_links):
    stale_edv = {**STALE, "airline": "EDV"}
    assert g.leg_plan(ENTRY, now=NOW, get_plan=plans(DAL9001=STALE, EDV9001=stale_edv)) is None


def test_a_failed_lookup_skips_that_identity(no_links):
    def get_plan(cs):
        if cs == "DAL9001":
            raise RuntimeError("db down")
        return TODAY_EDV if cs == "EDV9001" else None
    assert g.leg_plan(ENTRY, now=NOW, get_plan=get_plan)[0] == "EDV9001"


# ── the add paths ─────────────────────────────────────────────────────────────

@pytest.fixture
def route(monkeypatch, no_links):
    db.init_db_all()
    import web.routes.watchlist as wl_route
    monkeypatch.setattr(wl_route, "_fire_ntfy_dual", lambda **k: None)
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "seed_departure_phase_from_tfms", lambda entry: None, raising=False)
    by_cs = {"DAL9001": STALE, "EDV9001": TODAY_EDV}
    monkeypatch.setattr(db, "get_flight_plan_by_callsign", lambda cs, *a, **k: by_cs.get(cs))
    monkeypatch.setattr(db, "get_flight_plan_by_flight_num", lambda *a, **k: None)
    learned = []
    monkeypatch.setattr(db, "upsert_codeshare_mapping", lambda **k: learned.append(k))
    monkeypatch.setattr(g.fi, "fdps_plan_occurrence_rejection",
                        _at(NOW, g.fi.fdps_plan_occurrence_rejection))
    yield wl_route, learned


def _at(now, fn):
    def wrapped(entry, plan, sched=None, now_epoch=None):
        return fn(entry, plan, sched=sched, now_epoch=now if now_epoch is None else now_epoch)
    return wrapped


def test_single_add_reports_and_learns_the_operating_carrier(route):
    wl_route, learned = route
    from auth.auth import Tier
    resp = asyncio.run(wl_route.add_flight_watchlist(
        wl_route.FlightWatchlistRequest(identifier="DAL9001", origin="KATL", destination="KDCA",
                                        scheduled_departure=SCHED), tier=Tier.ADMIN))
    out = json.loads(resp.body)
    assert out["operating_callsign"] == "EDV9001"
    assert out["operating_relation"] == "partner_fallback"
    assert any(k["operating_carrier"] == "EDV" and k["marketing_carrier"] == "DAL" and
               k["source"] == "leg_plan_partner_fallback" for k in learned)


def test_batch_add_checks_the_operating_carrier_too(route):
    wl_route, learned = route
    from auth.auth import Tier
    body = wl_route.FlightBatchRequest(entries=[wl_route.FlightBatchItem(
        identifier="DAL9001", origin="KATL", destination="KDCA", scheduled_departure=SCHED)])
    out = json.loads(asyncio.run(wl_route.add_flight_watchlist_batch(body, tier=Tier.ADMIN)).body)
    assert out["added"][0]["operating_callsign"] == "EDV9001"
    assert any(k["operating_carrier"] == "EDV" for k in learned)


def test_reverse_match_is_never_learned_backwards(route, monkeypatch):
    wl_route, learned = route
    monkeypatch.setattr(g, "leg_plan", lambda entry, ident=None, **k: ("DAL9001", "partner_fallback_marketing",
                                                                        {**TODAY_EDV, "airline": "DAL"}))
    assert wl_route._batch_operating({**ENTRY, "identifier": "EDV9001"}, "EDV9001") == \
        ("DAL9001", "partner_fallback_marketing")
    assert learned == []


def test_pending_sweep_sees_the_operating_carriers_plan(route):
    from shared import pending_identity as pi
    assert pi._occurrence_plan(ENTRY)["flight_id"] == "t"


def test_unbound_watch_binding_includes_the_confirmed_partner(route):
    import shared.watchlist as wl
    assert "EDV9001" in wl._watch_callsigns(ENTRY, "DAL9001")
    assert wl._watch_callsigns({**ENTRY, "hex_id": "000001"}, "DAL9001") == ["DAL9001"]
