"""Nationwide ground stop, ground delay program and EDCT flow alerts (common.flow_alerts) with the airport priority
tiers on top (common.airport_priority), operator 2026-12-24. Airports QAA/QBB/QCC/QDD and centres QZZ/QZY are
placeholders; programs, counts and times are made up."""
from __future__ import annotations

import datetime as dt
import json
import time

import pytest

from common import airport_priority as ap
from common import flow_alerts as fa
from common import push_policy_registry as reg

T = dt.datetime(2026, 11, 17, 18, 25, tzinfo=dt.timezone.utc).timestamp()   # 13:25 ET: outside the quiet windows
QUIET = dt.datetime(2026, 11, 18, 2, 30, tzinfo=dt.timezone.utc).timestamp()  # 21:30 ET: inside one


def _iso(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prog(typ, fac, pid=None, end=T + 3600, avg=None, reason="WEATHER / SNOW-ICE", source="tfms", status="ACTIVE",
         at=T):
    raw = {"type": typ, "facility": fac, "start_time": T - 600, "end_time": end, "reason": reason, "status": status,
           "center": "QZZ", "avg_delay_minutes": avg, "max_delay_minutes": (avg * 2 if avg else None)}
    return {"program_id": pid or f"{typ}-{fac}-1", "type": typ, "facility": fac, "source": source,
            "raw_json": json.dumps(raw), "fetched_at": at}


def stat(el, n, avg, mx, seen=T, typ="GDP", state="ACTUAL", end=None):
    return {"elem_name": el, "parameters_type": typ, "tmi_state": state, "affected_flights": n,
            "avg_delay_after_min": avg, "max_delay_after_min": mx, "cumulative_end_time": end and _iso(end),
            "event_end_time": None, "last_seen": _iso(seen)}


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(fa, "SENDER", lambda n: out.append(n) or True)
    monkeypatch.setattr(fa, "_quiet", lambda now: now == QUIET)
    monkeypatch.delenv("NAS_PROGRAM_PUSH_SCOPE", raising=False)
    return out


def test_read_programs_prefers_tfms_and_skips_planned_and_other_types():
    rows = [prog("GS", "QAA", pid="rest-1", source="rest", at=T + 60), prog("GS", "QAA", pid="tfms-1"),
            prog("GDP", "KQBB", status="PLANNED"), prog("MIT", "QCC")]
    p = fa.read_programs(rows)
    assert list(p) == ["GS:QAA"] and p["GS:QAA"]["program_id"] == "tfms-1"


def test_first_pass_seeds_quietly_with_one_on_notice(sent):
    out = fa.run([prog("GS", "QAA"), prog("GDP", "QBB", avg=40)], [stat("QBB", 80, 40, 90)], T, set())
    assert len(sent) == 1 and sent[0]["kind"] == fa.KIND_DIGEST and "1 ground stop" in sent[0]["message"]
    assert out == [f"{fa.KIND_DIGEST}:seed:sent"]
    fa.run([prog("GS", "QAA"), prog("GDP", "QBB", avg=40)], [stat("QBB", 80, 40, 90)], T + 600, set())
    assert len(sent) == 1                                            # nothing changed: nothing pushed


def test_nationwide_start_change_and_end_once_each(sent):
    fa.run([], [], T, set())                                         # seed
    sent.clear()
    fa.run([prog("GS", "QBB")], [], T + 600, set())
    assert [(n["kind"], n["priority"], n["tier"]) for n in sent] == [(fa.KIND_STATUS, 3, "national")]
    assert "Ground stop at QBB" in sent[0]["message"] and "ET" in sent[0]["message"]
    fa.run([prog("GS", "QBB", end=T + 3600 + 300)], [], T + 1200, set())     # 5 min: below the step
    assert len(sent) == 1
    fa.run([prog("GS", "QBB", end=T + 3600 + 1800)], [], T + 1800, set())    # 30 min: a change
    assert len(sent) == 2 and "end time moved" in sent[1]["message"]
    fa.run([], [], T + 2400, set())
    assert len(sent) == 3 and sent[2]["title"] == "GS QBB: ended" and sent[2]["detail"]["state"] == "ended"


def test_a_watched_airport_is_learned_gets_program_new_at_p4_and_is_never_held(sent):
    fa.run([], [], T, set())
    sent.clear()
    fa.run([prog("GDP", "QAA", avg=45), prog("GS", "QBB")], [], QUIET, {"KQAA"})
    assert [(n["kind"], n["priority"]) for n in sent] == [(fa.KIND_WATCHED_NEW, 4)]   # QBB is held
    fa.run([prog("GDP", "QAA", avg=45), prog("GS", "QBB")], [], T + 3600, {"QAA"})
    assert [n["entity"] for n in sent] == ["GDP:QAA", "GS:QBB"]                  # held one sent after the window


def test_scope_watched_narrows_to_watched_airports(sent, monkeypatch):
    monkeypatch.setenv("NAS_PROGRAM_PUSH_SCOPE", "watched")
    fa.run([], [], T, set())
    sent.clear()
    fa.run([prog("GS", "QAA"), prog("GS", "QBB")], [stat("QBB", 50, 30, 60), stat("QAA", 50, 30, 60)], T + 600,
           {"QAA"})
    assert sorted(n["entity"] for n in sent) == ["GS:QAA", "QAA"]


def test_many_due_at_once_go_as_one_digest(sent):
    fa.run([], [], T, set())
    sent.clear()
    fa.run([prog(t, a) for t in ("GS", "GDP") for a in ("QAA", "QBB", "QCC", "QDD")], [], T + 600, set())
    assert len(sent) == 1 and sent[0]["kind"] == fa.KIND_DIGEST and sent[0]["message"].count("\n") == 7


def test_edct_onset_rise_gap_and_end_per_element(sent):
    fa.run([], [], T, set())
    sent.clear()
    fa.run([], [stat("QCC", 60, 35, 80)], T + 600, set())
    assert [n["kind"] for n in sent] == [fa.KIND_EDCT] and "60 flights" in sent[0]["message"]
    fa.run([], [stat("QCC", 100, 35, 80)], T + 1200, set())          # +40 flights, but within 30 min
    assert len(sent) == 1
    fa.run([], [stat("QCC", 100, 35, 80, seen=T + 2400)], T + 2500, set())     # 31.7 min after the onset
    assert len(sent) == 2 and "up from 60" in sent[1]["message"] and sent[1]["detail"]["step"] == "1"
    fa.run([], [stat("QCC", 110, 40, 85, seen=T + 5000)], T + 5000, set())     # below every step: quiet
    assert len(sent) == 2
    fa.run([], [stat("QCC", 110, 40, 85, seen=T + 5000)], T + 5000 + 4 * 3600, set())   # stale: ended
    assert sent[-1]["kind"] == fa.KIND_EDCT_END and len(sent) == 3


def test_edct_count_step_is_15_flights(sent):
    """Operator 2026-12-24: a rise of 15 or more flights pushes; 14 does not."""
    assert reg.THRESHOLDS["edct_count_step"] == 15.0
    fa.run([], [], T, set())
    sent.clear()
    fa.run([], [stat("QCC", 60, 35, 80)], T + 600, set())
    fa.run([], [stat("QCC", 74, 35, 80, seen=T + 2400)], T + 2500, set())      # +14: quiet
    assert len(sent) == 1
    fa.run([], [stat("QCC", 75, 35, 80, seen=T + 2600)], T + 2700, set())      # +15: pushes
    assert len(sent) == 2 and "up from 60" in sent[1]["message"]


def test_edct_skips_proposed_gs_and_past_programs_and_unreadable_table(sent):
    fa.run([], [], T, set())
    sent.clear()
    fa.run([], [stat("QAA", 60, 35, 80, state="PROPOSED"), stat("QBB", 60, 35, 80, typ="GS"),
                stat("QCC", 60, 35, 80, end=T)], T + 600, set())
    assert sent == []
    fa.run([], [stat("QCC", 60, 35, 80)], T + 1200, set())
    fa.run([], None, T + 99999, set())                                 # table not read: nothing is called ended
    assert [n["kind"] for n in sent] == [fa.KIND_EDCT]


def test_a_gdp_start_carries_its_edct_numbers_and_the_onset_is_folded(sent):
    fa.run([], [], T, set())
    sent.clear()
    fa.run([prog("GDP", "QAA", avg=50)], [stat("QAA", 120, 50, 140)], T + 600, set())
    assert len(sent) == 1 and "EDCTs: 120 flights" in sent[0]["message"]


def test_a_failed_send_is_kept_and_retried(monkeypatch, sent):
    fa.run([], [], T, set())
    sent.clear()
    monkeypatch.setattr(fa, "SENDER", lambda n: False)
    out = fa.run([prog("GS", "QBB")], [], T + 600, set())
    assert out == ["program_status:GS:QBB:held"]
    monkeypatch.setattr(fa, "SENDER", lambda n: sent.append(n) or True)
    fa.run([prog("GS", "QBB")], [], T + 1200, set())
    assert [n["entity"] for n in sent] == ["GS:QBB"]


def test_every_kind_and_threshold_is_registered():
    for k in (fa.KIND_WATCHED_NEW, fa.KIND_STATUS, fa.KIND_EDCT, fa.KIND_EDCT_END, fa.KIND_DIGEST):
        assert reg.resolve("nas", k) is not None, k
    for t in ("program_end_move_min", "program_delay_step_min", "edct_count_step", "edct_avg_step_min",
              "edct_max_step_min", "edct_min_gap_min", "edct_stale_min", "flow_digest_over"):
        assert t in reg.THRESHOLDS
    assert reg.vertical_for_topic(fa.TOPIC) == "nas"


def test_the_tripwire_pass_sends_flow_alerts_from_the_stored_tables(monkeypatch):
    """End to end through nas_infra.run on the test database: a stored GS and ACTUAL GDP statistics push."""
    from common import db, db_swim, nas_infra
    db.init_db_all() if hasattr(db, "init_db_all") else db.init_db()
    db_swim.init_db_swim_v41()
    db_swim.init_db_swim_v42()
    now = time.time()
    monkeypatch.setattr(db, "get_watchlist_entries", lambda *a, **k: [])
    for name in ("read_gs_report",):
        monkeypatch.setattr(nas_infra, name, lambda: None)
    monkeypatch.setattr(nas_infra, "read_failover", lambda: False)
    monkeypatch.setattr(nas_infra, "read_load_tier", lambda: 0)
    monkeypatch.setattr(nas_infra, "_send", lambda *a, **k: True)
    monkeypatch.setattr(fa, "_quiet", lambda now: False)
    from common import platform_sentinels as ps
    monkeypatch.setattr(ps, "write_report", lambda *a, **k: None)      # never the live report file
    got = []
    monkeypatch.setattr(fa, "SENDER", lambda n: got.append(n) or True)
    nas_infra.run(now=now)                                            # seed
    raw = {"type": "GS", "facility": "QBB", "start_time": now - 600, "end_time": now + 3600, "status": "ACTIVE",
           "reason": "WEATHER / WIND"}
    db.upsert_nas_program("GS-QBB-fixture", "GS", "QBB", json.dumps(raw), key_scheme=2, source=db.NAS_SOURCE_TFMS)
    db_swim.upsert_tfms_param_delay_stats(
        elem_name="QCC", parameters_type="GDP", tmi_state="ACTUAL", elem_type="APT", ctl_program=None,
        event_start_time=None, event_end_time=None, cumulative_start_time=None, cumulative_end_time=None,
        impacting_condition_code=None, total_flights=300, affected_flights=90, total_delay_before_min=None,
        total_delay_after_min=None, max_delay_before_min=None, max_delay_after_min=120, avg_delay_before_min=None,
        avg_delay_after_min=44.0, delay_mode=None, report_time=None, last_seen=_iso(now))
    rep = nas_infra.run(now=now + 600)
    # both are national: aggregated into one digest (the first notice is the seed)
    assert [n["kind"] for n in got] == [fa.KIND_DIGEST, fa.KIND_DIGEST]
    assert "GS QBB: new" in got[1]["message"] and "EDCTs at QCC" in got[1]["message"]
    assert f"{fa.KIND_DIGEST}:2:sent" in rep["pushed"]


def _tiers_file(tmp_path, monkeypatch, learned, top, bad=False):
    p = tmp_path / "tiers.json"
    sha = "0" * 64 if bad else ap.stamp(learned, top)
    p.write_text(json.dumps({"stamp": {"generated": "2026-12-24T00:00:00Z", "source": "fixture", "sha256": sha},
                             "learned": learned, "top_into_dc": top}))
    monkeypatch.setenv("AIRPORT_PRIORITY_FILE", str(p))
    ap._CACHE.update(path=None, mtime=None, data=None)
    return p


def test_tier_for_reads_the_stamped_file_and_falls_back_without_it(tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "DC_METRO", frozenset({"QDD"}))
    assert [ap.tier_for(c) for c in ("QDD", "KQAA", "QBB", "QCC", "")] == ["dc_metro"] + ["national"] * 4
    _tiers_file(tmp_path, monkeypatch, ["KQAA"], ["QBB"])
    assert [ap.tier_for(c) for c in ("KQDD", "QAA", "QBB", "QCC")] == ["dc_metro", "learned", "top_into_dc",
                                                                       "national"]
    assert ap.tier_for("QCC", watched={"KQCC"}) == "learned"                    # an active watch counts as ours
    _tiers_file(tmp_path, monkeypatch, ["QAA"], ["QBB"], bad=True)
    assert ap.tier_for("QAA") == "national" and ap.tier_for("QDD") == "dc_metro"   # wrong stamp: tiers 2-3 off
    (tmp_path / "tiers.json").write_text("{not json")
    ap._CACHE.update(path=None, mtime=None, data=None)
    assert ap.tier_for("QAA") == "national"
    assert ap.priority_for("dc_metro") == ap.priority_for("learned") == 4 and ap.priority_for("national") == 3


def test_tiers_decide_loudness_held_and_aggregation(sent, tmp_path, monkeypatch):
    monkeypatch.setattr(ap, "DC_METRO", frozenset({"QDD"}))
    _tiers_file(tmp_path, monkeypatch, [], ["QBB"])
    fa.run([], [], T, set())
    sent.clear()
    rows = [prog("GS", "QDD"), prog("GS", "QBB"), prog("GS", "QAA"), prog("GS", "QCC")]
    fa.run(rows, [], QUIET, set())
    assert [(n["kind"], n["priority"], n["tier"]) for n in sent] == [(fa.KIND_WATCHED_NEW, 4, "dc_metro")]
    fa.run(rows, [], T + 3600, set())                          # after the window: elevated alone, national as one
    assert [(n["kind"], n["entity"]) for n in sent[1:]] == [(fa.KIND_STATUS, "GS:QBB"), (fa.KIND_DIGEST, "digest")]
    assert "GS QAA" in sent[2]["message"] and "GS QCC" in sent[2]["message"]
    fa.run([prog("GS", "QDD", end=T + 7200)] + rows[1:], [stat("QDD", 40, 30, 60)], T + 4000, set())
    assert [n["kind"] for n in sent[3:]] == [fa.KIND_STATUS_HIGH, fa.KIND_EDCT_HIGH]
    for k in (fa.KIND_STATUS_HIGH, fa.KIND_EDCT_HIGH):
        assert reg.resolve("nas", k).first == 4
