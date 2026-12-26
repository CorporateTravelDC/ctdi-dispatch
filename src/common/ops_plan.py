"""common.ops_plan -- ATCSCC operations-plan reading, the six ops-plan rules and the capping rule (NAS tripwire spec
v4, operator 2026-12-08 markups on the 11-13 national ground stop).

An ATCSCC operations plan is a general advisory whose body carries fixed section headers (TERMINAL CONSTRAINTS,
TERMINAL ACTIVE, TERMINAL PLANNED, EN ROUTE CONSTRAINTS, EN ROUTE ACTIVE/PLANNED, CDRS/SWAP/.../DIVERSION RECOVERY).
parse() reads one into plain data; the rules below are pure functions over one plan or consecutive plans:

  R1 breadth_without_cause  "possible" GS/DP at many airports, most of them with no terminal constraint (no cited
                            cause) in the same plan; optionally also unsupported by the airport's METAR.
  R2 plan_churn             the same airports' planned times moving hours later and back across consecutive plans.
  R3 volume_off_pattern     an active GDP/GS whose cited cause is volume (or nothing) at an airport that has had no
                            such program at this hour of the week in the previous 28 days (the caller supplies that
                            history; without it the rule says "no pattern yet" and never fires).
  R4 no_recovery_plan       broad possible stops (R1's breadth) while the recovery section says NONE.
  R5 enroute_without_weather an active or planned en route initiative (FCA/AFP) with no weather cited for its
                            facilities, and no named non-weather cause (launch, military, volume, equipment, staffing).
                            2026-12-24: checked against the initiative's OWN centres (a centre code in its name that
                            the plan's en route constraints list, or config/ops-plan-initiative-facilities.json);
                            weather cited for some other centre no longer silences it. An unmapped initiative keeps
                            the plan-wide check.
  R6 major_hubs_unsupported measures (possible or planned GS/DP, active programs) at major hubs nationwide (FAA large
                            and medium hubs and the cargo hubs, weighted: ops_plan_major_hubs.json) whose stated cause
                            is missing, or is not borne out by the hub's METARs before the plan and its TAF for the
                            planned time, while nothing has firmed up to probable and the recovery section is NONE.
                            Fires at a weight and spread bar (backtest). Once the planned times pass, the same check
                            runs again on the METARs at those times (majorhubs_lookback). Operator 2026-12-26: "any
                            major hub on either coast or mid-country ... in abundance, with no plan filed for escapes,
                            and nothing that shows it being firm", from the 2026-12-08 advisory-review markup of the
                            11-13 plans ("You're not going to have that much craziness without having recovery routes
                            already built in"). Cause checks: common.cause_check.
  R7 capped_under_programs  (any advisory, not only plans) altitude capping that is possible, probable or required, on
                            a day with EDCT programs active (AFP, GDP). Flights that file low to stay clear of the EDCTs
                            are held at that altitude when the cap is required: they cannot request higher on those
                            routes (operator 2026-12-26). Each capping line is read on its own for its level.

The rules only describe the plan; they never assert what happened. Thresholds are first guesses to be backtested
(spec section 4: the false-positive count is written beside each rule after 30 days). Nothing here pushes.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

BREADTH_MIN_AIRPORTS = 4          # R1/R4: at least this many airports with a possible GS/DP ...
BREADTH_MIN_UNCAUSED = 3          # ... and at least this many with no cited cause
CHURN_MIN_SHIFT_H = 2.0           # R2: a planned time moving at least this far counts as a move
CHURN_MIN_AIRPORTS = 2            # R2: at least this many airports moving later and back
MAJOR_MIN_HUBS = 3                # R6: at least this many major hubs with an unsupported measure ...
MAJOR_MIN_WEIGHT = 15             # ... whose weights add up to at least this ...
MAJOR_MIN_REGIONS = 3             # ... spread over this many of east coast, west coast and mid-country
# 2026-12-26 backtest (342 days with a plan, IEM METAR/TAF for the 64 hubs): weight 15 alone fired on 15 mornings;
# with the three-region spread, 6 mornings (8 days on any plan), 11-13 and 11-20 among them.
PATTERN_DAYS = 28

WEATHER_RX = re.compile(r"\b(TSTMS?|TS|SHRA|SHSN|SHRS|RA|SN|FZRA|FG|BR|WIND|WINDS|LOW\s+CIGS?|LOW\s+VIS|CIGS?|VIS|"
                        r"ICE|ICING|TURB|CONVECTION|WX|WEATHER|SNOW|RAIN|FOG|HAZE|DUST|THUNDERSTORMS?)\b", re.I)
NONWX_CAUSE_RX = re.compile(r"\b(LAUNCH|REENTRY|STARSHIP|SPACE|MILITARY|DAHLGREN|W-?\d+|VOLUME|EQUIPMENT|EQ|STAFFING|"
                            r"CONSTRUCTION|RWY|RUNWAY|VIP|SECURITY|CAPACITY|SYSTEM\s+CAPACITY|OUTAGE|SEASONAL)\b", re.I)
PROBABLE_RX = re.compile(r"\b(PROBABLE|EXPECTED|LIKELY)\b", re.I)
CAP_REQUIRED_RX = re.compile(r"(MUST\s+COMPLY\s+WITH\s+ALTITUDE|DO\s+NOT\s+REQUEST\s+HIGHER|CAN\s+EXPECT\s+TO\s+BE\s+"
                             r"CAPPED|CAPPING/TUNNELING_RQD|CAPPING\s+RQD|WILL\s+BE\s+CAPPED)", re.I)
CAP_PROBABLE_RX = re.compile(r"\b(PROBABLE|EXPECTED|LIKELY)\b", re.I)
CAP_POSSIBLE_RX = re.compile(r"(\bPOSSIBLE\b|\bPOSS\b|_FYI\b|\bFYI\b|MAY\s+BE\s+CAPPED|COULD\s+BE\s+CAPPED)", re.I)
CAP_FL_RX = re.compile(r"(?:AOB|AT\s+OR\s+BELOW|RESTRICTIONS\s+OF|CAPPED\s+AT)\s*(?:\(AOB\)\s*)?FL\s?(\d{3})", re.I)
EDCT_PROGRAM_RX = re.compile(r"\b(AIRSPACE\s+FLOW\s+PROGRAM|GROUND\s+DELAY\s+PROGRAM|AFP|GDP)\b", re.I)
EDCT_CANCEL_RX = re.compile(r"\b(CNX|CNXL|CANCEL(?:LED|LATION)?|PROPOSED)\b", re.I)
VOLUME_RX = re.compile(r"\bVOLUME\b", re.I)
PROGRAM_RX = re.compile(r"(GROUND\s+STOP|GROUND\s+DELAY\s+PROGRAM|DELAY\s+PROGRAM|GDP|GS)\b", re.I)
# 2026-12-15 (backtest 12-13/12-14): R3 matched "NATIONWIDE" as if it were an airport. R3 judges airports only.
AIRPORT_RX = re.compile(r"^(K?[A-Z0-9]{3}|[A-Z]{4})$")
NOT_AN_AIRPORT = frozenset({"ALL", "NATIONWIDE", "NATIONAL", "NONE"})
_TIME_RX = re.compile(r"^(AFTER|UNTIL|FROM)?\s*(\d{4})?\s*(\d{4})?\s*-\s*(.+)$")
_ISSUED_RX = re.compile(r"^(\d{2})/(\d{2})/(\d{2})\s+(\d{2}):(\d{2})\b")

SECTION_NAMES = {
    "TERMINAL CONSTRAINTS": "terminal_constraints",
    "TERMINAL ACTIVE": "terminal_active",
    "TERMINAL PLANNED": "terminal_planned",
    "EN ROUTE CONSTRAINTS": "enroute_constraints",
    "EN ROUTE ACTIVE": "enroute_active",
    "EN ROUTE PLANNED": "enroute_planned",
    "CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION RECOVERY": "recovery",
    "AIRSPACE FLOW PROGRAM(S) ACTIVE": "afp_active",
    "AIRSPACE FLOW PROGRAM(S) PLANNED": "afp_planned",
    "STAFFING TRIGGER(S)": "staffing",
}


@dataclass
class PlanLine:
    when: str | None          # AFTER / UNTIL / FROM / None
    t1: str | None            # HHMM
    t2: str | None            # HHMM (a range)
    places: list[str]         # airports or facilities (split on "/")
    what: str                 # the program or initiative text


@dataclass
class Plan:
    issued_at: float | None
    sections: dict[str, list[str]] = field(default_factory=dict)

    def lines(self, name: str) -> list[str]:
        return self.sections.get(name, [])

    def constraints(self, name: str) -> dict[str, str]:
        """'AAA - RA/LOW CIGS' -> {'AAA': 'RA/LOW CIGS'}; 'BBB/CCC - X' gives both."""
        out: dict[str, str] = {}
        for ln in self.lines(name):
            if " - " not in ln:
                continue
            who, why = ln.split(" - ", 1)
            for p in who.split("/"):
                p = p.strip().upper()
                if p:
                    out[p] = (out.get(p, "") + " " + why.strip()).strip()
        return out

    def plan_lines(self, name: str) -> list[PlanLine]:
        out = []
        for ln in self.lines(name):
            m = _TIME_RX.match(re.sub(r"\s+", " ", ln.replace("\t", " ")).strip())
            if not m:
                continue
            when, t1, t2, rest = m.groups()
            who, _, what = rest.partition(" ")
            out.append(PlanLine(when.upper() if when else None, t1, t2,
                                [p.strip().upper() for p in who.split("/") if p.strip()], what.strip()))
        return out

    def narrative_causes(self) -> dict[str, str]:
        """Places the free-text paragraph at the top gives a cause for ("XXX GDP EXPECTED DUE TO VOLUME")."""
        out: dict[str, str] = {}
        for sentence in re.split(r"\.\s+", " ".join(self.lines("narrative"))):
            cause = WEATHER_RX.search(sentence) or NONWX_CAUSE_RX.search(sentence)
            if not cause:
                continue
            for tok in re.findall(r"\b[A-Z][A-Z0-9]{2,3}\b", sentence.upper()):
                out.setdefault(tok, cause.group(0).upper())
        return out

    def recovery_none(self) -> bool:
        body = [x.strip().upper() for x in self.lines("recovery") if x.strip()]
        return not body or body == ["NONE"]


def is_ops_plan(body: str | None) -> bool:
    b = body or ""
    return "TERMINAL PLANNED:" in b and "EN ROUTE" in b


def parse(body: str, issued_at: float | None = None) -> Plan:
    plan = Plan(issued_at=issued_at)
    cur = "narrative"
    plan.sections["narrative"] = []
    for raw in (body or "").splitlines():
        line = raw.rstrip()
        head = line.strip().rstrip(":").strip().upper()
        head = re.sub(r"\s+", " ", head)
        if line.strip().endswith(":") and head in SECTION_NAMES:
            cur = SECTION_NAMES[head]
            plan.sections.setdefault(cur, [])
            continue
        st = line.strip()
        if st.endswith(":") and " - " not in st and re.match(r"^[A-Z0-9][A-Za-z0-9 /()&,.'-]*:$", st):
            # any other header ends the section (e.g. RUNWAY/EQUIPMENT/POSSIBLE SYSTEM IMPACT REPORTS(SIRs):)
            cur = None
            continue
        if cur and line.strip() and not set(line.strip()) <= set("_-"):
            plan.sections[cur].append(line.strip())
        if issued_at is None:
            m = _ISSUED_RX.match(line.strip())
            if m:
                yy, mo, dd, hh, mi = (int(x) for x in m.groups())
                plan.issued_at = dt.datetime(2000 + yy, mo, dd, hh, mi, tzinfo=dt.timezone.utc).timestamp()
    return plan


# ------------------------------------------------------------------------------------------------ rules

@dataclass
class Hit:
    rule: str
    key: str                  # stable: rule + the places involved (never a time or wording)
    places: list[str]
    text: str
    detail: dict = field(default_factory=dict)


def _possible(plan: Plan) -> list[PlanLine]:
    return [pl for pl in plan.plan_lines("terminal_planned") if "POSSIBLE" in pl.what.upper()
            and PROGRAM_RX.search(pl.what)]


def _covered(place: str, constraints: dict[str, str], facility_of=None) -> bool:
    if place in constraints:
        return True
    fac = facility_of(place) if facility_of else None
    return bool(fac and fac in constraints)


def breadth_without_cause(plan: Plan, facility_of=None, metar_supports=None) -> Hit | None:
    """R1. facility_of(airport) -> its TRACON/approach id (constraints often name the TRACON, not the airport).
    metar_supports(airport) -> True/False/None; an airport whose METAR clearly does not support a stop is counted
    as uncaused even when a constraint names it."""
    poss = _possible(plan)
    airports = sorted({p for pl in poss for p in pl.places})
    if len(airports) < BREADTH_MIN_AIRPORTS:
        return None
    cons = {**plan.narrative_causes(), **plan.constraints("terminal_constraints")}
    uncaused = []
    for a in airports:
        covered = _covered(a, cons, facility_of)
        if covered and metar_supports is not None and metar_supports(a) is False:
            covered = False
        if not covered:
            uncaused.append(a)
    if len(uncaused) < BREADTH_MIN_UNCAUSED:
        return None
    return Hit("ops_plan_breadth_without_cause", "breadth", uncaused,
               f"{len(airports)} airports with a possible ground stop or delay program; "
               f"{len(uncaused)} with no cause cited in the plan",
               {"possible": airports, "uncaused": uncaused})


def no_recovery_plan(plan: Plan) -> Hit | None:
    """R4: broad possible stops and nothing in the recovery section."""
    airports = sorted({p for pl in _possible(plan) for p in pl.places})
    if len(airports) < BREADTH_MIN_AIRPORTS or not plan.recovery_none():
        return None
    return Hit("ops_plan_no_recovery", "norecovery", airports,
               f"{len(airports)} airports with a possible ground stop or delay program and no recovery plan listed",
               {"possible": airports})


def _hours(t: str | None) -> float | None:
    if not t or len(t) != 4 or not t.isdigit():
        return None
    return int(t[:2]) + int(t[2:]) / 60.0


def _planned_times(plan: Plan) -> dict[tuple[str, str], float]:
    """(airport, AFTER/UNTIL/FROM) -> hours. Keyed on the kind of time too: an AFTER start that later becomes an
    UNTIL end (the window began) is not churn (11-13 replay, 2026-12-14)."""
    out = {}
    for pl in _possible(plan):
        h = _hours(pl.t1)
        if h is None:
            continue
        for p in pl.places:
            out[(p, pl.when or "-")] = h
    return out


def plan_churn(plans: list[Plan]) -> Hit | None:
    """R2 over consecutive plans (oldest first): airports whose planned time moved >= CHURN_MIN_SHIFT_H later and
    then back (or earlier and then back) at least once."""
    series: dict[tuple[str, str], list[float]] = {}
    for pl in plans:
        for a, h in _planned_times(pl).items():
            s = series.setdefault(a, [])
            if not s or s[-1] != h:
                s.append(h)
    churned = []
    for (a, _when), s in series.items():
        moves = [(b - a_) for a_, b in zip(s, s[1:])]
        moves = [((m + 12) % 24) - 12 for m in moves]               # wrap across midnight
        big = [m for m in moves if abs(m) >= CHURN_MIN_SHIFT_H]
        if any(x > 0 for x in big) and any(x < 0 for x in big) and a not in churned:
            churned.append(a)
    churned.sort()
    if len(churned) < CHURN_MIN_AIRPORTS:
        return None
    return Hit("ops_plan_churn", "churn", churned,
               f"{len(churned)} airports' planned stop or delay times moved hours later and back across the day's plans",
               {"airports": churned, "plans": len(plans)})


def volume_off_pattern(plan: Plan, prior_programs=None, at: float | None = None) -> list[Hit]:
    """R3. prior_programs(airport, hour_of_week, days) -> count of volume-coded/uncaused programs at that airport in
    that hour of the week over the previous `days`, or None when no history is available (then nothing fires)."""
    if prior_programs is None:
        return []
    cons = plan.constraints("terminal_constraints")
    at = at if at is not None else plan.issued_at
    if at is None:
        return []
    d = dt.datetime.fromtimestamp(at, tz=dt.timezone.utc)
    how = d.weekday() * 24 + d.hour
    hits = []
    for pl in plan.plan_lines("terminal_active"):
        if not PROGRAM_RX.search(pl.what):
            continue
        for a in pl.places:
            if a.upper() in NOT_AN_AIRPORT or not AIRPORT_RX.match(a.upper()):
                continue                                   # not an airport: R3 has no hour-of-week norm for it
            why = cons.get(a, "")
            if why and not VOLUME_RX.search(why) and WEATHER_RX.search(why):
                continue                                   # weather-caused: not this rule
            n = prior_programs(a, how, PATTERN_DAYS)
            if n is None or n > 0:
                continue
            hits.append(Hit("ops_plan_volume_off_pattern", f"volume|{a}", [a],
                            f"{a}: {'volume-coded' if why else 'uncaused'} program with none like it at this hour "
                            f"of the week in {PATTERN_DAYS} days", {"cause": why or None}))
    return hits


# 2026-12-24 (operator, Friday the 13th replay): R5 went silent whenever ANY centre in the plan cited weather. On the
# 11-13 plans, thunderstorms cited for three east-coast centres silenced a partial route initiative in a fourth centre
# that cited nothing. R5 now judges each initiative against its own centres.
INITIATIVE_FACILITIES_FILE = Path(__file__).resolve().parents[2] / "config" / "ops-plan-initiative-facilities.json"
_FACILITY_TOKEN_RX = re.compile(r"^[A-Z][A-Z0-9]{2}$")
_CENTRE_RX = re.compile(r"^Z[A-Z]{2}$")                  # a US en route centre identifier
_initiative_table: list[tuple[re.Pattern, list[str]]] | None = None


def _initiative_rows() -> list[tuple[re.Pattern, list[str]]]:
    global _initiative_table
    if _initiative_table is None:
        rows = []
        try:
            data = json.loads(INITIATIVE_FACILITIES_FILE.read_text(encoding="utf-8"))
            for r in data.get("initiatives", []):
                rows.append((re.compile(r["pattern"], re.I), [f.upper() for f in r.get("facilities", [])]))
        except (OSError, ValueError, KeyError, re.error):
            rows = []                                        # no table: every initiative keeps the plan-wide check
        _initiative_table = rows
    return _initiative_table


def initiative_facilities(initiative: str, known: set[str], table=None) -> list[str]:
    """The centres an en route initiative belongs to: a centre code inside its own name (a centre identifier, or any
    facility the plan's en route constraints list), else the first matching row of the tracked table. [] = unmapped."""
    name = initiative.split(":", 1)[-1].upper()
    own = [t for t in re.split(r"[_:\-\s/]+", name)
           if _FACILITY_TOKEN_RX.match(t) and (t in known or _CENTRE_RX.match(t))]
    if own:
        return own
    for rx, facs in (_initiative_rows() if table is None else table):
        if rx.search(name):
            return facs
    return []


_INI_SUFFIX_RX = re.compile(r"^(PARTIAL|FULL|NO|ARS|RTES?|ROUTES?|\d+[A-Z]?)$")


def narrative_cause_for(initiative: str, plans) -> str | None:
    """The cause a plan's free-text paragraph gives for this initiative ("LAKE ERIE WEST ISSUED ... DUE TO
    THUNDERSTORMS"), searched in the given plans (the current one and the day's earlier ones). The initiative is
    named in the sentence when its first two name words appear together. None = no stated cause."""
    words = [w for w in re.split(r"[_\s]+", initiative.split(":", 1)[-1].upper()) if w and not _INI_SUFFIX_RX.match(w)]
    if len(words) < 2:
        return None
    phrase = " ".join(words[:2])
    for pl in plans:
        for sentence in re.split(r"\.\s+", " ".join(pl.lines("narrative")).upper()):
            if phrase in re.sub(r"\s+", " ", sentence):
                cause = WEATHER_RX.search(sentence) or NONWX_CAUSE_RX.search(sentence)
                if cause:
                    return cause.group(0).upper()
    return None


def enroute_without_weather(plan: Plan, table=None, earlier=None) -> list[Hit]:
    """R5: each active/planned en route initiative whose facilities' constraints cite no weather and no named
    non-weather cause. A mapped initiative is judged on its own centres' constraints; an unmapped one on any weather
    in the plan (the pre-12-24 behaviour). A cause the narrative paragraph gives for the initiative, in this plan or an
    earlier one of the same day (earlier), counts as cited."""
    cons = plan.constraints("enroute_constraints")
    known = set(cons)
    narrative_plans = [plan] + list(earlier or [])
    hits = []
    for name in ("enroute_active", "enroute_planned", "afp_active", "afp_planned"):
        for ln in plan.lines(name):
            u = ln.upper()
            if u.strip() == "NONE":
                continue
            m = re.search(r"\b(FCA\d+[:\w-]*|AFP[:\w-]*|[A-Z0-9_]{6,})\b", u)
            ini = m.group(1) if m else u[:40]
            uw = u.replace("_", " ").replace(":", " ")
            if NONWX_CAUSE_RX.search(uw) or WEATHER_RX.search(uw):
                continue                                   # the line names its own cause
            if narrative_cause_for(ini, narrative_plans):
                continue                                   # the plan's own paragraph states its cause
            facs = initiative_facilities(ini, known, table)
            if facs:
                cited = " ".join(cons.get(f, "") for f in facs)
                if WEATHER_RX.search(cited) or NONWX_CAUSE_RX.search(cited.replace("_", " ")):
                    continue                               # its own centre cites a cause
                why = f"no cause cited for {'/'.join(facs)}"
            else:
                cited = " ".join(cons.values())
                if WEATHER_RX.search(cited):
                    continue                               # unmapped: some en route weather is cited in this plan
                why = "no weather cited in the plan"
            hits.append(Hit("ops_plan_enroute_without_weather", f"enroute|{ini}", [],
                            f"en route initiative {ini} with {why}",
                            {"initiative": ini, "section": name, "facilities": facs}))
    return hits


MAJOR_HUBS_FILE = Path(__file__).resolve().parent / "ops_plan_major_hubs.json"
_major_table: dict[str, dict] | None = None


def major_hubs() -> dict[str, dict]:
    """{hub: {'weight', 'region', 'icao'}} from ops_plan_major_hubs.json (it ships inside src/). An unreadable file
    gives {}, so R6 never fires blindly."""
    global _major_table
    if _major_table is None:
        try:
            data = json.loads(MAJOR_HUBS_FILE.read_text(encoding="utf-8"))
            table = {}
            for k, v in (data.get("hubs") or {}).items():
                row = {"weight": int(v.get("weight", 1)), "region": v.get("region", "interior"),
                       "icao": (v.get("icao") or "K" + k).upper()}
                for name in [k] + list(v.get("aka") or []):            # aka: a former code still in older plans
                    table[name.upper()] = row
            _major_table = table
        except (OSError, ValueError, AttributeError, TypeError):
            _major_table = {}
    return _major_table


def _has_probable(plan: Plan) -> bool:
    return any(PROBABLE_RX.search(pl.what) and PROGRAM_RX.search(pl.what) for pl in plan.plan_lines("terminal_planned"))


def _planned_at(plan: Plan, hhmm: str | None) -> float | None:
    """A plan line's HHMM as a time: on the plan's own UTC day, or the next day when it is more than 12 h earlier
    than the plan (an overnight time)."""
    if plan.issued_at is None:
        return None
    h = _hours(hhmm)
    if h is None:
        return plan.issued_at
    day0 = plan.issued_at - plan.issued_at % 86400
    t = day0 + h * 3600
    return t + 86400 if t < plan.issued_at - 12 * 3600 else t


def _measures(plan: Plan) -> dict[str, float]:
    """airport -> the time its measure applies: each possible or planned GS/DP (its planned time) and each active
    program (the plan's time). The earliest time wins."""
    out: dict[str, float] = {}
    for name in ("terminal_planned", "terminal_active"):
        for pl in plan.plan_lines(name):
            if not PROGRAM_RX.search(pl.what):
                continue
            t = _planned_at(plan, pl.t1) if name == "terminal_planned" else plan.issued_at
            for p in pl.places:
                p = p.upper()
                if t is not None and (p not in out or t < out[p]):
                    out[p] = t
    return out


def _cause_for(a: str, cons: dict[str, str], facility_of=None) -> str:
    fac = facility_of(a) if facility_of else None
    return (cons.get(a) or (cons.get(fac) if fac else "") or "").strip()


def hub_verdicts(plan: Plan, wx=None, facility_of=None, now: float | None = None, hubs: dict | None = None) -> dict:
    """Per major hub with a measure in the plan: its stated cause and two verdicts from common.cause_check.
      live      the METARs of the 90 minutes before the plan, and the TAF in force at the measure's planned time
      lookback  the METARs from 30 minutes before to 90 minutes after the planned time (only once that has passed)
    wx: an object with metars(icao, t0, t1) -> [raw] and taf(icao, issued_before, at) -> [Obs] (common.cause_check
    Obs). Without wx a weather cause is 'unknown'; a missing cause is still 'no_cause'."""
    from common import cause_check as cc
    table = major_hubs() if hubs is None else hubs
    cons = {**plan.narrative_causes(), **plan.constraints("terminal_constraints")}
    out = {}
    for a, t in sorted(_measures(plan).items()):
        h = table.get(a) or table.get(a[1:] if len(a) == 4 and a[0] == "K" else a)
        if not h:
            continue
        why = _cause_for(a, cons, facility_of)
        icao = h["icao"]
        live_m = [cc.parse_metar(r) for r in (wx.metars(icao, plan.issued_at - 5400, plan.issued_at) if wx else [])]
        live_t = wx.taf(icao, plan.issued_at, t) if wx else []
        row = {"cause": why or None, "weight": h["weight"], "region": h["region"], "at": t,
               "live": cc.verdict(why, [m for m in live_m if m], live_t)}
        if wx and now is not None and now >= t + 5400:
            back = [cc.parse_metar(r) for r in wx.metars(icao, t - 1800, t + 5400)]
            row["lookback"] = cc.verdict(why, [m for m in back if m], [])
        out[a] = row
    return out


UNSUPPORTED = ("unsupported", "no_cause")


def major_hubs_unsupported(plan: Plan, wx=None, facility_of=None, now: float | None = None,
                           hubs: dict | None = None) -> list[Hit]:
    """R6. Measures at major hubs whose cause is missing or not borne out by the hub's METAR and TAF, with no exit:
    nothing firmed up to probable and the recovery section NONE. Fires when the unsupported hubs' weight reaches
    MAJOR_MIN_WEIGHT across at least MAJOR_MIN_HUBS hubs, spread over MAJOR_MIN_REGIONS of east coast, west coast and
    mid-country. A second hit (key majorhubs_lookback) fires on the same bar
    once the planned times have passed, from the METARs at those times."""
    if not plan.recovery_none() or _has_probable(plan):
        return []
    v = hub_verdicts(plan, wx, facility_of, now, hubs)
    hits = []
    for mode, key in (("live", "majorhubs"), ("lookback", "majorhubs_lookback")):
        bad = sorted(a for a, r in v.items() if r.get(mode) in UNSUPPORTED)
        weight = sum(v[a]["weight"] for a in bad)
        regions = sorted({v[a]["region"] for a in bad})
        spread = len(set(regions) & {"east", "west", "interior"})
        if len(bad) < MAJOR_MIN_HUBS or weight < MAJOR_MIN_WEIGHT or spread < MAJOR_MIN_REGIONS:
            continue
        hits.append(Hit("ops_plan_major_hubs_unsupported" + ("" if mode == "live" else "_lookback"), key, bad,
                        f"measures at {len(bad)} major hubs (weight {weight}, {', '.join(regions)}) with no cause, or "
                        f"a cause the {'METAR and TAF do' if mode == 'live' else 'METARs at the planned times did'} "
                        f"not bear out; nothing probable yet and no recovery plan listed",
                        {"mode": mode, "weight": weight, "regions": regions,
                         "no_cause": [a for a in bad if v[a][mode] == "no_cause"],
                         "unsupported": [a for a in bad if v[a][mode] == "unsupported"],
                         "hubs_with_measures": len(v),
                         "supported": sorted(a for a, r in v.items() if r.get(mode) == "supported")}))
    return hits


def metar_supports_fn(plan: Plan, wx, facility_of=None):
    """R1's hook: airport -> False when its METAR (90 minutes before the plan) does not bear out the cause the plan
    states for it, True when it does, None when it cannot say."""
    from common import cause_check as cc
    cons = {**plan.narrative_causes(), **plan.constraints("terminal_constraints")}

    def fn(a: str):
        why = _cause_for(a, cons, facility_of)
        icao = (major_hubs().get(a) or {}).get("icao") or ("K" + a if len(a) == 3 else a)
        obs = [cc.parse_metar(r) for r in wx.metars(icao, plan.issued_at - 5400, plan.issued_at)]
        r = cc.verdict(why, [o for o in obs if o], [])
        return {"supported": True, "unsupported": False}.get(r)
    return fn


_CAP_LINE_RX = re.compile(r"(CAPP(?:ED|ING)|\bCAPS\b)", re.I)
_CAP_HEADER_RX = re.compile(r"CDRS/SWAP/CAPPING/TUNNELING/HOTLINE/DIVERSION\s+RECOVERY", re.I)
CAP_LEVELS = ("possible", "probable", "required")


def cap_level(text: str) -> str | None:
    """The level a capping line states: probable, possible, or required (RQD, must comply, do not request higher,
    or a capping line with no qualifier, which is in force; an "AFTER hhmm" line with no qualifier is planned, so
    probable). None: the line is not about capping."""
    t = _CAP_HEADER_RX.sub(" ", text or "")
    if CAP_REQUIRED_RX.search(t):
        return "required"
    if not _CAP_LINE_RX.search(t):
        return None
    if CAP_PROBABLE_RX.search(t):
        return "probable"
    if CAP_POSSIBLE_RX.search(t):
        return "possible"
    if re.match(r"^\s*AFTER\b", t, re.I):
        return "probable"                  # planned from a time, not yet in force
    return "required"


def capped_under_programs(advisories: list[dict]) -> list[Hit]:
    """R7 over one day's advisories [{'number','title','facilities','body'}]: altitude capping that is possible,
    probable or required (operator 2026-12-26: all three) on a day with an EDCT program (AFP or GDP) in force. Each
    line that names capping is read on its own; its centres are the centre codes in that line, else the advisory's
    facilities. One hit per (level, centres), keyed on those (never an advisory number or time)."""
    programs = [a for a in advisories if EDCT_PROGRAM_RX.search(a.get("title") or "")
                and not EDCT_CANCEL_RX.search(a.get("title") or "")]
    if not programs:
        return []
    found: dict[tuple, dict] = {}
    for a in advisories:
        title = a.get("title") or ""
        lines = [title] + (a.get("body") or "").splitlines()
        for ln in lines:
            lvl = cap_level(ln)
            if not lvl:
                continue
            u = ln.upper()
            centres = sorted(set(re.findall(r"\bZ[A-Z]{2}\b", u)))
            facs = centres or sorted({f.strip().upper() for f in re.split(r"[/,\s]+", a.get("facilities") or "")
                                      if f.strip()})
            fls = sorted({int(x) for x in CAP_FL_RX.findall(f"{title}\n{a.get('body') or ''}")}) if lvl == "required" \
                else []
            k = (lvl, "/".join(facs) or "?")
            row = found.setdefault(k, {"facs": facs, "advisories": [], "fls": set()})
            if a.get("number") not in row["advisories"]:
                row["advisories"].append(a.get("number"))
            row["fls"] |= set(fls)
    hits = []
    for (lvl, fkey), row in sorted(found.items(), key=lambda kv: (-CAP_LEVELS.index(kv[0][0]), kv[0][1])):
        fls = sorted(row["fls"])
        hits.append(Hit("advzy_capped_under_programs", f"capped|{lvl}|{fkey}", row["facs"],
                        f"{lvl} altitude capping{' at or below FL' + str(fls[0]) if fls else ''}"
                        f"{' for ' + fkey if fkey != '?' else ''} while {len(programs)} EDCT program advisories are in "
                        f"force: flights that file low to stay clear of the EDCTs "
                        f"{'cannot' if lvl == 'required' else 'may not be able to'} request higher on these routes",
                        {"level": lvl, "advisories": row["advisories"][:20], "flight_levels": fls,
                         "programs": len(programs)}))
    return hits


def evaluate(plans: list[Plan], facility_of=None, metar_supports=None, prior_programs=None, wx=None,
             now: float | None = None) -> list[Hit]:
    """The six plan rules on the newest plan (R2 over the whole list, oldest first). De-duplicated on Hit.key.
    wx (see hub_verdicts) feeds R6's cause check and, when metar_supports is not given, R1's METAR hook."""
    if not plans:
        return []
    last = plans[-1]
    if metar_supports is None and wx is not None and last.issued_at is not None:
        metar_supports = metar_supports_fn(last, wx, facility_of)
    hits: list[Hit] = []
    for h in (breadth_without_cause(last, facility_of, metar_supports), no_recovery_plan(last), plan_churn(plans)):
        if h:
            hits.append(h)
    hits += major_hubs_unsupported(last, wx, facility_of, now)
    hits += volume_off_pattern(last, prior_programs)
    hits += enroute_without_weather(last, earlier=plans[:-1])
    seen, out = set(), []
    for h in hits:
        if h.key not in seen:
            seen.add(h.key)
            out.append(h)
    return out
