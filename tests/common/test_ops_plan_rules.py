"""Ops-plan rules and the advisory archive replay (NAS tripwire spec v4, operator markups on the 11-13 ground stop).

SYNTHETIC plans only: QA1..QA9 are placeholder airports, Q90 a placeholder TRACON, QZZ a placeholder centre; the
layout follows the ATCSCC operations plan (section headers, "AFTER hhmm -XXX GROUND STOP/DELAY PROGRAM POSSIBLE").
"""
from common import ops_plan as op
from common import nas_archive as na


def plan(planned, constraints="", recovery="NONE", narrative="", enroute_active="NONE", enroute_cons="",
         terminal_active="NONE", issued="26/11/13 14:36"):
    return f"""EVENT TIME: 13/1500 - AND LATER
____
{narrative}
____

STAFFING TRIGGER(S):
NONE

TERMINAL CONSTRAINTS:
{constraints}

TERMINAL ACTIVE:
{terminal_active}

TERMINAL PLANNED:
{planned}

EN ROUTE CONSTRAINTS:
{enroute_cons}

EN ROUTE ACTIVE:
{enroute_active}

EN ROUTE PLANNED:
NONE

CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION RECOVERY:
{recovery}

RUNWAY/EQUIPMENT/POSSIBLE SYSTEM IMPACT REPORTS(SIRs):
QA1 - RWY 01/19 CLOSED

131436-131659
{issued}  DCCOPS.x
"""


def possible(*pairs):
    return "\n".join(f"{w} {t}\t-{a} GROUND STOP/DELAY PROGRAM POSSIBLE" for w, t, a in pairs)


SIX = possible(("AFTER", "1500", "QA1"), ("AFTER", "1700", "QA2"), ("AFTER", "1700", "QA3"),
               ("AFTER", "1800", "QA4"), ("UNTIL", "0100", "QA5/QA6"))


def test_parse_sections_and_issue_time():
    p = op.parse(plan(SIX, constraints="Q90 - SHRA/LOW CIGS\nQA5 - WIND"))
    assert op.is_ops_plan(plan(SIX))
    assert p.recovery_none() is True                     # the SIRs header ends the recovery section
    assert p.constraints("terminal_constraints") == {"Q90": "SHRA/LOW CIGS", "QA5": "WIND"}
    assert [(x.when, x.t1, x.places) for x in p.plan_lines("terminal_planned")][-1] == ("UNTIL", "0100", ["QA5", "QA6"])
    assert p.issued_at is not None


def test_breadth_without_cause_credits_tracon_and_narrative():
    tr = {"QA1": "Q90", "QA2": "Q90"}.get
    p = op.parse(plan(SIX, constraints="Q90 - SHRA", narrative="QA3 GDP EXPECTED DUE TO VOLUME."))
    h = op.breadth_without_cause(p, facility_of=tr)
    assert h and h.places == ["QA4", "QA5", "QA6"] and h.key == "breadth"
    p2 = op.parse(plan(SIX, constraints="Q90 - SHRA\nQA4 - WIND\nQA5/QA6 - TSTMS"))
    assert op.breadth_without_cause(p2, facility_of=tr) is None


def test_metar_can_withdraw_a_cited_cause():
    p = op.parse(plan(SIX, constraints="QA1/QA2/QA3/QA4/QA5/QA6 - WIND"))
    assert op.breadth_without_cause(p) is None
    assert op.breadth_without_cause(p, metar_supports=lambda a: False) is not None


def test_no_recovery_plan_only_when_broad_and_none():
    assert op.no_recovery_plan(op.parse(plan(SIX))).rule == "ops_plan_no_recovery"
    assert op.no_recovery_plan(op.parse(plan(SIX, recovery="QA1 SWAP ROUTES ACTIVE"))) is None
    assert op.no_recovery_plan(op.parse(plan(possible(("AFTER", "1500", "QA1"))))) is None


def test_churn_needs_later_and_back_on_the_same_kind_of_time():
    a = op.parse(plan(possible(("AFTER", "1500", "QA1"), ("AFTER", "1600", "QA2"))))
    b = op.parse(plan(possible(("AFTER", "1900", "QA1"), ("AFTER", "2000", "QA2"))))
    c = op.parse(plan(possible(("AFTER", "1500", "QA1"), ("AFTER", "1600", "QA2"))))
    assert op.plan_churn([a, b, c]).places == ["QA1", "QA2"]
    window_began = op.parse(plan(possible(("UNTIL", "0300", "QA1"), ("UNTIL", "0300", "QA2"))))
    assert op.plan_churn([a, window_began]) is None      # a start becoming an end is not churn


def test_volume_off_pattern_needs_history():
    active = "UNTIL 0359\t-QA7 GROUND DELAY PROGRAM"
    p = op.parse(plan(SIX, constraints="QA7 - VOLUME", terminal_active=active))
    assert op.volume_off_pattern(p, prior_programs=None) == []                 # no pattern yet: never fires
    assert op.volume_off_pattern(p, prior_programs=lambda a, h, d: 2) == []    # usual at this hour
    hits = op.volume_off_pattern(p, prior_programs=lambda a, h, d: 0)
    assert [h.key for h in hits] == ["volume|QA7"]
    wx = op.parse(plan(SIX, constraints="QA7 - TSTMS", terminal_active=active))
    assert op.volume_off_pattern(wx, prior_programs=lambda a, h, d: 0) == []


def test_enroute_initiative_without_weather():
    p = op.parse(plan(SIX, enroute_active="UNTIL 0300 \t-FCA008:QZZ_WEST_PARTIAL", enroute_cons=""))
    assert [h.key for h in op.enroute_without_weather(p)] == ["enroute|FCA008:QZZ_WEST_PARTIAL"]
    assert op.enroute_without_weather(op.parse(plan(SIX, enroute_active="UNTIL 0300 \t-FCA008:QZZ_WEST_PARTIAL",
                                                    enroute_cons="QZZ - TSTMS"))) == []
    assert op.enroute_without_weather(op.parse(plan(SIX, enroute_active="2230 0040\t-FCA001:LAUNCH_WEST"))) == []


def test_replay_rows_timeline_and_first_fire():
    rows = [{"advisory_number": "035", "title": "OPS PLAN", "received_at": 1000.0, "body": plan(SIX)},
            {"advisory_number": "036", "title": "FCA", "received_at": 2000.0, "body": "NAME: FCA001\nREASON: OTHER"}]
    r = na.replay_rows(rows)
    assert r["plans"] == 1 and r["first"]["ops_plan_no_recovery"]["advisory"] == "035"
    assert {t["kind"] for t in r["timeline"]} >= {"ops_plan_no_recovery", "ops_plan_breadth_without_cause"}


def test_import_is_idempotent_and_replays():
    import json
    line = json.dumps({"number": "035", "title": "OPS PLAN", "body": plan(SIX, issued="26/11/13 09:38")})
    assert na.import_lines([line, line, "not json"]) == {"lines": 3, "stored_or_present": 2, "skipped": 1}
    from common import db
    with db.conn() as c:
        assert c.execute("SELECT count(*) AS n FROM nas_advisories WHERE advisory_number = '035'").fetchone()[0] == 1
    r = na.replay("2026-11-13")
    assert r["plans"] == 1 and "ops_plan_no_recovery" in r["first"]
