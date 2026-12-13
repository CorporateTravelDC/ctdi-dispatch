"""NAS disruption tripwire 0103 (spec v4 sections 3-7, 9; 2026-12-12): every trigger, the own-feed gate, breadth and
escalation, the one-open-event rule, signal dedupe on stable keys, the episode fold from 11.1/11.2 transitions and
the plain-sentence summary. Facility and airport ids are public FAA identifiers; advisory, NOTAM and message ids
are made up."""
from __future__ import annotations

import datetime as dt
import json

import pytest

from common import nas_disruption as nd
from common import nas_infra

T = dt.datetime(2026, 11, 17, 18, 25, tzinfo=dt.timezone.utc).timestamp()   # a Tuesday, not an AIRAC night


def _init():
    from common import db
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()


# ------------------------------------------------------------------------------------------------ triggers

def test_national_advisory_text_and_title():
    rows = [{"advisory_number": "0111", "title": "ATCSCC ADVZY 111 NATIONWIDE GROUND STOP", "body": "", "received_at": T},
            {"advisory_number": "0112", "title": "ATCSCC ADVZY 112 ZDC GDP", "body": "VOLUME", "received_at": T}]
    s = nd.advisory_signals(rows)
    assert [(x.trigger, x.key, x.level) for x in s] == [("national_advisory", "advzy:0111", "national")]


def test_gs_tripwire_is_folded_in_not_redone():
    rep = {"wide": True, "gs_facilities": ["BOS", "MDW", "ORD", "EWR", "JFK"],
           "equipment": {"level": "cluster", "first": T - 600, "facilities": ["BOS", "MDW", "ORD"], "reasons": ["EQ:X"]}}
    s = nd.gs_tripwire_signals(rep, T)
    assert {x.trigger for x in s} == {"gs_wide", "gs_equipment"} and all(x.level == "watch" for x in s)
    assert nd.gs_tripwire_signals({"wide": False, "equipment": {"level": "watch"}}, T) == []


def test_notam_nationwide_only_while_effective():
    n = [{"notam_id": "fixture-a", "text_body": "NATIONWIDE GROUND STOP ALL DEPARTURES", "effective_start": T - 60,
          "effective_end": T + 3600},
         {"notam_id": "fixture-b", "text_body": "NATIONWIDE GROUND STOP", "effective_start": T + 600, "effective_end": None},
         {"notam_id": "fixture-c", "text_body": "AIRPORT ATC ZERO 2300-0600", "effective_start": T - 60, "effective_end": None}]
    assert [x.key for x in nd.notam_signals(n, T)] == ["notam:fixture-a"]


def test_atis_nationwide_needs_two_fresh_airports():
    one = [{"airport": "KDCA", "body": "NATIONWIDE GROUND STOP IN EFFECT", "seen_at": T - 60}]
    assert nd.atis_signals(one, T) == []
    two = one + [{"airport": "KIAD", "body": "GROUND STOP NATIONWIDE", "seen_at": T - 120},
                 {"airport": "KBWI", "body": "NATIONWIDE GROUND STOP", "seen_at": T - 3 * 3600}]   # stale
    s = nd.atis_signals(two, T)
    assert len(s) == 1 and s[0].level == "national" and s[0].detail["airports"] == ["KDCA", "KIAD"]


def test_acars_atc_zero_phrase():
    assert nd.acars_signals([{"id": 1, "at": T, "text": "ZNY ATC ZERO EXPECT HOLDING"}])[0].trigger == "acars_atc_zero"
    assert nd.acars_signals([{"id": 2, "at": T, "text": "ATC ZEROED IN"}]) == []


def test_comms_restrictions_two_facilities_in_30_min():
    r = [{"facility": "ZDC", "reason": "EQ:FREQ outage", "start": T - 600},
         {"facility": "ZNY", "reason": "EQ:COMM", "start": T - 300},
         {"facility": "ZOB", "reason": "VOL:Compacted Demand", "start": T - 300}]
    s = nd.comms_signals(r, T)
    assert len(s) == 1 and s[0].detail["facilities"] == ["ZDC", "ZNY"]
    assert nd.comms_signals(r[:1] + r[2:], T) == []


def test_departure_collapse_with_arrival_guard():
    assert nd.collapse_signal(10, 100, 70, 100, T)[0].trigger == "departure_collapse"
    assert nd.collapse_signal(10, 100, 40, 100, T) == []          # arrivals fell too: our outage / DST, not NAS
    assert nd.collapse_signal(1, 10, 10, 10, T) == []             # too thin to judge


def test_stdds_and_tbfm_wrappers():
    from common import stdds_ismc, tbfm_infra
    ev = [(T - 60 * i, f"F{i}", "FAILED") for i in range(6)]
    s = nd.stdds_failed_signal(stdds_ismc.failed_facilities_signal(ev, T))
    assert s and s[0].trigger == "stdds_links_failed" and s[0].detail["count"] == 6
    ch = [{"artcc": a, "prev_apreq": "AUTO", "new_apreq": "MANUAL", "source_time": T - 60}
          for a in ("ZDC", "ZNY", "ZOB", "ZID")]
    t = nd.tbfm_manual_signal(tbfm_infra.manual_surge(ch, T))
    assert t and t[0].detail["count"] == 4


def test_swim_pause_all_feeds_quiet():
    assert nd.swim_pause_signal({"fdps": T - 900, "tbfm": T - 1200}, T)[0].trigger == "swim_pause"
    assert nd.swim_pause_signal({"fdps": T - 900, "tbfm": T - 30}, T) == []


def test_eram_no_baseline_then_learned_window():
    recent = [{"facility": "ZDC", "field": "operationalNativeStatus_140a", "new_state": "INA", "at": T}]
    s = nd.eram_signals(recent, [], history_span_days=5)
    assert s and s[0].level is None and s[0].detail["no_baseline"]
    hist = [{"facility": "ZDC", "at": T - d * 86400} for d in range(1, 6)]          # INA at this hour on 5 days
    assert nd.eram_signals(recent, hist, history_span_days=30) == []               # routine for ZDC
    other = [{"facility": "ZNY", "field": "operationalNativeStatus_140a", "new_state": "INA", "at": T}]
    assert nd.eram_signals(other, hist, history_span_days=30)[0].level == "watch"  # outside ZNY's window
    on = [{"facility": "ZDC", "field": "operationalNativeStatus_140a", "new_state": "ON2", "at": T}]
    assert nd.eram_signals(on, [], 30) == []


# ------------------------------------------------------------------------------------------------ own-feed gate

def test_gate_wifi_stall_1120_opens_nothing():
    """11-20 18:36Z: the WiFi stalled and the box failed over; every feed went quiet at once."""
    sig = nd.swim_pause_signal({f: T - 1200 for f in ("fdps", "stdds", "tbfm", "tfms")}, T)
    nd.gate(sig, {}, failover_active=True, load_tier=0)
    assert sig and all(s.our_feed for s in sig)
    assert nd.decide(None, sig, T, None) == {"action": "none"}


def test_gate_reboot_1121_opens_nothing():
    """11-21 04:30Z: the reboot left every session stale and reconnecting; STDDS 'failures' then are ours."""
    from common import stdds_ismc
    sig = nd.stdds_failed_signal(stdds_ismc.failed_facilities_signal(
        [(T - 30 * i, f"F{i}", "FAILED") for i in range(8)], T))
    sig += nd.swim_pause_signal({"fdps": T - 900, "stdds": T - 900}, T)
    nd.gate(sig, {"stdds": {"stale": True, "reconnecting": True}}, failover_active=False, load_tier=1)
    assert all(s.our_feed for s in sig)
    assert nd.decide(None, sig, T, None)["action"] == "none"


def test_gate_leaves_healthy_feed_signals_alone():
    sig = nd.comms_signals([{"facility": "ZDC", "reason": "EQ:FREQ", "start": T - 60},
                            {"facility": "ZNY", "reason": "EQ:FREQ", "start": T - 60}], T)
    nd.gate(sig, {"tfms": {"stale": False, "reconnecting": False}}, False, 0)
    assert not sig[0].our_feed and nd.decide(None, sig, T, None)["action"] == "open"


# ------------------------------------------------------------------------------------------------ breadth

def _samples(value_fn, days=30):
    return [(T - d * 86400 + m * 600, value_fn(d, m)) for d in range(1, days + 1) for m in (-6, 0, 6)]


def test_no_baseline_before_28_days():
    assert nd.baseline(_samples(lambda d, m: 2, days=10), T, T - 10 * 86400) is None
    assert nd.level_for(5, None) == "no_baseline"
    assert nd.level_for(2, None) == "normal"          # fewer than 3 sites is always normal


def test_levels_and_escalation():
    base = nd.baseline(_samples(lambda d, m: d % 4), T, T - 30 * 86400)
    assert base and base["max"] == 3
    assert nd.level_for(4, base) == "extreme"
    esc = nd.breadth_escalation({"tbfm": (20, "extreme"), "link": (6, "extreme"), "eq": (1, "normal")}, T)
    assert esc["state"] == "watch" and esc["push"] and nd.breadth_signal(esc, T)
    esc2 = nd.breadth_escalation({"tbfm": (5, "high"), "link": (4, "extreme")}, T)
    assert esc2["state"] == "elevated" and not esc2["push"]


def test_airac_night_never_pushes():
    eff = nd.AIRAC_ANCHOR + 11 * nd.AIRAC_CYCLE_S                        # an effective date in 2026
    assert nd.airac_night(eff + 3600) and not nd.airac_night(eff + 2 * 86400)
    esc = nd.breadth_escalation({"tbfm": (20, "extreme"), "link": (6, "extreme")}, eff + 3600)
    assert esc["airac"] and not esc["push"]


def test_place_level():
    assert nd.place_level(1, 0) == "new"
    assert nd.place_level(3, 0 * 28 + 2) == "unusual"
    assert nd.place_level(1, 28) == "usual"        # down once a day, every day: usual for that place
    assert nd.place_level(2, 28) == "raised"         # twice its daily usual in one window
    assert nd.place_level(2, 0 + 14) == "raised"


# ------------------------------------------------------------------------------------------------ events

def test_decide_open_upgrade_close_and_recovery_after_collapse():
    w = [nd.Signal("tbfm_manual", "k1", "watch", T)]
    assert nd.decide(None, w, T, T)["level"] == "watch"
    ev = {"id": 1, "level": "watch", "opened_at": T, "last_signal_at": T}
    n = [nd.Signal("national_advisory", "k2", "national", T + 60)]
    assert nd.decide(ev, n, T + 60, T + 60) == {"action": "upgrade", "level": "national",
                                                 "triggers": ["national_advisory"]}
    close = nd.decide(ev, [], T + 3700, T)
    assert close["action"] == "close" and close["closed_at"] > ev["opened_at"]
    assert nd.decide(ev, [], T + 600, T)["action"] == "none"


def test_summary_sentence_utc_with_et():
    base = {"p50": 1, "p95": 3, "p99": 5, "max": 8}
    s = nd.summary_sentence("TBFM interfaces went down", [f"Z{i:02d}" for i in range(20)], base, T, ["ZDC:WXIF"])
    assert s.startswith("20 TBFM interfaces went down in the last 30 min (Z00, Z01, Z02, Z03 +16 more)")
    assert "18:25Z (13:25 ET)" in s and "more than at any time in the last 28 days" in s and "Still down: ZDC:WXIF" in s


# ------------------------------------------------------------------------------------------------ I/O (SQLite twin)

def test_episode_fold_from_transitions_and_dedupe():
    _init()
    rows = [{"source": "tbfm_iface", "facility": "ZDC", "system": "WXIF", "field": "WXIF:ZDC", "new_state": "DN",
             "source_time": T, "received_at": T, "detail": json.dumps({"episode": "open", "ifs": "DN"})},
            {"source": "tbfm_iface", "facility": "ZDC", "system": "WXIF", "field": "WXIF:ZDC", "new_state": "UP",
             "source_time": T + 60, "received_at": T + 60, "detail": json.dumps({"episode": "close"})},
            {"source": "stdds_ls", "facility": "SCT", "system": "STARS", "field": "ls:SCT_STARS", "new_state": "FAILED",
             "source_time": T, "received_at": T, "detail": json.dumps({"link": "SCT_STARS",
                                                                       "episode_key": f"stdds_link|SCT|SCT_STARS|{nd.bucket(T)}"})},
            {"source": "stdds_ls", "facility": "SCT", "system": "STARS", "field": "ls:SCT_STARS", "new_state": "FAILED",
             "source_time": T + 5, "received_at": T + 5, "detail": json.dumps({"link": "SCT_STARS",
                                                                           "episode_key": f"stdds_link|SCT|SCT_STARS|{nd.bucket(T)}"})}]
    assert nas_infra.episodes_from_transitions(rows) == 3
    from common import db
    with db.conn() as c:
        eps = {r["episode_key"]: dict(r) for r in c.execute("SELECT * FROM nas_infra_errors").fetchall()}
    assert len(eps) == 2                                           # the flap folded into one episode
    assert eps[f"stdds_link|SCT|SCT_STARS|{nd.bucket(T)}"]["n_reports"] == 2


def test_advisory_and_datis_history_are_idempotent():
    _init()
    assert nas_infra.store_advisory("0111", "ZDC ZNY", "NATIONWIDE GROUND STOP", "text", T)
    assert nas_infra.store_advisory("0111", "ZDC ZNY", "NATIONWIDE GROUND STOP", "text", T + 60)
    assert nas_infra.store_datis("KDCA", "A", "INFO A", T) and nas_infra.store_datis("KDCA", "A", "INFO A", T + 60)
    from common import db
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM nas_advisories").fetchone()[0] == 1
        assert c.execute("SELECT COUNT(*) FROM datis_history").fetchone()[0] == 1


def test_signal_dedupe_on_stable_key():
    _init()
    from common import db
    s = nd.Signal("tbfm_manual", "manual:123", "watch", T)
    with db.conn() as c:
        nas_infra._ensure(c)
        assert nas_infra._insert_signal(c, s, None) is True
        assert nas_infra._insert_signal(c, nd.Signal("tbfm_manual", "manual:123", "watch", T + 300), None) is False


def test_run_opens_one_event_and_pushes_national_once(monkeypatch):
    _init()
    sent = []
    monkeypatch.setattr(nas_infra, "read_gs_report", lambda: None)
    monkeypatch.setattr(nas_infra, "read_failover", lambda: False)
    monkeypatch.setattr(nas_infra, "read_load_tier", lambda: 0)
    monkeypatch.setattr(nas_infra, "_send", lambda topic, *a, **k: sent.append(topic) or True)
    nas_infra.store_advisory("0111", "ZDC", "ATCSCC ADVZY 111 NATIONWIDE GROUND STOP", "", T - 60)
    r1 = nas_infra.run(now=T)
    assert r1["decision"]["action"] == "open" and r1["decision"]["level"] == "national"
    assert sent == ["nasinfra-alerts"]                              # NATIONAL: once, never per zone
    r2 = nas_infra.run(now=T + 600)                                  # same advisory again: no new signal, no push
    assert r2["decision"]["action"] == "none" and sent == ["nasinfra-alerts"]
    from common import db
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM nas_disruption_events WHERE closed_at IS NULL").fetchone()[0] == 1


def test_prune_respects_retention():
    _init()
    from common import db
    with db.conn() as c:
        nas_infra._ensure(c)
        c.execute("INSERT INTO nas_breadth_samples (kind, sampled_at, sites) VALUES ('link', 1000, 3)")
        c.execute("INSERT INTO nas_breadth_samples (kind, sampled_at, sites) VALUES ('link', ?, 3)",
                  (dt.datetime.now(dt.timezone.utc).timestamp(),))
    assert nas_infra.prune_nas_tripwire() >= 1
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM nas_breadth_samples").fetchone()[0] == 1


def test_push_kinds_registered():
    from common import push_policy_registry as reg
    for k in ("nasinfra_episode", "nasinfra_watch_open", "nasinfra_national_open", "nasinfra_escalation",
              "nasinfra_recovery"):
        assert reg.resolve("nas", k) is not None
