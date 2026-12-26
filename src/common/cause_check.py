"""common.cause_check -- does the weather that a traffic measure names actually show in the METARs and TAFs?
(operator 2026-12-26, for ops_plan R6 and R1's METAR hook.)

A ground stop, delay program, cap or tunnel names a cause ("LOW CIGS", "WIND", "TSTMS"). This module reads the
airport's METARs and TAFs and says whether they support that cause:

  parse_metar(raw)                    -> Obs | None        one observation (wind, gust, visibility, ceiling, weather)
  parse_taf(raw, issued_at)           -> [Period]          prevailing (base/FM/BECMG) and TEMPO/PROB periods
  conditions_at(periods, t)           -> [Obs]             every TAF condition in force at t (prevailing + TEMPO)
  cause_classes(text)                 -> set[str]          wind, ceiling, visibility, convective, winter, rain
  is_weather_cause(text)              -> bool
  supports(classes, obs)              -> bool              one observation or forecast condition
  verdict(cause, metars, taf_obs)     -> str               supported | unsupported | no_cause | not_weather | unknown

Thresholds are deliberately generous (a busy hub programs for weather well above minimums): wind gust >= 25 kt or
sustained >= 20 kt; ceiling at or below 3,000 ft; visibility at or below 3 SM; thunderstorms or CB for convective;
snow, freezing precipitation, ice pellets or hail for winter; rain with a ceiling at or below 3,000 ft or visibility
at or below 5 SM. A measure is unsupported only when evidence exists and none of it supports the cause.
Pure functions; nothing here reads the database or the network.
"""
from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass, field

WIND_GUST_KT = 25
WIND_SUSTAINED_KT = 20
CEILING_FT = 3000
VIS_SM = 3.0
RAIN_VIS_SM = 5.0

CAUSE_RX = {
    "wind": re.compile(r"\b(WINDS?|WND|GUSTS?|XWIND|CROSSWIND|WIND\s+SHEAR|LLWS)\b", re.I),
    "ceiling": re.compile(r"\b(LOW\s+CIGS?|CIGS?|CEILINGS?|LOW\s+CEILINGS?|IFR|MVFR)\b", re.I),
    "visibility": re.compile(r"\b(VIS|VSBY|LOW\s+VIS|FOG|FG|BR|MIST|HAZE|HZ|SMOKE|FU|DUST|DU)\b", re.I),
    "convective": re.compile(r"\b(TSTMS?|TS|THUNDERSTORMS?|CONVECTION|CONVECTIVE|CB|LIGHTNING|LTG)\b", re.I),
    "winter": re.compile(r"\b(SNOW|SN|SHSN|FZRA|FZDZ|ICE|ICING|FREEZING|DEICING|DE-ICING|WINTER)\b", re.I),
    "rain": re.compile(r"\b(RAIN|RA|SHRA|DZ|DRIZZLE)\b", re.I),
}
WEATHER_WORD_RX = re.compile(r"\b(WX|WEATHER)\b", re.I)
NONWX_RX = re.compile(r"\b(VOLUME|EQUIPMENT|EQ|STAFFING|CONSTRUCTION|RWY|RUNWAY|VIP|SECURITY|LAUNCH|REENTRY|"
                      r"MILITARY|OUTAGE|CAPACITY|SEASONAL|SPACE)\b", re.I)


@dataclass
class Obs:
    wind_kt: int | None = None
    gust_kt: int | None = None
    vis_sm: float | None = None
    ceiling_ft: int | None = None
    wx: set = field(default_factory=set)
    cb: bool = False


@dataclass
class Period:
    start: float
    end: float
    obs: Obs
    tempo: bool = False


_WIND_RX = re.compile(r"^(?:\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT$")
_SKY_RX = re.compile(r"^(BKN|OVC|VV)(\d{3})(CB|TCU)?$")
_FEW_CB_RX = re.compile(r"^(FEW|SCT)\d{3}CB$")
_WX_RX = re.compile(r"^(?:[-+]|VC)?(?:MI|PR|BC|DR|BL|SH|TS|FZ)?(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|"
                    r"PO|SQ|FC|SS|DS)+$|^(?:[-+])?TS$")


def _vis(tok: str) -> float | None:
    """"10SM", "P6SM", "M1/4SM", "1/2SM", "1 1/2SM" -> statute miles; None if unreadable."""
    t = tok[:-2].lstrip("PM")
    total = 0.0
    for part in t.split():
        if "/" in part:
            n, _, d = part.partition("/")
            if not (n.isdigit() and d.isdigit() and int(d)):
                return None
            total += int(n) / int(d)
        elif part.isdigit():
            total += int(part)
        else:
            return None
    return total if t else None


def _wx_codes(tok: str) -> set:
    t = tok.lstrip("+-").replace("VC", "")
    out = set()
    for code in ("TS", "SH", "FZ", "DZ", "RA", "SN", "SG", "IC", "PL", "GR", "GS", "BR", "FG", "FU", "HZ", "DU",
                 "SQ", "FC"):
        if code in t:
            out.add(code)
    return out


def _obs_from_tokens(toks: list[str]) -> Obs:
    o = Obs()
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok == "RMK":
            break
        m = _WIND_RX.match(tok)
        if m and o.wind_kt is None:
            o.wind_kt = int(m.group(1))
            o.gust_kt = int(m.group(2)) if m.group(2) else None
        elif tok.endswith("SM"):
            whole = tok
            if i > 0 and re.fullmatch(r"\d", toks[i - 1]) and re.fullmatch(r"\d/\dSM", tok):
                whole = toks[i - 1] + " " + tok                  # "1 1/2SM"
            v = _vis(whole)
            if v is not None:
                o.vis_sm = v
        elif tok == "CAVOK":
            o.vis_sm = 10.0
        else:
            ms = _SKY_RX.match(tok)
            if ms:
                h = int(ms.group(2)) * 100
                o.ceiling_ft = h if o.ceiling_ft is None else min(o.ceiling_ft, h)
                o.cb = o.cb or ms.group(3) == "CB"
            elif _FEW_CB_RX.match(tok):
                o.cb = True
            elif _WX_RX.match(tok):
                o.wx |= _wx_codes(tok)
        i += 1
    return o


def parse_metar(raw: str | None) -> Obs | None:
    toks = (raw or "").split()
    if len(toks) < 3:
        return None
    return _obs_from_tokens(toks)


_GROUP_RX = re.compile(r"\b(FM\d{6}|TEMPO|BECMG|PROB\d{2}(?:\s+TEMPO)?)\b")
_RANGE_RX = re.compile(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$")


def _at(day: int, hour: int, minute: int, ref: dt.datetime) -> float:
    base = ref.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if day < ref.day - 20:                                     # the period runs into next month
        base = (base + dt.timedelta(days=32)).replace(day=1)
    return calendar.timegm((base + dt.timedelta(days=day - 1, hours=hour, minutes=minute)).timetuple())


def _end_prevailing(periods: list[Period], at: float) -> None:
    prev = [p for p in periods if not p.tempo]
    if prev:
        prev[-1].end = min(prev[-1].end, at)


def parse_taf(raw: str | None, issued_at: float) -> list[Period]:
    """A full TAF (as NWWS sends it). The base group and each FM/BECMG group prevail from their start; TEMPO and
    PROB groups cover their own range. Unreadable groups are skipped."""
    text = re.sub(r"\s+", " ", (raw or "").replace("=", " ")).strip()
    ref = dt.datetime.fromtimestamp(issued_at, tz=dt.timezone.utc)
    toks = text.split(" ")
    vi = next((i for i, t in enumerate(toks) if _RANGE_RX.match(t)), None)
    if vi is None:
        return []
    m = _RANGE_RX.match(toks[vi])
    v_from, v_to = _at(int(m.group(1)), int(m.group(2)), 0, ref), _at(int(m.group(3)), int(m.group(4)), 0, ref)
    parts = _GROUP_RX.split(" ".join(toks[vi + 1:]))
    periods: list[Period] = [Period(v_from, v_to, _obs_from_tokens(parts[0].split()))]
    k = 1
    while k + 1 < len(parts):
        head, body = parts[k].strip(), parts[k + 1].split()
        k += 2
        if head.startswith("FM"):
            d, h, mi = int(head[2:4]), int(head[4:6]), int(head[6:8])
            start = _at(d, h, mi, ref)
            _end_prevailing(periods, start)
            periods.append(Period(start, v_to, _obs_from_tokens(body)))
        elif body and _RANGE_RX.match(body[0]):
            r = _RANGE_RX.match(body[0])
            a, b = _at(int(r.group(1)), int(r.group(2)), 0, ref), _at(int(r.group(3)), int(r.group(4)), 0, ref)
            if head == "BECMG":
                _end_prevailing(periods, a)
                periods.append(Period(a, v_to, _obs_from_tokens(body[1:])))
            else:
                periods.append(Period(a, b, _obs_from_tokens(body[1:]), tempo=True))
    return periods


def conditions_at(periods: list[Period], t: float) -> list[Obs]:
    prevailing = [p for p in periods if not p.tempo and p.start <= t < p.end]
    out = [prevailing[-1].obs] if prevailing else []
    out += [p.obs for p in periods if p.tempo and p.start <= t < p.end]
    return out


def cause_classes(text: str | None) -> set:
    t = text or ""
    return {k for k, rx in CAUSE_RX.items() if rx.search(t)}


def is_weather_cause(text: str | None) -> bool:
    return bool(cause_classes(text) or WEATHER_WORD_RX.search(text or ""))


def supports(classes: set, o: Obs) -> bool:
    """True when one observation or forecast condition supports any of the named cause classes. A bare "WX" or
    "WEATHER" (no class) is supported by any of the conditions below."""
    gust = max(o.gust_kt or 0, 0)
    wind = (o.wind_kt or 0) >= WIND_SUSTAINED_KT or gust >= WIND_GUST_KT
    ceiling = o.ceiling_ft is not None and o.ceiling_ft <= CEILING_FT
    vis = o.vis_sm is not None and o.vis_sm <= VIS_SM
    conv = "TS" in o.wx or o.cb
    winter = bool(o.wx & {"SN", "SG", "PL", "GR", "GS", "IC"}) or ("FZ" in o.wx)
    rain = bool(o.wx & {"RA", "DZ"}) and (ceiling or (o.vis_sm is not None and o.vis_sm <= RAIN_VIS_SM))
    checks = {"wind": wind, "ceiling": ceiling, "visibility": vis, "convective": conv, "winter": winter,
              "rain": rain or ceiling or vis}
    if not classes:
        return any(checks.values())
    return any(checks[c] for c in classes if c in checks)


def verdict(cause: str | None, metars: list[Obs], taf_obs: list[Obs]) -> str:
    """supported: some METAR or TAF condition supports the named weather. unsupported: evidence exists and none
    supports it. no_cause: nothing named. not_weather: a non-weather cause (volume, equipment, runway ...), which
    this check cannot test. unknown: no METAR and no TAF to test against."""
    if not (cause or "").strip():
        return "no_cause"
    if not is_weather_cause(cause):
        return "not_weather" if NONWX_RX.search(cause or "") else "no_cause"
    evidence = [o for o in (metars or []) + (taf_obs or []) if o is not None]
    if not evidence:
        return "unknown"
    classes = cause_classes(cause)
    return "supported" if any(supports(classes, o) for o in evidence) else "unsupported"
