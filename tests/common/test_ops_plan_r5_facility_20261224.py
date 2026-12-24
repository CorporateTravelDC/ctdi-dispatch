"""R5 judged per centre (operator 2026-12-24): weather cited for one centre no longer silences an en route initiative
that belongs to another centre; a cause the plan's own paragraph states for the initiative (this plan or an earlier one
of the same day) counts as cited; an unmapped initiative keeps the plan-wide check.

SYNTHETIC plans only: QZZ and QZY are placeholder centres, QUIET_LAKE a placeholder initiative area (the layout and the
helper follow tests/common/test_ops_plan_rules.py).
"""
import re

from common import ops_plan as op

TABLE = [(re.compile("QUIET_LAKE", re.I), ["QZY"])]


def plan(enroute_active, enroute_cons="", narrative=""):
    return f"""EVENT TIME: 13/1500 - AND LATER
____
{narrative}
____

STAFFING TRIGGER(S):
NONE

TERMINAL CONSTRAINTS:

TERMINAL ACTIVE:
NONE

TERMINAL PLANNED:
NONE

EN ROUTE CONSTRAINTS:
{enroute_cons}

EN ROUTE ACTIVE:
{enroute_active}

EN ROUTE PLANNED:
NONE

CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION RECOVERY:
NONE
"""


LAKE = "UNTIL 0300 \t-FCA008:QUIET_LAKE_WEST_PARTIAL"


def keys(p, **kw):
    return [h.key for h in op.enroute_without_weather(op.parse(p), table=TABLE, **kw)]


def test_weather_elsewhere_no_longer_silences_a_mapped_initiative():
    assert keys(plan(LAKE, "QZZ - TSTMS")) == ["enroute|FCA008:QUIET_LAKE_WEST_PARTIAL"]
    h = op.enroute_without_weather(op.parse(plan(LAKE, "QZZ - TSTMS")), table=TABLE)[0]
    assert h.detail["facilities"] == ["QZY"] and h.places == [] and "QZY" in h.text


def test_its_own_centre_citing_weather_or_another_cause_silences_it():
    assert keys(plan(LAKE, "QZZ - TSTMS\nQZY - TSTMS")) == []
    assert keys(plan(LAKE, "QZY - MILITARY AIRSPACE ACTIVE")) == []


def test_a_centre_listed_in_the_constraints_maps_from_the_initiative_name():
    cons = "QZY - TSTMS\nQZZ - NONE"
    assert keys(plan("UNTIL 0300 \t-FCA009:QZZ_EAST_PARTIAL", cons)) == ["enroute|FCA009:QZZ_EAST_PARTIAL"]
    assert keys(plan("UNTIL 0300 \t-FCA009:QZY_EAST_PARTIAL", cons)) == []


def test_an_unmapped_initiative_keeps_the_plan_wide_check():
    other = "UNTIL 0300 \t-FCA011:SOMEWHERE_ROUTES"
    assert keys(plan(other, "QZZ - TSTMS")) == []
    assert keys(plan(other, "")) == ["enroute|FCA011:SOMEWHERE_ROUTES"]


def test_the_plan_paragraph_naming_the_initiative_with_a_cause_counts_as_cited():
    told = "QUIET LAKE WEST ISSUED AND OTHER ROUTES IMPLEMENTED DUE TO THUNDERSTORMS."
    assert keys(plan(LAKE, "QZZ - TSTMS", narrative=told)) == []
    assert op.narrative_cause_for("FCA008:QUIET_LAKE_WEST_PARTIAL", [op.parse(plan(LAKE, narrative=told))]) == \
        "THUNDERSTORMS"


def test_a_cause_stated_earlier_the_same_day_carries_to_later_plans():
    first = op.parse(plan(LAKE, "QZZ - TSTMS", narrative="QUIET LAKE WEST ISSUED DUE TO THUNDERSTORMS."))
    later = op.parse(plan(LAKE, "QZZ - TSTMS", narrative="NOTHING NEW ON THE EN ROUTE SIDE."))
    assert [h.key for h in op.enroute_without_weather(later, table=TABLE)] == ["enroute|FCA008:QUIET_LAKE_WEST_PARTIAL"]
    assert op.enroute_without_weather(later, table=TABLE, earlier=[first]) == []


def test_the_tracked_table_loads_and_every_row_names_centres():
    rows = op._initiative_rows()
    assert rows and all(facs and all(re.fullmatch(r"[A-Z][A-Z0-9]{2}", f) for f in facs) for _, facs in rows)
