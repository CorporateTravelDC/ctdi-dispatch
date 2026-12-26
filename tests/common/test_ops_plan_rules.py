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


# R6 (2026-12-26): measures at major hubs whose cause is missing or not borne out, with no exit. Placeholder hubs
# QA1..QA9 (weights 6, 6, 5, 2, 1, 1, 1, 1, 1); placeholder stations QQAA.. stand for their weather reports.
HUBS = {f"QA{i}": {"weight": w, "region": r, "icao": f"QQA{chr(64 + i)}"}
        for i, w, r in ((1, 6, "east"), (2, 6, "west"), (3, 5, "interior"), (4, 2, "east"), (5, 1, "west"),
                        (6, 1, "east"), (7, 1, "interior"), (8, 1, "west"), (9, 1, "east"))}
MANY = possible(("AFTER", "1500", "QA1"), ("AFTER", "1700", "QA2"), ("AFTER", "1800", "QA3"))
CLEAR = "{st} 131436Z 18005KT 10SM FEW250 12/01 A3010"
STORMY = "{st} 131436Z 27015G30KT 2SM +TSRA BKN008CB 12/10 A2990"


class FakeWx:
    """metars(icao, t0, t1) -> raws in the window; taf(icao, issued_before, at) -> [Obs]."""
    def __init__(self, metar=None, taf=None):
        self.m, self.t = metar or {}, taf or {}

    def metars(self, icao, t0, t1):
        return [raw.format(st=icao) for raw in self.m.get(icao, [])]

    def taf(self, icao, issued_before, at):
        from common import cause_check as cc
        return [cc.parse_metar(f"{icao} 131200Z {x}") for x in self.t.get(icao, [])]


def test_major_hubs_fire_when_no_cause_is_given():
    hits = op.major_hubs_unsupported(op.parse(plan(MANY)), hubs=HUBS)
    assert [h.key for h in hits] == ["majorhubs"]
    assert hits[0].places == ["QA1", "QA2", "QA3"] and hits[0].detail["weight"] == 17
    assert hits[0].detail["no_cause"] == ["QA1", "QA2", "QA3"]
    assert hits[0].detail["regions"] == ["east", "interior", "west"]


def test_major_hubs_cause_borne_out_by_metar_or_taf_is_not_counted():
    p = op.parse(plan(MANY, constraints="QA1 - TSTMS\nQA2 - LOW CIGS\nQA3 - WIND"))
    wx = FakeWx(metar={"QQAA": [STORMY], "QQAB": [CLEAR], "QQAC": [CLEAR]},
                taf={"QQAB": ["18005KT 3SM BR OVC006"], "QQAC": ["18005KT P6SM SKC"]})
    v = op.hub_verdicts(p, wx, hubs=HUBS)
    assert v["QA1"]["live"] == "supported" and v["QA2"]["live"] == "supported" and v["QA3"]["live"] == "unsupported"
    assert op.major_hubs_unsupported(p, wx, hubs=HUBS) == []          # one unsupported hub is below the bar


def test_major_hubs_cause_not_borne_out_counts_as_unsupported():
    p = op.parse(plan(MANY, constraints="QA1/QA2/QA3 - TSTMS"))
    wx = FakeWx(metar={k: [CLEAR] for k in ("QQAA", "QQAB", "QQAC")})
    hits = op.major_hubs_unsupported(p, wx, hubs=HUBS)
    assert hits and hits[0].detail["unsupported"] == ["QA1", "QA2", "QA3"] and hits[0].detail["no_cause"] == []


def test_major_hubs_without_weather_data_only_count_missing_causes():
    p = op.parse(plan(MANY, constraints="QA1/QA2/QA3 - TSTMS"))
    assert op.major_hubs_unsupported(p, hubs=HUBS) == []              # unknown is never counted


def test_major_hubs_lookback_runs_after_the_planned_times():
    p = op.parse(plan(MANY, constraints="QA1/QA2/QA3 - TSTMS"))
    wx = FakeWx(metar={k: [CLEAR] for k in ("QQAA", "QQAB", "QQAC")})
    early = op.hub_verdicts(p, wx, hubs=HUBS, now=p.issued_at)
    assert "lookback" not in early["QA1"]
    late = op.major_hubs_unsupported(p, wx, hubs=HUBS, now=p.issued_at + 86400)
    assert [h.key for h in late] == ["majorhubs", "majorhubs_lookback"]


def test_major_hubs_silenced_by_recovery_or_probable_and_below_the_bar():
    assert op.major_hubs_unsupported(op.parse(plan(MANY, recovery="QZZ ESCAPE ROUTES")), hubs=HUBS) == []
    firmed = MANY + "\nAFTER 1600\t-QA8 GROUND STOP/DELAY PROGRAM PROBABLE"
    assert op.major_hubs_unsupported(op.parse(plan(firmed)), hubs=HUBS) == []
    light = possible(("AFTER", "1500", "QA5"), ("AFTER", "1700", "QA6"), ("AFTER", "1800", "QA7"))
    assert op.major_hubs_unsupported(op.parse(plan(light)), hubs=HUBS) == []      # weight 3 < bar
    one_coast = dict(HUBS, QA2=dict(HUBS["QA2"], region="east"))
    assert op.major_hubs_unsupported(op.parse(plan(MANY)), hubs=one_coast) == []  # two regions < spread
    assert op.major_hubs_unsupported(op.parse(plan(MANY)), hubs={}) == []


def test_r1_uses_the_metar_hook_from_wx():
    p = plan(possible(("AFTER", "1500", "QA1"), ("AFTER", "1700", "QA2"), ("AFTER", "1800", "QA3"),
                      ("AFTER", "1900", "QA4")), constraints="QA1/QA2/QA3/QA4 - TSTMS")
    wx = FakeWx(metar={f"KQA{i}": [CLEAR] for i in range(1, 5)})
    rules = {h.rule for h in op.evaluate([op.parse(p)], wx=wx)}
    assert "ops_plan_breadth_without_cause" in rules
    assert "ops_plan_breadth_without_cause" not in {h.rule for h in op.evaluate([op.parse(p)])}


def test_shipped_major_hub_table_loads():
    t = op.major_hubs()
    assert len(t) >= 30 and all(v["weight"] in (1, 2, 3) for v in t.values())
    assert {v["region"] for v in t.values()} >= {"east", "west", "interior"}


# R7 (2026-12-26): altitude capping (possible, probable or required) while EDCT programs are in force. Placeholder
# centres QZZ, QZY; the plan-line centre is the placeholder ZQQ.
AFP = {"number": "001", "title": "CDM AIRSPACE FLOW PROGRAM", "facilities": "QZY", "body": "FCA001 ..."}
CAP = {"number": "002", "title": "QZZ CAPPING/TUNNELING_RQD", "facilities": "QZZ",
       "body": "QZZ DEPARTURES CAN EXPECT TO BE CAPPED AT OR BELOW (AOB) FL230 DUE TO VOLUME."}
ROUTE_CAP = {"number": "003", "title": "ROUTE RQD /FL", "facilities": "QZY/QZZ",
             "body": "FLIGHT CREWS MUST COMPLY WITH ALTITUDE RESTRICTIONS OF FL200. DO NOT REQUEST HIGHER ALTITUDE."}
FYI = {"number": "004", "title": "QZY CAPPING/TUNNELING_FYI", "facilities": "QZY",
       "body": "DEPARTURES MAY BE CAPPED AOB FL260 FOR PLANNING."}
PLAN_CAPS = {"number": "005", "title": "ATCSCC OPERATIONS PLAN", "facilities": "DCC",
             "body": "EN ROUTE PLANNED:\nAFTER 1800 -ZQQ CAPPING/TUNNELING PROBABLE\n"
                     "CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION RECOVERY:\nNONE"}


def test_capped_under_programs_reads_each_level():
    hits = op.capped_under_programs([AFP, CAP, ROUTE_CAP, FYI, PLAN_CAPS])
    got = {h.key: h.detail["level"] for h in hits}
    assert got == {"capped|required|QZZ": "required", "capped|required|QZY/QZZ": "required",
                   "capped|probable|ZQQ": "probable", "capped|possible|QZY": "possible"}
    assert hits[0].detail["level"] == "required"                    # required first
    by = {h.key: h for h in hits}
    assert by["capped|required|QZZ"].detail["flight_levels"] == [230]
    assert by["capped|required|QZY/QZZ"].detail["flight_levels"] == [200]
    assert all(h.rule == "advzy_capped_under_programs" for h in hits)


def test_cap_level_ignores_the_recovery_header_and_reads_qualifiers():
    assert op.cap_level("CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION RECOVERY:") is None
    assert op.cap_level("UNTIL 2359 -ZQQ CAPPING/TUNNELING") == "required"
    assert op.cap_level("AFTER 1500 -ZQQ CAPPING/TUNNELING") == "probable"
    assert op.cap_level("AFTER 1500 -REGIONAL ROUTES/CAPPING/TUNNELING POSSIBLE") == "possible"
    assert op.cap_level("UNTIL 2359 -ZQQ CAPPING/TUNNELING PROBABLE") == "probable"
    assert op.cap_level("NOTHING TO SEE") is None


def test_capped_under_programs_needs_a_live_program():
    assert op.capped_under_programs([CAP, ROUTE_CAP, FYI]) == []
    proposed = dict(AFP, title="CDM PROPOSED AIRSPACE FLOW PROGRAM")
    assert op.capped_under_programs([proposed, CAP]) == []
