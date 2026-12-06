"""Flight matching (operator work order 2026-12-03, built 2026-12-06).

1a/1b  an FDPS CL keeps its own status; only a non-ACTIVE CL pages a watch
1c     a CL never erases a stored position
1e     a TFMS cancellation is held (p3 note, never a p4 page) while flight_events shows the leg flying
2      a TBFM sequence reaches a watch only for its own destination
3      one ops-health mismatch push per watch occurrence (common.flight_mismatch)

Identifiers are from docs/SYNTHETIC_FIXTURES.md (QQQ123, UAL9999, the AAA01234-... GUFI family).
"""
import xml.etree.ElementTree as ET

import pytest

import common.db as db
from common import flight_instance as fi
from common import flight_mismatch

GUFI1 = "AAA01234-5678-9abc-def0-000000000001"
GUFI2 = "AAA01234-5678-9abc-def0-000000000002"
WATCH = {"id": "wl-flight-qqq123-20261206", "entry_type": "flight", "identifier": "QQQ123",
         "origin": "KORD", "destination": "KDCA", "scheduled_departure": None, "hex_id": None,
         "registration": None}


@pytest.fixture
def env(monkeypatch):
    db.init_db_all()
    from common import db_swim
    db_swim.init_db_swim_v41()
    db_swim.init_db_swim_fdps_merge()          # actual_off_at
    fi.clear_alias_cache()
    flight_mismatch.clear()
    entries = [dict(WATCH)]
    hits, pushes = [], []
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "get_active_entries", lambda entry_type=None, cached=False: entries)
    monkeypatch.setattr(wl, "watchlist_event_hit",
                        lambda eid, summary, detail, priority=3: hits.append((eid, summary, priority)))
    from common import platform_sentinels as ps
    monkeypatch.setattr(ps, "push", lambda kind, msg, **kw: pushes.append((kind, msg, kw)) or True)
    yield {"entries": entries, "hits": hits, "pushes": pushes}
    fi.clear_alias_cache()
    flight_mismatch.clear()


def _flight_event(fid, *, dest="KDCA", status="active", lat=None, lon=None, off=None, num="123", airline="QQQ"):
    db.upsert_flight_event(flight_id=fid, airline=airline, flight_num=num, origin="KORD", destination=dest,
                           aircraft_type=None, departure_time=None, arrival_time=None, status=status,
                           position_lat=lat, position_lon=lon, altitude_ft=31000 if lat else None,
                           ground_speed_kt=440 if lat else None, raw_json="{}")
    if off is not None:
        with db.conn() as c:
            c.execute("UPDATE flight_events SET actual_off_at=? WHERE flight_id=?", (off, fid))


# ── 1a/1b: CL status and the watch push ──────────────────────────────────────

def _cl(status):
    return {"source": "CL", "callsign": "QQQ123", "gufi": GUFI1, "origin": "KORD",
            "destination": "KDCA", "flight_status": status}


def test_cl_active_is_logged_never_pushed(env, monkeypatch):
    from ingest.parsers import fdps_parser
    nas = []
    monkeypatch.setattr(fdps_parser, "_fire_fdps_nas_alert", lambda *a, **k: nas.append(a))
    fdps_parser.check_fdps_watchlist(_cl("ACTIVE"))
    assert env["hits"] == [] and nas == []


def test_cl_not_active_still_pages_p4(env, monkeypatch):
    from ingest.parsers import fdps_parser
    monkeypatch.setattr(fdps_parser, "_fire_fdps_nas_alert", lambda *a, **k: None)
    fdps_parser.check_fdps_watchlist(_cl("CANCELLED"))
    assert [(e, p) for e, _s, p in env["hits"]] == [(WATCH["id"], 4)]
    assert "cancelled (FDPS CL)" in env["hits"][0][1]


# ── 1c: a CL never erases a position ─────────────────────────────────────────

def _row(fid):
    with db.conn() as c:
        return dict(c.execute("SELECT * FROM flight_events WHERE flight_id=?", (fid,)).fetchone())


def test_upsert_keep_position_coalesces_only_when_asked(env):
    _flight_event(GUFI1, lat=39.1, lon=-77.2)
    db.upsert_flight_event(flight_id=GUFI1, airline="QQQ", flight_num="123", origin="KORD",
                           destination="KDCA", aircraft_type=None, departure_time=None, arrival_time=None,
                           status="cancelled", position_lat=None, position_lon=None, altitude_ft=None,
                           ground_speed_kt=None, raw_json="{}", keep_position=True)
    r = _row(GUFI1)
    assert (r["position_lat"], r["position_lon"], r["altitude_ft"], r["ground_speed_kt"]) == (39.1, -77.2, 31000, 440)
    assert r["status"] == "cancelled"
    # a newer position still replaces it
    db.upsert_flight_event(flight_id=GUFI1, airline="QQQ", flight_num="123", origin="KORD",
                           destination="KDCA", aircraft_type=None, departure_time=None, arrival_time=None,
                           status="active", position_lat=39.3, position_lon=-77.0, altitude_ft=20000,
                           ground_speed_kt=400, raw_json="{}", keep_position=True)
    assert _row(GUFI1)["position_lat"] == 39.3
    # without it (every non-CL code) the upsert writes exactly what it was given, as before
    db.upsert_flight_event(flight_id=GUFI1, airline="QQQ", flight_num="123", origin="KORD",
                           destination="KDCA", aircraft_type=None, departure_time=None, arrival_time=None,
                           status="active", position_lat=None, position_lon=None, altitude_ft=None,
                           ground_speed_kt=None, raw_json="{}")
    assert _row(GUFI1)["position_lat"] is None


def test_write_flight_event_cl_keeps_the_stored_position(env, monkeypatch):
    from ingest.parsers import fdps_parser
    _flight_event(GUFI1, lat=39.1, lon=-77.2)
    for status in ("ACTIVE", "CANCELLED"):
        assert fdps_parser.write_flight_event({**_cl(status), "raw_xml": "<x/>"})
        r = _row(GUFI1)
        assert (r["position_lat"], r["position_lon"]) == (39.1, -77.2)
        assert r["status"] == status.lower()


# ── 1e: TFMS cancellation held while FDPS shows the leg flying ───────────────

def _cancel_msg(callsign="QQQ123", dep="KORD", arr="KDCA", gufi=GUFI1):
    return ET.fromstring(
        f'<fltdMessage msgType="flightPlanCancellation" acid="{callsign}" depArpt="{dep}" arrArpt="{arr}" '
        f'fdTrigger="FD_FLIGHT_CANCEL_MSG" sourceTimeStamp="2026-12-06T01:00:00Z">'
        f"<flightPlanCancellation><qualifiedAircraftId><aircraftId>{callsign}</aircraftId>"
        f"<gufi>{gufi}</gufi><departurePoint><airport>{dep}</airport></departurePoint>"
        f"<arrivalPoint><airport>{arr}</airport></arrivalPoint></qualifiedAircraftId>"
        "</flightPlanCancellation></fltdMessage>")


@pytest.fixture
def tfms_fired(env, monkeypatch):
    from ingest.parsers import tfms_parser as tp
    fired = []
    monkeypatch.setattr(tp, "_fire_tfms_watchlist_hit",
                        lambda e, s, d, priority=3: fired.append((s, priority, d)))
    return fired


@pytest.mark.parametrize("kw,why", [
    ({"status": "active"}, "active"),
    ({"status": "proposed", "lat": 39.1, "lon": -77.2}, "position"),
    ({"status": "proposed", "off": 1_790_000_000.0}, "OFF"),
])
def test_tfms_cancel_is_held_when_fdps_shows_flying(tfms_fired, kw, why):
    from ingest.parsers import tfms_parser as tp
    _flight_event(GUFI1, **kw)
    tp._handle_flight_plan_cancellation(_cancel_msg())
    (summary, prio, detail), = tfms_fired
    assert prio == 3 and why in detail["held_flying"] and "but FDPS" in summary


def test_tfms_cancel_pages_when_fdps_has_no_flying_evidence(tfms_fired):
    from ingest.parsers import tfms_parser as tp
    _flight_event(GUFI1, status="proposed")
    tp._handle_flight_plan_cancellation(_cancel_msg())
    assert [(p, d["held_flying"]) for _s, p, d in tfms_fired] == [(4, None)]


def test_tfms_cancel_ignores_fdps_rows_for_another_route(tfms_fired):
    from ingest.parsers import tfms_parser as tp
    _flight_event(GUFI2, status="active", dest="KDEN")          # same number, other leg, no GUFI match
    tp._handle_flight_plan_cancellation(_cancel_msg(gufi="AAA01234-5678-9abc-def0-000000000009"))
    assert [p for _s, p, _d in tfms_fired] == [4]


def test_held_tfms_cancel_is_a_p3_in_the_push_policy_and_a_later_real_one_still_pages():
    from common import push_policy_registry as reg
    rule = reg.resolve("aviation", "tfms_flight_plan_cancellation")
    assert rule.downgrade_if == ("held_flying",) and rule.identity == ("held_flying",)


# ── 2: TBFM only for the watch's destination ─────────────────────────────────

def _seq(apt, eta="2026-10-11T20:00:00Z", cs="QQQ123"):
    return {"flight_id": cs, "meter_fix": "CAVLR", "eta": eta, "apt": apt, "dap": "KORD",
            "facility": "ZDC", "eta_kind": "rwy"}


@pytest.fixture
def tbfm(env, monkeypatch):
    from ingest.parsers import tbfm_parser as bp
    from common.push_dedup import PushDedup
    monkeypatch.setattr(bp, "_now_epoch", lambda: 1791676800.0)        # 2026-10-11T00:00Z
    monkeypatch.setattr(bp, "_TBFM_WATCHLIST_DEDUP", PushDedup("tbfm_watch_flightmatch", 1800))
    monkeypatch.setattr(db, "update_watchlist_tbfm_status", lambda *a, **k: None)
    return bp


def test_tbfm_applies_to_a_leg_watch_only_for_its_destination(tbfm, env):
    tbfm._check_tbfm_watchlist_hits([_seq("IAD")])
    assert env["hits"] == []
    tbfm._check_tbfm_watchlist_hits([_seq("DCA")])
    assert [e for e, _s, _p in env["hits"]] == [WATCH["id"]]


def test_tbfm_watch_without_destination_uses_the_fdps_plan(tbfm, env):
    env["entries"][:] = [{**WATCH, "destination": None}]
    tbfm._check_tbfm_watchlist_hits([_seq("DCA")])
    assert env["hits"] == []                                  # no plan: unknown is not agreement
    _flight_event(GUFI1, dest="KDCA")
    tbfm._check_tbfm_watchlist_hits([_seq("DCA")])
    assert len(env["hits"]) == 1


# ── 3: mismatch alert ────────────────────────────────────────────────────────

def test_tbfm_fdps_destination_disagreement_pushes_once(tbfm, env):
    _flight_event(GUFI1, dest="KIAD")                         # FDPS: IAD; TBFM meters DCA; watch DCA
    tbfm._check_tbfm_watchlist_hits([_seq("DCA")])
    tbfm._check_tbfm_watchlist_hits([_seq("DCA", eta="2026-10-11T20:05:00Z")])
    assert [k for k, _m, _kw in env["pushes"]] == ["flight_match_mismatch"]
    kind, msg, kw = env["pushes"][0]
    assert kw["entity"] == WATCH["id"] and kw["detail"]["state"] == "mismatch"
    assert kw["detail"]["occurrence"] == "20261206" and "TBFM" in msg


def test_own_identity_rejected_on_airports_pushes_once(env):
    from ingest.parsers import tfms_parser as tp
    for _ in range(3):
        assert tp._match_watchlist_flight("QQQ123", origin="KBOS", destination="KMIA") is None
    assert len(env["pushes"]) == 1
    assert env["pushes"][0][2]["detail"]["reason"] == "origin_mismatch"


@pytest.mark.parametrize("origin,dest", [
    ("KDCA", "KORD"),          # the return leg (cross_direction)
    ("KBOS", "KORD"),          # the leg before, on a through flight
    ("KDCA", "KMIA"),          # the leg after
])
def test_return_and_adjacent_legs_never_push(env, origin, dest):
    from ingest.parsers import tfms_parser as tp
    assert tp._match_watchlist_flight("QQQ123", origin=origin, destination=dest) is None
    assert env["pushes"] == []


def test_another_time_of_day_never_pushes(env):
    from ingest.parsers import tfms_parser as tp
    env["entries"][:] = [{**WATCH, "scheduled_departure": "2026-12-06T13:00:00Z"}]
    assert tp._match_watchlist_flight("QQQ123", origin="KBOS", destination="KMIA",
                                      sched_dep="2026-12-06T22:00:00Z") is None
    assert env["pushes"] == []


def test_mismatch_push_kind_is_registered_once_per_occurrence():
    from common import push_policy_registry as reg
    rule = reg.resolve("platform_ops", "flight_match_mismatch")
    assert rule is not None and rule.cls == "status" and rule.identity == ("state", "occurrence")


def test_mismatch_push_never_names_a_non_airline_callsign():
    flight_mismatch.clear()
    got = []
    flight_mismatch.report(WATCH, source="tfms", reason="origin_mismatch", callsign="N000TS",
                           origin="KBOS", destination="KMIA", push=lambda *a, **k: got.append(a[1]))
    assert got and "N000TS" not in got[0] and "the flight" in got[0]
    flight_mismatch.clear()
