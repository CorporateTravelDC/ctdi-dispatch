"""Tripwire candidates (operator 2026-12-26): unexplained anomaly hours become candidates with a Call; LADD-style
confirmation over two different weeks, forward or back-dated (28-day and 400-day back tests); operator-only promotion
into an add-only rule list; a hash-chained ledger. SYNTHETIC places only: QA1 is a placeholder airport."""
import json

import pytest

from common import db, nas_infra, tripwire_candidates as tc

DAY = 86400
T0 = 1_800_000_000 - 1_800_000_000 % 3600        # a fixed hour, well away from a week boundary in these tests


@pytest.fixture
def c():
    with db.conn() as conn:
        nas_infra._ensure(conn)
        tc._ensure(conn)
        yield conn


def _anom(c, hour, score=6.0, dim="QA1", metric="advzy_gs", kind="airport", src=tc.LIVE, value=5):
    c.execute("INSERT INTO baseline_anomalies (source_table, metric, dim_kind, dim, hour_utc, value, expected, score) "
              "VALUES (?,?,?,?,?,?,?,?)", (src, metric, kind, dim, float(hour), value, 0.0, score))


def _cand(c, sig):
    r = c.execute("SELECT status, evidence FROM tripwire_candidates WHERE signature = ?", (sig,)).fetchone()
    return (dict(r)["status"], json.loads(dict(r)["evidence"])) if r else (None, None)


SIG = "nas_advisories|advzy_gs|airport|QA1|high"


def test_advisory_features_and_one_count_per_number_a_day():
    rows = [{"advisory_number": "010", "title": "QA1 GROUND STOP", "facilities": "QA1", "received_at": T0 + 60},
            {"advisory_number": "010", "title": "QA1 GROUND STOP", "facilities": "QA1", "received_at": T0 + 120},
            {"advisory_number": "011", "title": "QA1 CNX GROUND STOP", "facilities": "QA1", "received_at": T0 + 180},
            {"advisory_number": "012", "title": "QZZ CAPPING/TUNNELING_FYI", "facilities": "QZZ", "received_at": T0}]
    n = tc.hourly_counts(rows)
    assert n[("advzy", "all", "ALL", T0)] == 3
    assert n[("advzy_gs", "airport", "QA1", T0)] == 1            # the cancellation is not a new stop
    assert n[("advzy_capping", "all", "ALL", T0)] == 1


def test_one_week_alone_stays_pending_with_the_cautionary_note(c):
    _anom(c, T0 - 3600)
    out = tc.open_candidates(c, T0)
    assert out == [{"signature": SIG, "status": "pending"}]
    status, ev = _cand(c, SIG)
    assert status == "pending" and [e["source"] for e in ev] == ["first"]
    assert tc.listing(c)[0]["note"] == tc.PENDING_NOTE
    assert c.execute("SELECT COUNT(*) AS n FROM tripwire_calls").fetchone()["n"] == 1


def test_back_dated_proof_confirms_from_the_28_and_400_day_tests(c):
    _anom(c, T0 - 3600)
    _anom(c, T0 - 3600 - 14 * DAY)                                 # live, two weeks back: back-28
    _anom(c, T0 - 3600 - 200 * DAY, src="nas_advisories")          # archive-mined: back-400
    _anom(c, T0 - 3600 - 500 * DAY, src="nas_advisories")          # beyond 400 days: ignored
    tc.open_candidates(c, T0)
    status, ev = _cand(c, SIG)
    assert status == "confirmed"
    assert sorted(e["source"] for e in ev) == ["back-28", "back-400", "first"]


def test_same_week_or_opposite_direction_is_not_proof(c):
    _anom(c, T0 - 3600)
    _anom(c, T0 - 7200)                                            # same week
    _anom(c, T0 - 3600 - 14 * DAY, score=-6.0)                     # a low hour is a different signature
    tc.open_candidates(c, T0)
    assert _cand(c, SIG)[0] == "pending"


def test_a_later_week_confirms_forward(c):
    _anom(c, T0 - 3600)
    tc.open_candidates(c, T0)
    _anom(c, T0 + 9 * DAY)
    tc.open_candidates(c, T0 + 9 * DAY + 3600)
    status, ev = _cand(c, SIG)
    assert status == "confirmed" and ev[-1]["source"] == "forward"


def test_an_acknowledged_rule_signal_naming_the_place_explains_it(c):
    _anom(c, T0 - 3600)
    c.execute("INSERT INTO nas_disruption_signals (trigger, signal_key, level, at, our_feed, event_id, detail) "
              "VALUES (?,?,?,?,?,?,?)", ("ops_plan_breadth_without_cause", "k1", None, T0 - 3000, 0, None,
                                         json.dumps({"airports": ["QA1"]})))
    assert tc.open_candidates(c, T0) == []


def test_a_plan_metric_is_explained_by_any_plan_rule_signal(c):
    _anom(c, T0 - 3600, metric="plan_hub_weight", kind="all", dim="ALL")
    c.execute("INSERT INTO nas_disruption_signals (trigger, signal_key, level, at, our_feed, event_id, detail) "
              "VALUES (?,?,?,?,?,?,?)", ("ops_plan_major_hubs_unsupported", "k2", None, T0 - 3000, 0, None, "{}"))
    assert tc.open_candidates(c, T0) == []


def test_score_call_outcomes():
    call = {"window_from": 0, "window_to": 7 * DAY, "grace_to": 14 * DAY, "first_score": 5.0}
    occ = lambda h, s=5.0: {"hour_utc": h, "score": s}             # noqa: E731
    assert tc.score_call(call, [occ(DAY)], 7, 3 * DAY) is None     # window still open
    assert tc.score_call(call, [occ(DAY)], 7, 8 * DAY) == "materialized"
    assert tc.score_call(call, [occ(DAY, 12.0)], 7, 8 * DAY) == "blew_out"
    assert tc.score_call(call, [occ(9 * DAY)], 7, 8 * DAY) is None
    assert tc.score_call(call, [occ(9 * DAY)], 7, 15 * DAY) == "extended"
    assert tc.score_call(call, [], 7, 15 * DAY) == "failed"
    assert tc.score_call(call, [], 1, 15 * DAY) == "nothing"


def test_promotion_is_operator_only_confirmed_only_and_add_only(c):
    _anom(c, T0 - 3600)
    tc.open_candidates(c, T0)
    with pytest.raises(ValueError, match="pending"):
        tc.promote(c, SIG)
    _anom(c, T0 - 3600 - 14 * DAY)
    c.execute("DELETE FROM tripwire_candidates")
    tc.open_candidates(c, T0)
    e = tc.promote(c, SIG)
    assert e["kind"] == "rule-promote"
    with pytest.raises(ValueError, match="reason"):
        tc.remove(c, SIG, "")
    tc.remove(c, SIG, "operator review")
    row = dict(c.execute("SELECT removed_at, reason FROM tripwire_rules WHERE signature = ?", (SIG,)).fetchone())
    assert row["removed_at"] and row["reason"] == "operator review"     # the row stays
    assert tc.verify(c)[0] is True
    kinds = [r["kind"] for r in c.execute("SELECT kind FROM tripwire_ledger ORDER BY seq").fetchall()]
    assert "candidate-open" in kinds and "confirmed" in kinds and kinds[-2:] == ["rule-promote", "rule-remove"]


def test_a_promoted_rule_records_instead_of_opening_a_candidate(c):
    _anom(c, T0 - 3600)
    _anom(c, T0 - 3600 - 14 * DAY)
    tc.open_candidates(c, T0)
    tc.promote(c, SIG)
    _anom(c, T0 + 20 * DAY)
    out = tc.open_candidates(c, T0 + 20 * DAY + 3600)
    assert out and out[0]["rule_hit"]["signature"] == SIG


def test_ledger_tamper_is_detected(c):
    _anom(c, T0 - 3600)
    tc.open_candidates(c, T0)
    c.execute("UPDATE tripwire_ledger SET body = ? WHERE seq = 1", ('{"x":1}',))
    ok, msg = tc.verify(c)
    assert not ok and "seq 1" in msg


def test_run_once_an_hour(c):
    c.execute("INSERT INTO nas_advisories (advisory_number, facilities, title, body, received_at, advisory_key) "
              "VALUES (?,?,?,?,?,?)", ("001", "QA1", "QA1 GROUND STOP", "", T0 - 1800, "k-001"))
    first = tc.run(c, T0 + 60)
    assert "skipped" not in first and first["advisories"] == 1
    assert tc.run(c, T0 + 120)["skipped"]
    assert "skipped" not in tc.run(c, T0 + 3700)
