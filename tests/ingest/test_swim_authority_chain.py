"""The watch authority chain stays up and current (operator 2026-12-03).

12-03: the thermal guard locked the stack down eight times (about five hours with no FDPS). Each
restore replayed the broker backlog (~93% position reports), the replay paused at load1 >= 30 and
then pushed load back to 40, and queued pre-departure watches got their plans after their
aircraft had left (JIA5150 MHT-DCA: airborne ~17:44Z, plan stored 17:58Z). Held here:
  * the authority feeds (fdps, tbfm, tfms, stdds) are never load-paused and never held by the
    weather tier, and the guard keeps them, the poller and the pusher up through a LOCKDOWN;
  * a stale FDPS position report is written only for a watched flight; plans always are;
  * the FDPS lag alarm (5 min) and the "possible false positive" note on escalatory watch
    pushes while catching up; no "no plan filed" expiry while catching up;
  * TFMS as a second feed for a queued watch, and pushes naming the operating carrier."""
import importlib.util
import inspect
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from common import swim_catchup  # noqa: E402
from ingest import swim_client as sc  # noqa: E402


# ── SWIM client ──────────────────────────────────────────────────────────────

def test_authority_feeds_default_and_weather_tier():
    assert sc.AUTHORITY_FEEDS == {"fdps", "tbfm", "tfms", "stdds"}
    assert not (sc._LOW_PRIORITY_FEEDS & sc.AUTHORITY_FEEDS)
    assert {"itws", "fns", "tfdm"} <= sc._LOW_PRIORITY_FEEDS


@pytest.mark.parametrize("feed,paused", [("stdds", False), ("tbfm", False), ("fdps", False),
                                         ("tfms", False), ("itws", True), ("tfdm", True)])
def test_weather_priority_holds_only_non_authority_feeds(monkeypatch, feed, paused):
    monkeypatch.setattr(sc._db, "get_bandwidth_priority", lambda: {"active": True, "priority": "weather"})
    assert sc._bandwidth_priority_says_pause(feed) is paused


def test_authority_feed_replay_gate_never_pauses():
    g = sc._ReplayGate(max_load=0.0, load_fn=lambda: 99.0, check_every_s=0)
    g.observe(3600)
    assert g.should_pause() is False
    src = inspect.getsource(sc._NmsFeedSession._connect_and_receive)
    assert "_ReplayGate(max_load=0.0) if feed_name in AUTHORITY_FEEDS else _ReplayGate()" in src


@pytest.fixture
def fdps(monkeypatch):
    from ingest.parsers import fdps_parser as fp
    box = {"written": [], "records": []}
    monkeypatch.setattr(fp, "parse_fdps_messages", lambda payload: [dict(r) for r in box["records"]])
    monkeypatch.setattr(fp, "write_flight_event", lambda p: box["written"].append(p["source"]) or True)
    monkeypatch.setattr(fp, "check_marine_one", lambda p: False)
    monkeypatch.setattr(fp, "check_fdps_watchlist", lambda p: None)
    monkeypatch.setattr(sc, "_note_stale_track_skipped", lambda: box.setdefault("skipped", []).append(1))
    yield box
    sc._MSG_AGE.s = None


def test_stale_position_of_unwatched_flight_is_not_written(fdps, monkeypatch):
    monkeypatch.setattr(sc, "_fdps_watched", lambda p: False)
    fdps["records"] = [{"source": "TH", "callsign": "SWA1"}, {"source": "FH", "callsign": "SWA2"},
                       {"source": "CL", "callsign": "SWA3"}]
    sc._MSG_AGE.s = 600.0
    sc._handle_fdps_message(b"<x/>")
    assert fdps["written"] == ["FH", "CL"] and len(fdps["skipped"]) == 1


def test_stale_position_of_watched_flight_and_live_positions_are_written(fdps, monkeypatch):
    monkeypatch.setattr(sc, "_fdps_watched", lambda p: p["callsign"] == "JIA5150")
    fdps["records"] = [{"source": "TH", "callsign": "JIA5150"}, {"source": "TH", "callsign": "SWA1"}]
    sc._MSG_AGE.s = 600.0
    sc._handle_fdps_message(b"<x/>")
    assert fdps["written"] == ["TH"]
    fdps["written"].clear()
    sc._MSG_AGE.s = 30.0
    sc._handle_fdps_message(b"<x/>")
    assert fdps["written"] == ["TH", "TH"]


def test_unreadable_watchlist_counts_as_watched(monkeypatch):
    import shared.watchlist as wl
    monkeypatch.setattr(wl, "get_active_entries", lambda **k: (_ for _ in ()).throw(RuntimeError("db")))
    assert sc._fdps_watched({"callsign": "SWA1"}) is True


# ── thermal guard ────────────────────────────────────────────────────────────

@pytest.fixture
def guard(monkeypatch):
    spec = importlib.util.spec_from_file_location("tig_auth", ROOT / "scripts/thermal-ingest-guard.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    calls = []
    monkeypatch.setattr(m, "feed_ctl", lambda action, target, cfg=None: calls.append(("feed", action, target)))
    monkeypatch.setattr(m, "_user_unit_ctl", lambda action, unit: calls.append(("unit", action, unit)))
    monkeypatch.setattr(m, "_serial_bringup", lambda cfg, action, units: calls.append(("serial", action, list(units))))
    return m, calls


def test_lockdown_keeps_the_authority_chain(guard):
    m, calls = guard
    assert m.LOCKDOWN_KEEP_FEEDS == ["fdps", "stdds", "tfms", "tbfm"]
    assert m.LOCKDOWN_SHED_FEEDS == ["itws", "notam"]
    m._lockdown_stop_stack()
    assert ("feed", "stop", "itws,notam") in calls and ("feed", "stop", "core") in calls
    stopped_units = [c[2] for c in calls if c[0] == "unit"]
    assert stopped_units == ["corporatetraveldc-runner"]
    assert not any(c[0] == "feed" and c[2] == "all" for c in calls)


def test_restore_never_restarts_kept_units_and_starts_only_down_ones(guard, monkeypatch):
    m, calls = guard
    monkeypatch.setattr(m, "_user_unit_is_active", lambda u: u != "corporatetraveldc-ingest-tbfm")
    m._lockdown_start_stack({})
    serial = [c for c in calls if c[0] == "serial"]
    assert serial[0] == ("serial", "start", ["corporatetraveldc-ingest-tbfm"])
    restarted = [u for c in serial if c[1] == "restart" for u in c[2]]
    assert not any(k in u for u in restarted for k in ("fdps", "tbfm", "tfms", "stdds", "poller", "pusher"))


def test_stale_tier_check_ignores_kept_feeds(guard, monkeypatch):
    m, _ = guard
    monkeypatch.setattr(m, "_feed_is_active", lambda f: f in ("fdps", "stdds", "tfms", "tbfm"))
    assert m._reconcile_stale_tier(2, "fdps", "stdds") == 2
    monkeypatch.setattr(m, "_feed_is_active", lambda f: f == "itws")
    assert m._reconcile_stale_tier(2, "fdps", "stdds") == 0


# ── catch-up state, lag alarm, escalatory note ──────────────────────────────

def test_lag_unknown_never_tags():
    boom = lambda now: (_ for _ in ()).throw(RuntimeError("db"))  # noqa: E731
    assert swim_catchup.fdps_lag_s(1000.0, read=boom) is None
    assert swim_catchup.tag_escalatory("identity_still_pending", "x", 4, 1000.0, read=boom) == ("x", 4, False)


def test_escalatory_push_is_marked_and_lowered_while_catching_up():
    behind = lambda now: 400.0  # noqa: E731
    current = lambda now: 60.0  # noqa: E731
    s, p, t = swim_catchup.tag_escalatory("fdps_plan_missing_predeparture", "no plan", 4, 0.0, read=behind)
    assert t and p == 3 and s.endswith("(possible false positive: SWIM catch-up in progress)")
    assert swim_catchup.tag_escalatory("fdps_cl", "cancelled", 4, 0.0, read=behind) == ("cancelled", 4, False)
    assert swim_catchup.tag_escalatory("identity_still_pending", "x", 4, 0.0, read=current) == ("x", 4, False)
    assert swim_catchup.tag_escalatory("identity_still_pending", "x", 1, 0.0, read=behind)[1] == 1


def test_lag_alarm_fires_once_and_clears_once(monkeypatch):
    monkeypatch.setitem(swim_catchup._alarm, "on", False)
    sent = []
    push = lambda title, body, prio: sent.append((title, prio))  # noqa: E731
    lag = {"v": 299.0}
    rd = lambda now: lag["v"]  # noqa: E731
    assert swim_catchup.LAG_ALARM_S == 300
    assert swim_catchup.check_lag_alarm(0.0, read=rd, push=push) is None
    lag["v"] = 300.0
    assert swim_catchup.check_lag_alarm(60.0, read=rd, push=push) == "alarm"
    assert swim_catchup.check_lag_alarm(120.0, read=rd, push=push) is None
    lag["v"] = 900.0       # no FDPS row in the window at all
    assert swim_catchup.check_lag_alarm(180.0, read=rd, push=push) is None
    lag["v"] = 45.0
    assert swim_catchup.check_lag_alarm(600.0, read=rd, push=push) == "clear"
    assert [t for t, _ in sent] == ["SWIM FDPS lagging", "SWIM FDPS caught up"]


# ── pending sweep: expiry hold and the TFMS second feed ─────────────────────

def _watch(**kw):
    e = {"id": "AAL5150-20261203", "identifier": "AAL5150", "origin": "KMHT", "destination": "KDCA",
         "entry_type": "flight", "hex_id": "", "registration": "", "added_at": "2026-12-03T15:00:00Z"}
    e.update(kw)
    return e


def test_no_expiry_while_catching_up(monkeypatch):
    from shared import pending_identity as pi
    import shared.watchlist as wl
    from common import db
    hits, deleted = [], []
    monkeypatch.setattr(wl, "watchlist_event_hit", lambda *a, **k: hits.append(a))
    monkeypatch.setattr(db, "delete_watchlist_entry", lambda i: deleted.append(i))
    monkeypatch.setattr(pi, "_has_occurrence_plan", lambda e: False)
    after_day = time.mktime((2026, 12, 5, 12, 0, 0, 0, 0, -1))
    monkeypatch.setattr(swim_catchup, "catching_up", lambda now=None, read=None: True)
    out = pi.sweep([_watch()], now=after_day)
    assert out["expiry_held"] == 1 and not hits and not deleted
    monkeypatch.setattr(swim_catchup, "catching_up", lambda now=None, read=None: False)
    out = pi.sweep([_watch()], now=after_day)
    assert out["expired"] == 1 and deleted == ["AAL5150-20261203"]


def test_tfms_departed_row_tracks_a_queued_watch(monkeypatch):
    from shared import pending_identity as pi
    from common import fdps_predeparture as fpd
    monkeypatch.setattr(fpd, "candidate_identities",
                        lambda i, o=None, d=None: [("AAL5150", "identifier"), ("JIA5150", "partner_fallback")])
    off = "2026-12-03T17:44:00Z"
    rows = {"JIA5150": {"flight_status": "ACTIVE", "origin": "KMHT", "destination": "KDCA",
                        "airline_off_time": off, "airline_out_time": "2026-12-03T17:30:00Z"}}
    now = time.mktime((2026, 12, 3, 18, 0, 0, 0, 0, 0)) - time.timezone
    monkeypatch.setattr(sys.modules["common.flight_instance"], "tfms_status_departed",
                        lambda s: str(s).upper() == "ACTIVE")
    got = pi.swim_tracked(_watch(), now, get_ooooi=rows.get)
    assert got["state"] == "tracked_off" and got["callsign"] == "JIA5150"
    assert got["text"].startswith("airborne as JIA5150 per TFMS (17:44Z")
    # a partner row whose destination is unknown does not count
    rows["JIA5150"]["destination"] = None
    assert pi.swim_tracked(_watch(), now, get_ooooi=rows.get) is None


# ── push wording: operating carrier ─────────────────────────────────────────

@pytest.mark.parametrize("detail,want", [
    ({"callsign": "JIA5150"}, "JIA5150"),
    ({"callsign": "AAL5150"}, None),
    ({"callsign": "AA5150"}, None),       # the same flight spelled IATA
    ({"callsign": "Q4K7XZ"}, None),       # never a tail (synthetic Q mark)
])
def test_operated_as(detail, want):
    from shared.watchlist import _operated_as
    assert _operated_as(_watch(), detail) == want
