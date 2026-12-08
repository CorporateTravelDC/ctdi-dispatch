"""common/ask_intents.py -- the runner's Ask bar: intent routing, flight facts and the
history redaction (Ask rebuild P1 + P2 + P4, 2026-11-29).

Pure functions only (no I/O): src/runner/main.py fetches, this module decides what
to fetch and turns the answers into plain fact lines. It lives in common/ because the
runner image copies src/common/ and only main.py from src/runner/.

  route(message)          -> Route: the topics to fetch, the flight (ICAO callsign) if
                             one is named, and whether ETA / gate / a watch was asked for
  flight_facts(...)       -> fact lines from the FDPS plan, the SWIM last leg, the gate
                             assignments and (only when asked) the watch ETA. Never a
                             tail or hex; a withheld flight reads exactly like a miss.
  watch_proposal(...)     -> the watch-add the drawer offers for confirmation (P4)
  redact_for_history(...) -> the stored form of a user message (flight ids -> [flight])

Glossary rules held here: times in UTC with ET beside them; a tail comes from SWIM only
and Ask never shows one (nor a hex); ETA only in answer to a request; OOOI only from
SWIM (the FDPS status is reported as FDPS's).
"""
from __future__ import annotations

import datetime
import re
from dataclasses import dataclass, field
from typing import Any

from common.airline_codes import ICAO_TO_IATA, IATA_TO_ICAO, NAME_TO_ICAO, to_icao_callsign

# The eight dispatch topics and the dispatch-web path each one reads.
TOPIC_PATHS: dict[str, str] = {
    "cps":     "api/v1/cps",
    "weather": "api/v1/weather",
    "tfr":     "api/v1/tfr",
    "feeds":   "api/v1/feeds",
    "alerts":  "api/v1/alerts",
    "notam":   "api/v1/notams",
    "amtrak":  "api/v1/amtrak",
    "brief":   "api/v1/brief",
}

TOPIC_RX: dict[str, re.Pattern] = {
    "cps":     re.compile(r'\b(cps|go[\s\-]?no[\s\-]?go|hems)\b', re.I),
    "weather": re.compile(r'\b(weather|metar|wind|ceiling|vis|wx)\b', re.I),
    "tfr":     re.compile(r'\b(tfrs?|flight[\s\-]?restrict\w*|potus|marine[\s\-]?one|vip[\s\-]?air)\b', re.I),
    "amtrak":  re.compile(r'\b(amtrak|trains?|was\b|union[\s\-]?sta\w*)\b', re.I),
    "notam":   re.compile(r'\bnotams?\b', re.I),
    "alerts":  re.compile(r'\b(alerts?|warnings?|advisor\w*|nws)\b', re.I),
    "feeds":   re.compile(r'\b(feeds?|health|nominal|degrad\w*|errors?)\b', re.I),
    # 2026-12-08 (operator): "status" alone never pulls the brief; only the brief itself, the sitrep or situation,
    # the sight picture, or a status that names that picture ("overall status", "ops status", "status of the board").
    "brief":   re.compile(r'\b(brief\w*|sitrep|situation\w*|(?:sight|site|common\s+operating)\s+picture'
                          r'|(?:overall|ops|operations|operational|board|daily)\s+status'
                          r'|status\s+(?:of|on)\s+(?:the\s+)?(?:ops|operations|board|day|picture))\b', re.I),
}

# 2026-12-08 (operator): "What's the status of the airspace today / in the Northeast?" is a sight-picture
# question: the brief plus the data it is built from (weather, TFRs, NOTAMs), so the answer can name what is
# happening where. The region words stay in the question for the model to narrow on.
_AIRSPACE_RX = re.compile(r'\b(air\s?space|nas|national\s+airspace|ground\s+stops?|ground\s+delay\w*'
                          r'|airport\s+delays?|flow\s+program\w*|atcscc)\b', re.I)
_AIRSPACE_TOPICS = ("brief", "weather", "tfr", "notam")

_ETA_RX = re.compile(r'\b(eta|arriv\w*|land\w*|when\s+(?:does|will|is)\b.*\b(?:get|in|due))\b', re.I)
_GATE_RX = re.compile(r'\b(gate|terminal|bag\w*|belt|carousel)\b', re.I)
_WATCH_RX = re.compile(r'\b(watch|track|follow|monitor)\b', re.I)
# "UA 1234", "UA1234", "UAL1234", "B6 123": a known carrier, then 1-4 digits and an optional
# letter. Only the carriers common.airline_codes knows count -- "RWY 19" or "FL 350" never do.
_FLIGHT_RX = re.compile(r'\b([A-Z][A-Z0-9]|[0-9][A-Z]|[A-Z]{3})\s?(\d{1,4}[A-Z]?)\b', re.I)
# 2026-12-08: "United 2163", "Delta flight 405", "american airlines #12": a carrier NAME from the same table,
# an optional "flight"/"#", then the number. Names are tried longest first.
_NAME_FLIGHT_RX = re.compile(
    r'\b(' + '|'.join(re.escape(n).replace(r'\ ', r'\s+') for n in sorted(NAME_TO_ICAO, key=len, reverse=True))
    + r')\s*(?:flight|flt)?\s*#?\s*(\d{1,4})\b', re.I)

# Ask's own routing words: a topic word that only describes the flight ("status of UA12")
# must not pull the daily brief or the feed table into a flight answer.
_FLIGHT_SOFT_TOPICS = {"brief", "feeds"}


@dataclass
class Route:
    topics: list[str] = field(default_factory=list)
    flight: str | None = None          # ICAO callsign, e.g. UAL1234
    flight_text: str | None = None     # as typed, e.g. "UA 1234"
    eta: bool = False
    gate: bool = False
    watch: bool = False

    @property
    def general(self) -> bool:
        return not self.topics and not self.flight

    def as_meta(self) -> dict[str, Any]:
        intents = list(self.topics)
        if self.flight:
            intents.append("flight")
            if self.watch:
                intents.append("watch")
        return {"intents": intents or ["general"], "eta": self.eta, "gate": self.gate}


def find_flight(message: str) -> tuple[str, str] | None:
    """(ICAO callsign, the text as typed) for the first known-carrier flight number: a code
    (UA 1234, UAL1234) first, else a carrier name (United 1234, Delta flight 405)."""
    for m in _FLIGHT_RX.finditer(message or ""):
        prefix, num = m.group(1).upper(), m.group(2).upper()
        if prefix not in IATA_TO_ICAO and prefix not in ICAO_TO_IATA:
            continue
        cs = to_icao_callsign(f"{prefix}{num}")
        if cs:
            return cs, m.group(0)
    m = _NAME_FLIGHT_RX.search(message or "")
    if m:
        icao = NAME_TO_ICAO[re.sub(r'\s+', ' ', m.group(1).lower())]
        cs = to_icao_callsign(f"{icao}{m.group(2)}")
        if cs:
            return cs, m.group(0)
    return None


def route(message: str) -> Route:
    text = message or ""
    r = Route()
    hit = find_flight(text)
    if hit:
        r.flight, r.flight_text = hit
        # match the topics on the rest of the message, not on the flight number itself
        text = text.replace(r.flight_text, " ")
        r.eta = bool(_ETA_RX.search(text))
        r.gate = bool(_GATE_RX.search(text))
        r.watch = bool(_WATCH_RX.search(text))
    r.topics = [t for t, rx in TOPIC_RX.items() if rx.search(text)]
    if not r.flight and _AIRSPACE_RX.search(text):
        r.topics += [t for t in _AIRSPACE_TOPICS if t not in r.topics]
    if r.flight:
        r.topics = [t for t in r.topics if t not in _FLIGHT_SOFT_TOPICS]
    return r


def redact_for_history(message: str) -> str:
    """The stored form of a user message: every flight number becomes [flight], so the
    shared history never keeps which flight someone asked about (operator 2026-11-03:
    withheld identifiers are redacted before storage either way)."""
    out = message or ""
    while True:
        hit = find_flight(out)
        if not hit:
            return out
        out = out.replace(hit[1], "[flight]")


# ── times ────────────────────────────────────────────────────────────────────

def _epoch(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        s = str(v).strip().replace("Z", "+00:00")
        dt = datetime.datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None


def utc_et(v: Any) -> str:
    """'21:49Z (16:49 ET)', the glossary rule: UTC with ET beside it. '' when unparseable."""
    e = _epoch(v)
    if e is None:
        return ""
    from zoneinfo import ZoneInfo
    dt = datetime.datetime.fromtimestamp(e, datetime.timezone.utc)
    return f"{dt:%H:%MZ} ({dt.astimezone(ZoneInfo('America/New_York')):%H:%M} ET)"


def _age(v: Any, now: float) -> str:
    e = _epoch(v)
    if e is None:
        return ""
    m = max(0, int((now - e) // 60))
    return f"{m} min ago" if m < 120 else f"{m // 60} h ago"


# ── flight facts (P2) ────────────────────────────────────────────────────────

NOT_AVAILABLE = "No aircraft available"


def _watch_entry(watchlist: dict | None, callsign: str) -> dict | None:
    if not isinstance(watchlist, dict):
        return None
    for e in watchlist.get("entries") or []:
        if not isinstance(e, dict) or (e.get("entry_type") or "flight") != "flight":
            continue
        ident = (e.get("identifier") or "").strip().upper()
        if ident and (ident == callsign or to_icao_callsign(ident) == callsign):
            return e
    return None


def flight_facts(callsign: str, plan: dict | None, leg: dict | None, assignments: dict | None,
                 watchlist: dict | None, *, want_eta: bool, now: float) -> tuple[list[str], dict]:
    """(fact lines, what is known) for one flight. Inputs are dispatch-web's own answers
    (each already screened there for the caller's withheld pass); None = no answer. No line
    ever carries a tail or a hex. With nothing on file, the one line is NOT_AVAILABLE --
    the same words whether the flight is unknown, not yet filed or withheld."""
    lines: list[str] = []
    known: dict[str, Any] = {"callsign": callsign}
    # 2026-12-03 (Ask P3): the same answer as labelled rows for the drawer's flight card. Built from exactly
    # what the lines say, so it can never carry more (no tail, no hex, no time the lines would not show).
    rows: list[dict[str, Any]] = []

    def row(label: str, value: Any, source: str = "", status: str = "") -> None:
        if value in (None, ""):
            return
        r = {"label": label, "value": str(value)}
        if source:
            r["source"] = source
        if status:
            r["status"] = status
        rows.append(r)

    if isinstance(plan, dict) and plan.get("origin"):
        known.update(origin=plan.get("origin"), destination=plan.get("destination"),
                     departure=plan.get("departure_time"))
        bits = [f"{plan.get('origin')} to {plan.get('destination') or '?'}"]
        if plan.get("aircraft_type"):
            bits.append(f"type {plan['aircraft_type']}")
        status = plan.get("status")
        if status:
            bits.append(f"FDPS status {status}")
        # an arrival time is an ETA: only in answer to a request for one (glossary rule)
        dep = utc_et(plan.get("departure_time"))
        arr = utc_et(plan.get("arrival_time")) if want_eta else ""
        if dep:
            bits.append(f"departure {dep}")
        if arr:
            bits.append(f"FDPS arrival {arr}")
        if plan.get("occurrence_date"):
            bits.append(f"leg of {plan['occurrence_date']}")
        lines.append(f"{callsign} flight plan (FDPS): " + ", ".join(bits))
        row("Route", f"{plan.get('origin')} → {plan.get('destination') or '?'}", "FDPS")
        row("Type", plan.get("aircraft_type"), "FDPS")
        row("Status", status, "FDPS")
        row("Departure", dep, "FDPS")
        row("Arrival (FDPS)", arr, "FDPS")
        row("Leg of", plan.get("occurrence_date"), "FDPS")
        if plan.get("current_occurrence") is False:
            lines.append(f"  only an earlier leg is on file; no plan yet for today's {callsign}")
            row("Note", f"only an earlier leg is on file; no plan yet for today's {callsign}")

    if isinstance(leg, dict) and (leg.get("lat") is not None or leg.get("updated_at")):
        bits = []
        if leg.get("altitude_ft") is not None:
            bits.append(f"{int(leg['altitude_ft']):,} ft")
        if leg.get("ground_speed_kt") is not None:
            bits.append(f"{int(leg['ground_speed_kt'])} kt")
        if leg.get("origin") or leg.get("destination"):
            bits.append(f"{leg.get('origin') or '?'} to {leg.get('destination') or '?'}")
            known.setdefault("origin", leg.get("origin"))
            known.setdefault("destination", leg.get("destination"))
        when = utc_et(leg.get("updated_at"))
        if when:
            bits.append(f"seen {when}, {_age(leg.get('updated_at'), now)}")
        src = (leg.get("source") or "SWIM").upper()
        lines.append(f"{callsign} last position ({src}): " + (", ".join(bits) or "on file"))
        row("Last position", ", ".join(bits) or "on file", src)

    if isinstance(assignments, dict):
        fields = assignments.get("fields") or {}
        shown = []
        for key, label in (("departure_gate", "departure gate"), ("arrival_terminal", "arrival terminal"),
                           ("arrival_gate", "arrival gate"), ("arrival_baggage", "baggage belt")):
            f = fields.get(key) if isinstance(fields, dict) else None
            if not isinstance(f, dict) or f.get("status") in (None, "unknown") or f.get("value") in (None, ""):
                continue
            shown.append(f"{label} {f['value']} ({f.get('status')}, {f.get('source') or 'source ?'})")
            row(label[:1].upper() + label[1:], f["value"], f.get("source") or "", f.get("status") or "")
        if shown:
            lines.append(f"{callsign} assignments: " + "; ".join(shown))
        if assignments.get("note") and "several legs" in assignments["note"]:
            lines.append(f"  {assignments['note']}")

    entry = _watch_entry(watchlist, callsign)
    known["watched"] = entry is not None and not entry.get("availability")
    if entry and entry.get("availability"):
        # a watch the caller may not see: report nothing about it, not even that it exists
        entry = None
        known["watched"] = False
    if want_eta:
        eta = (entry or {}).get("eta") if entry else None
        if isinstance(eta, dict) and (eta.get("label") or eta.get("eta_utc")):
            point = eta.get("point") or eta.get("refers_to") or ""
            fix = f" at {eta['fix']}" if eta.get("fix") else ""
            what = "fix time" if eta.get("fix") else "ETA"
            lines.append(f"{callsign} watch {what}{fix}: {eta.get('label') or utc_et(eta.get('eta_utc'))} "
                         f"({eta.get('source') or 'SWIM'}{(', ' + point) if point else ''})")
            row(f"Watch {what}{fix}", f"{eta.get('label') or utc_et(eta.get('eta_utc'))}"
                f"{(' (' + point + ')') if point else ''}", eta.get("source") or "SWIM")
        elif lines:
            lines.append(f"{callsign} ETA: none from SWIM" + ("" if entry else " (not on the watchlist)"))
            row("ETA", "none from SWIM" + ("" if entry else " (not on the watchlist)"), "SWIM")

    if not lines:
        return [f"{callsign}: {NOT_AVAILABLE}"], {"callsign": callsign, "available": False,
                                                  "card": flight_card(callsign, False, [])}
    known["available"] = True
    known["card"] = flight_card(callsign, True, rows)
    return lines, known


def flight_card(callsign: str, available: bool, rows: list[dict]) -> dict[str, Any]:
    """Ask P3 (2026-12-03): the "card" event for one flight. An unavailable flight is the one
    NOT_AVAILABLE line, the same for unknown, not yet filed and withheld."""
    return {"kind": "flight", "title": callsign, "available": available,
            "rows": rows if available else [], "empty": "" if available else NOT_AVAILABLE}


def watch_proposal(known: dict) -> dict | None:
    """The watch add (P4) the drawer offers for confirmation, or None. Offered only for an
    available flight not already watched, with its route; the runner proposes, the browser
    confirms with the operator's own admin token, and dispatch-web enforces
    watchlist.flight.add. The runner never holds or forwards an admin token."""
    if not known.get("available") or known.get("watched"):
        return None
    if not (known.get("origin") and known.get("destination")):
        return None
    p = {"action": "watch.flight.add", "identifier": known["callsign"],
         "origin": known["origin"], "destination": known["destination"]}
    dep = _epoch(known.get("departure"))
    if dep is not None:
        p["scheduled_departure"] = datetime.datetime.fromtimestamp(dep, datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    return p
