"""common/nas_disruption.py -- NAS disruption tripwire, pure logic (spec v4 sections 4-7; 2026-12-12, approved under
the code freeze). No I/O here: common/nas_infra.py reads the tables, calls these functions and writes/pushes.

Signals (section 4): each trigger returns zero or more Signal records with a stable key (never a timestamp of the
run or wording), so nas_disruption_signals' UNIQUE(trigger, signal_key) makes a restart or replay silent.
  national   ATCSCC advisory naming a national/nationwide stop; NOTAM nationwide ground stop; D-ATIS "nationwide"
             at 2+ airports
  watch      the ground-stop tripwire's wide / equipment-cluster state (folded in from its report, not redone);
             ACARS "ATC ZERO"; departure collapse with the arrival guard; STDDS links FAILED at 6+ facilities in
             15 min (common.stdds_ismc); comms restrictions from 2+ facilities in 30 min; 4+ centres to TBFM MANUAL in
             15 min (common.tbfm_infra.manual_surge); SWIM pause with our uplink healthy; ERAM INA / switchover /
             planned shutdown outside the centre's learned window ("no baseline yet" for its first 28 days)
Rejected (kept rejected, spec section 4): one centre's SFDPS rate against its own hour; national holding alone;
APREQ change volume; plain "ATC ZERO" NOTAMs (scheduled military closures).

Own-feed gate (section 5): a signal whose feed is ours-stale / reconnecting / shed, or any signal while the default
route is the failover hotspot, is marked our_feed and never opens an event or escalates.

Breadth (section 6): distinct sites per kind in the last 30 min against the same measure over the previous 28 days
within +/-1 h of the same UTC hour; < 3 sites is always normal; > p95 elevated, > p99 high, > max extreme. Two or
more kinds beyond their 28-day max with 3+ sites -> WATCH (pushed); two or more above p99 -> elevated (map only).
Before 28 days of samples exist the breadth tier says "no baseline yet" and never pushes. AIRAC nights are labelled
and never push.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

WINDOW_S = 30 * 60                 # breadth window and episode bucket
BASELINE_DAYS = 28
HOUR_TOLERANCE_S = 3600
MIN_SITES = 3
COMMS_WINDOW_S = 30 * 60
COMMS_MIN_FACILITIES = 2
ATIS_MIN_AIRPORTS = 2
ATIS_FRESH_S = 2 * 3600
COLLAPSE_DEP_RATIO = 0.35
COLLAPSE_ARR_GUARD = 0.6
COLLAPSE_MIN_TRAILING = 20         # a trailing departure count this small is too thin to judge
SWIM_PAUSE_S = 10 * 60             # every SWIM heartbeat older than this at once
ERAM_WINDOW_MIN_DAYS = 3           # an (hour) counts as a centre's routine INA hour once seen on 3+ days
EVENT_QUIET_CLOSE_S = 60 * 60      # an open event closes after an hour with no qualifying signal

KINDS = ("link", "tbfm", "centre", "eq", "release")
LEVEL_RANK = {"watch": 1, "national": 2}
ET = ZoneInfo("America/New_York")

# AIRAC: 28-day cycles; 2601 became effective 2026-01-22. Effective nights are labelled (elevated is expected).
AIRAC_ANCHOR = dt.datetime(2026, 1, 22, tzinfo=dt.timezone.utc).timestamp()
AIRAC_CYCLE_S = 28 * 86400

NATIONAL_ADVISORY_RX = re.compile(
    r"\b(NATIONAL|NATIONWIDE|ALL\s+(?:US\s+|CONUS\s+)?AIRPORTS)\b.{0,80}\b(GROUND\s+STOP|GROUND\s+HOLD|ATC\s+ZERO)\b"
    r"|\b(GROUND\s+STOP|GROUND\s+HOLD)\b.{0,80}\b(NATIONAL|NATIONWIDE|ALL\s+(?:US\s+|CONUS\s+)?AIRPORTS)\b",
    re.I | re.S)
NOTAM_NATIONWIDE_RX = re.compile(r"\bNATION(?:AL|WIDE)\s+GROUND\s+STOP\b", re.I)
ATIS_NATIONWIDE_RX = re.compile(r"\bNATION(?:AL|WIDE)\b.{0,60}\b(GROUND\s+STOP|GROUND\s+HOLD|ATC\s+ZERO)\b"
                                r"|\b(GROUND\s+STOP|GROUND\s+HOLD)\b.{0,60}\bNATION(?:AL|WIDE)\b", re.I | re.S)
ATC_ZERO_RX = re.compile(r"\bATC\s+ZERO\b", re.I)
COMMS_REASON_RX = re.compile(r"\bEQ\s*:\s*(FREQ|COMM|COM\b|RADIO|RCAG|BUEC|VSCS)|\bFREQ(?:UENCY)?\s+(OUTAGE|OTS|FAIL)"
                             r"|\bCOMM(?:UNICATION)?S?\s+(OUTAGE|OTS|FAIL)", re.I)
ERAM_EVENT_FIELDS = {"operationalNativeStatus_140a": {"INA"}, "switchOverStatus_140c": None,
                     "plannedShutdownStatus_140b": None}


@dataclass
class Signal:
    trigger: str
    key: str                       # stable identity, part of UNIQUE(trigger, signal_key)
    level: str | None              # 'watch' | 'national' | None (recorded, never opens)
    at: float
    feed: str | None = None        # the SWIM feed behind it (own-feed gate), None = not feed-borne
    detail: dict = field(default_factory=dict)
    our_feed: bool = False


# ---------------------------------------------------------------------------------------------- time helpers

def fmt_utc_et(ts: float) -> str:
    """'18:25Z (13:25 ET)' -- UTC with ET beside it, through the system zone database (never a hand offset)."""
    u = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    e = u.astimezone(ET)
    return f"{u:%H:%MZ} ({e:%H:%M} ET)"


def airac_night(ts: float) -> bool:
    """True from 18:00Z the evening before an AIRAC effective date until 12:00Z on it."""
    k = round((ts - AIRAC_ANCHOR) / AIRAC_CYCLE_S)
    for n in (k - 1, k, k + 1):
        eff = AIRAC_ANCHOR + n * AIRAC_CYCLE_S
        if eff - 6 * 3600 <= ts < eff + 12 * 3600:
            return True
    return False


def bucket(ts: float, size: float = WINDOW_S) -> int:
    return int(ts // size) * int(size)


# ---------------------------------------------------------------------------------------------- triggers

def advisory_signals(advisories: list[dict]) -> list[Signal]:
    """National ATCSCC advisories: rows {advisory_number, title, body, received_at}."""
    out = []
    for a in advisories:
        text = f"{a.get('title') or ''}\n{a.get('body') or ''}"
        if NATIONAL_ADVISORY_RX.search(text):
            num = str(a.get("advisory_number") or a.get("advisory_key") or "")
            out.append(Signal("national_advisory", f"advzy:{num}", "national", float(a["received_at"]), "tfms",
                              {"advisory": num, "title": (a.get("title") or "")[:120]}))
    return out


def delay_adjustment_signals(advisories: list[dict], now: float) -> list[Signal]:
    """Ground delay program blankets (ATCSCC "CDM DELAY ADJUSTMENT", operator 2026-12-24): rows {advisory_number,
    advisory_key, title, body, received_at}. One gdp_delay_adjustment signal per advisory, and one
    gdp_delay_adjustment_end when its adjustment period is over. Level None: recorded and shown on the map's national
    list, never opens a disruption event (one airport's program is not a national disruption)."""
    from common import tmi_adjust
    out = []
    for a in advisories:
        adj = tmi_adjust.parse(a.get("title"), a.get("body"), float(a["received_at"]))
        if not adj:
            continue
        key = f"adj:{adj['element']}:{a.get('advisory_key') or adj.get('advisory') or a['received_at']}"
        detail = {k: adj.get(k) for k in ("element", "centre", "advisory", "blanket_min", "max_delta", "previous",
                                          "new", "period_start", "period_end", "dep_scope", "condition", "comments")}
        detail["airports"] = [adj["element"]]
        out.append(Signal("gdp_delay_adjustment", key, None, float(a["received_at"]), "tfms", detail))
        if adj.get("period_end") and now >= adj["period_end"]:
            out.append(Signal("gdp_delay_adjustment_end", key, None, float(adj["period_end"]), "tfms",
                              {"element": adj["element"], "advisory": adj.get("advisory"), "airports": [adj["element"]]}))
    return out


def gs_tripwire_signals(report: dict | None, now: float) -> list[Signal]:
    """Fold in the 11-18 ground-stop tripwire (its last report), never re-derive it: wide -> WATCH, equipment cluster
    -> WATCH. Keyed by its own state, so it is announced once per episode."""
    if not report:
        return []
    out = []
    if report.get("wide"):
        fac = report.get("gs_facilities") or []
        out.append(Signal("gs_wide", f"wide:{bucket(now, 6 * 3600)}", "watch", now, "tfms",
                          {"facilities": fac[:30], "count": len(fac)}))
    eq = report.get("equipment") or {}
    if eq.get("level") == "cluster" and eq.get("first"):
        out.append(Signal("gs_equipment", f"eq:{int(float(eq['first']) // (6 * 3600))}", "watch",
                          float(eq["first"]), "tfms", {"facilities": (eq.get("facilities") or [])[:30],
                                                       "reasons": (eq.get("reasons") or [])[:5]}))
    return out


def notam_signals(notams: list[dict], now: float) -> list[Signal]:
    """NOTAM nationwide ground stop in effect: rows {notam_id, text_body, effective_start, effective_end}."""
    out = []
    for n in notams:
        start, end = n.get("effective_start"), n.get("effective_end")
        if start is not None and float(start) > now:
            continue
        if end is not None and float(end) < now:
            continue
        if NOTAM_NATIONWIDE_RX.search(n.get("text_body") or ""):
            out.append(Signal("notam_nationwide_gs", f"notam:{n.get('notam_id')}", "national",
                              float(start) if start is not None else now, "fns", {"notam": n.get("notam_id")}))
    return out


def atis_signals(snapshots: list[dict], now: float) -> list[Signal]:
    """D-ATIS 'nationwide' at ATIS_MIN_AIRPORTS+ airports (fresh broadcasts only): rows {airport, body, seen_at}."""
    hits = sorted({s["airport"] for s in snapshots
                   if s.get("seen_at") is not None and now - float(s["seen_at"]) <= ATIS_FRESH_S
                   and ATIS_NATIONWIDE_RX.search(s.get("body") or "")})
    if len(hits) < ATIS_MIN_AIRPORTS:
        return []
    return [Signal("atis_nationwide", f"atis:{bucket(now, 6 * 3600)}", "national", now, "stdds",
                   {"airports": hits[:30], "count": len(hits)})]


def acars_signals(messages: list[dict]) -> list[Signal]:
    """ACARS 'ATC ZERO' (aircraft or ground stations saying a facility is at ATC zero): rows {id, at, text}."""
    out = []
    for m in messages:
        if ATC_ZERO_RX.search(m.get("text") or ""):
            out.append(Signal("acars_atc_zero", f"acars:{bucket(float(m['at']), 6 * 3600)}", "watch",
                              float(m["at"]), None, {"message_id": m.get("id")}))
    return out[:1]          # one per 6-hour key is all the signal table keeps anyway


def comms_signals(restrictions: list[dict], now: float) -> list[Signal]:
    """Frequency / comms restrictions from COMMS_MIN_FACILITIES+ facilities within COMMS_WINDOW_S:
    rows {facility, reason, start}."""
    fac: dict[str, float] = {}
    for r in restrictions:
        t = r.get("start")
        if t is None or not (now - COMMS_WINDOW_S <= float(t) <= now):
            continue
        if COMMS_REASON_RX.search(r.get("reason") or "") and r.get("facility"):
            fac[r["facility"]] = min(fac.get(r["facility"], float(t)), float(t))
    if len(fac) < COMMS_MIN_FACILITIES:
        return []
    first = min(fac.values())
    return [Signal("comms_restrictions", f"comms:{bucket(first)}", "watch", first, "tfms",
                   {"facilities": sorted(fac), "count": len(fac)})]


def collapse_signal(dep_now: float, dep_trailing: float | None, arr_now: float, arr_trailing: float | None,
                    now: float) -> list[Signal]:
    """Departure collapse with the arrival guard (removes DST and our own outages): departures < 0.35x trailing while
    arrivals stay >= 0.6x. A thin or missing trailing value never fires."""
    if not dep_trailing or not arr_trailing or dep_trailing < COLLAPSE_MIN_TRAILING:
        return []
    if dep_now < COLLAPSE_DEP_RATIO * dep_trailing and arr_now >= COLLAPSE_ARR_GUARD * arr_trailing:
        # 2026-12-14: the counts come from TFMS departure/arrival messages, so a stale TFMS feed makes it ours.
        return [Signal("departure_collapse", f"collapse:{bucket(now)}", "watch", now, "tfms",
                       {"departures": dep_now, "trailing": round(dep_trailing, 1), "arrivals": arr_now,
                        "arrivals_trailing": round(arr_trailing, 1)})]
    return []


def stdds_failed_signal(sig: dict | None) -> list[Signal]:
    """common.stdds_ismc.failed_facilities_signal output -> Signal."""
    if not sig:
        return []
    return [Signal("stdds_links_failed", f"stdds:{bucket(sig['since'] + 1, 15 * 60)}", "watch",
                   float(sig["since"]), "stdds", {"facilities": sig["facilities"][:30], "count": sig["count"]})]


def tbfm_manual_signal(sig: dict | None) -> list[Signal]:
    """common.tbfm_infra.manual_surge output -> Signal."""
    if not sig:
        return []
    return [Signal("tbfm_manual", f"manual:{bucket(sig['first_at'], 15 * 60)}", "watch", float(sig["first_at"]),
                   "tbfm", {"centres": sig["centres"], "count": sig["count"]})]


def swim_pause_signal(heartbeats: dict[str, float | None], now: float) -> list[Signal]:
    """Every SWIM feed quiet at once (heartbeat older than SWIM_PAUSE_S). The uplink / load part of the gate is applied
    by gate(); this signal carries feed='swim' so a stale-session view of any single feed does not hold it."""
    if not heartbeats:
        return []
    ages = {f: (now - t) if t else None for f, t in heartbeats.items()}
    if all(a is None or a > SWIM_PAUSE_S for a in ages.values()):
        return [Signal("swim_pause", f"pause:{bucket(now)}", "watch", now, "swim",
                       {"feeds": sorted(ages), "oldest_s": max((a or 0) for a in ages.values())})]
    return []


def eram_routine_hours(history: list[dict]) -> dict[str, set[int]]:
    """Per centre, the UTC hours in which an INA / switchover / shutdown was seen on ERAM_WINDOW_MIN_DAYS+ days."""
    days: dict[tuple[str, int], set[str]] = {}
    for h in history:
        t = h.get("at")
        if t is None:
            continue
        u = dt.datetime.fromtimestamp(float(t), dt.timezone.utc)
        days.setdefault((h["facility"], u.hour), set()).add(u.strftime("%Y-%m-%d"))
    out: dict[str, set[int]] = {}
    for (fac, hour), ds in days.items():
        if len(ds) >= ERAM_WINDOW_MIN_DAYS:
            out.setdefault(fac, set()).add(hour)
    return out


def eram_signals(recent: list[dict], history: list[dict], history_span_days: float) -> list[Signal]:
    """ERAM host status (11.3 transitions): INA, a switchover or a planned shutdown outside the centre's learned window.
    recent / history rows: {facility, field, new_state, at}. Before BASELINE_DAYS of history: level None and
    no_baseline=True (shown on the map, never escalates)."""
    routine = eram_routine_hours(history)
    learned = history_span_days >= BASELINE_DAYS
    out = []
    for r in recent:
        want = ERAM_EVENT_FIELDS.get(r.get("field"), False)
        if want is False:
            continue
        st = (r.get("new_state") or "").upper()
        if want is not None and st not in want:
            continue
        if want is None and st in ("", "NONE", "OFF", "NO", "N", "0"):
            continue
        hour = dt.datetime.fromtimestamp(float(r["at"]), dt.timezone.utc).hour
        hours = routine.get(r["facility"], set())
        in_window = any(((hour + d) % 24) in hours for d in (-1, 0, 1))
        if learned and in_window:
            continue
        out.append(Signal("eram_status", f"eram:{r['facility']}:{r['field']}:{st}:{bucket(float(r['at']))}",
                          "watch" if learned else None, float(r["at"]), "fdps",
                          {"centre": r["facility"], "field": r["field"], "state": st,
                           "no_baseline": not learned}))
    return out


# ---------------------------------------------------------------------------------------------- own-feed gate

def gate(signals: list[Signal], feed_health: dict[str, dict], failover_active: bool, load_tier: int) -> list[Signal]:
    """Section 5. feed_health: feed -> {stale: bool, reconnecting: bool}. Marks our_feed in place and returns the list.
      - failover route active or the load guard shedding (tier >= 1): every feed-borne signal is ours (a SWIM pause
        or a collapse seen through our own outage is not the NAS's);
      - a signal whose own feed is stale or reconnecting is ours."""
    for s in signals:
        if s.feed is None:
            continue
        if failover_active or load_tier >= 1:
            s.our_feed = True
        elif s.feed != "swim":
            h = feed_health.get(s.feed) or {}
            if h.get("stale") or h.get("reconnecting"):
                s.our_feed = True
        if s.our_feed:
            s.detail = {**s.detail, "our_feed": True}
    return signals


# ---------------------------------------------------------------------------------------------- breadth

def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def baseline(samples: list[tuple[float, int]], now: float, oldest_sample_at: float | None) -> dict | None:
    """p50/p95/p99/max of the samples over the previous BASELINE_DAYS within +/-1 h of now's UTC hour-of-day.
    None (= 'no baseline yet') until the oldest stored sample is BASELINE_DAYS old."""
    if oldest_sample_at is None or now - oldest_sample_at < BASELINE_DAYS * 86400:
        return None
    tod = now % 86400
    vals = []
    for t, n in samples:
        if not (now - BASELINE_DAYS * 86400 <= t < now - 600):
            continue
        d = abs((t % 86400) - tod)
        if min(d, 86400 - d) <= HOUR_TOLERANCE_S:
            vals.append(float(n))
    if not vals:
        return None
    return {"p50": percentile(vals, .5), "p95": percentile(vals, .95), "p99": percentile(vals, .99),
            "max": max(vals), "n": len(vals)}


def level_for(sites: int, base: dict | None) -> str:
    if sites < MIN_SITES:
        return "normal"
    if base is None:
        return "no_baseline"
    if sites > base["max"]:
        return "extreme"
    if sites > base["p99"]:
        return "high"
    if sites > base["p95"]:
        return "elevated"
    return "normal"


def breadth_escalation(levels: dict[str, tuple[int, str]], now: float) -> dict:
    """levels: kind -> (sites, level). WATCH (pushed) when 2+ kinds are extreme with 3+ sites; 'elevated' (map only)
    when 2+ kinds are high or extreme. Never pushes on an AIRAC night or without a baseline."""
    extreme = sorted(k for k, (n, lv) in levels.items() if lv == "extreme" and n >= MIN_SITES)
    high = sorted(k for k, (n, lv) in levels.items() if lv in ("high", "extreme"))
    airac = airac_night(now)
    if len(extreme) >= 2 and not airac:
        return {"state": "watch", "kinds": extreme, "push": True, "airac": airac}
    if len(high) >= 2:
        return {"state": "elevated", "kinds": high, "push": False, "airac": airac}
    if any(lv == "no_baseline" for _, lv in levels.values()):
        return {"state": "no_baseline", "kinds": [], "push": False, "airac": airac}
    return {"state": "normal", "kinds": [], "push": False, "airac": airac}


def breadth_signal(esc: dict, now: float) -> list[Signal]:
    if not esc.get("push"):
        return []
    return [Signal("breadth", f"breadth:{bucket(now)}", "watch", now, None, {"kinds": esc["kinds"]})]


def place_level(n_window: int, prior_total: int, days: int = BASELINE_DAYS) -> str:
    """Per-place level against the place's own history, smoothed with +1: new / unusual (>= 3x, n >= 2) / raised
    (>= 1.5x) / usual. A centre whose weather link drops every day reads 'usual' for that centre."""
    if n_window <= 0:
        return "usual"
    if prior_total == 0:
        return "new"
    ratio = (n_window + 1) / (prior_total / days + 1)
    if ratio >= 3 and n_window >= 2:
        return "unusual"
    if ratio >= 1.5:
        return "raised"
    return "usual"


# ---------------------------------------------------------------------------------------------- events

def decide(open_event: dict | None, fresh: list[Signal], now: float, last_qualifying_at: float | None) -> dict:
    """What to do this run. fresh = signals new this run (not seen before) that passed the gate.
    Returns {action: none|open|upgrade|close, level, triggers}."""
    qualifying = [s for s in fresh if s.level and not s.our_feed]
    top = max((LEVEL_RANK[s.level] for s in qualifying), default=0)
    level = {1: "watch", 2: "national"}.get(top)
    trig = sorted({s.trigger for s in qualifying})
    if open_event is None:
        return {"action": "open", "level": level, "triggers": trig} if level else {"action": "none"}
    if level and LEVEL_RANK[level] > LEVEL_RANK[open_event["level"]]:
        return {"action": "upgrade", "level": level, "triggers": trig}
    last = max(filter(None, [last_qualifying_at, open_event.get("last_signal_at"), open_event["opened_at"]]))
    if not qualifying and now - last >= EVENT_QUIET_CLOSE_S:
        return {"action": "close", "closed_at": max(now, open_event["opened_at"] + 1)}
    return {"action": "none", "touch": bool(qualifying)}


def summary_sentence(kind_label: str, sites: list[str], base: dict | None, now: float,
                     still_down: list[str] | None = None) -> str:
    """Section 7's one plain sentence, e.g. '20 TBFM interfaces went down in the last 30 min (ZAB, ZAU, ZBW, ZDC +16
    more), more than at any time in the last 28 days at this hour. Still down: ...'."""
    n = len(sites)
    shown = ", ".join(sites[:4]) + (f" +{n - 4} more" if n > 4 else "")
    s = f"{n} {kind_label} in the last 30 min ({shown}) as of {fmt_utc_et(now)}"
    if base is None:
        s += "; no 28-day baseline yet"
    elif n > base["max"]:
        s += ", more than at any time in the last 28 days at this hour"
    elif n > base["p99"]:
        s += ", above the 28-day 99th percentile for this hour"
    s += "."
    if still_down:
        s += f" Still down: {', '.join(still_down[:8])}" + (" and more." if len(still_down) > 8 else ".")
    return s
