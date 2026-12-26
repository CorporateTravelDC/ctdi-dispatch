"""ingest.nws_warnings -- NWS storm-based warnings (VTEC + polygon) pushed to wx-alerts (operator 2026-12-26).

NWWS-OI carries each warning as text. A storm-based warning segment has:
  * a VTEC line   /O.NEW.KXXX.SV.W.0123.261226T2100Z-261226T2145Z/   (office, phenomenon, significance, ETN)
  * a polygon     LAT...LON 3891 7710 3885 7690 ...                    (hundredths of a degree, west positive)
  * a storm line  TIME...MOT...LOC 2105Z 270DEG 35KT 3890 7705          (the cell: where it is, where it moves)
  * hazard tags   HAIL...1.00IN  WIND...60MPH  TORNADO...OBSERVED  ... DAMAGE THREAT...DESTRUCTIVE
The VTEC event key (office.phen.sig.etn) is one storm warning from issue to end: every follow-up statement
(CON, EXT, EXA, EXB, CAN, EXP) carries the same key. So one warning pushes once, and again only when it
escalates: a priority airport newly inside the polygon, a bigger hail or wind tag, a tornado tag that goes
from possible to radar indicated to observed, or a higher damage threat. A tornado warning that replaces a
severe thunderstorm warning has its own key, so it always pushes.

Scope (nationwide, 2026-12-24 tiers): a warning pushes only when its polygon holds a tier 1-3 airport
(common.airport_priority). Any WFO can issue it; the regional nws_alerts store stays as it was.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timezone

from shared import wx_crosslink as xl

log = logging.getLogger("ingest.nws_warnings")

# phenomenon.significance -> (event name, push priority). Only storm-based warnings carry a polygon.
PUSH_WARNINGS: dict[tuple[str, str], tuple[str, int]] = {
    ("TO", "W"): ("Tornado Warning", 5),
    ("EW", "W"): ("Extreme Wind Warning", 5),
    ("SV", "W"): ("Severe Thunderstorm Warning", 4),
    ("FF", "W"): ("Flash Flood Warning", 4),
    ("SQ", "W"): ("Snow Squall Warning", 4),
    ("DS", "W"): ("Dust Storm Warning", 4),
    ("MA", "W"): ("Special Marine Warning", 3),
}

_VTEC_FULL = re.compile(
    r"/[OTEX]\.(?P<action>[A-Z]{3})\.(?P<office>K?[A-Z]{3,4})\.(?P<phen>[A-Z]{2})\.(?P<sig>[A-Z])\."
    r"(?P<etn>\d{4})\.(?P<start>\d{6}T\d{4}Z)-(?P<end>\d{6}T\d{4}Z)/")
_LATLON = re.compile(r"LAT\.\.\.LON((?:\s+\d{4,5}\s+\d{4,5})+)")
_MOTLOC = re.compile(r"TIME\.\.\.MOT\.\.\.LOC\s+(?P<t>\d{4})Z\s+(?P<dir>\d{3})DEG\s+(?P<kt>\d+)KT"
                     r"(?P<pts>(?:\s+\d{4,5}\s+\d{4,5})+)")
_HAIL = re.compile(r"(?:MAX HAIL SIZE|HAIL)\.\.\.[<>]?(?P<v>\d+(?:\.\d+)?)\s?IN")
_WIND = re.compile(r"(?:MAX WIND GUST|WIND)\.\.\.(?P<v>\d+)\s?MPH")
_TORNADO = re.compile(r"(?:^|\n)\s*TORNADO\.\.\.(?P<v>POSSIBLE|RADAR INDICATED|OBSERVED)")
_THREAT = re.compile(r"(?P<kind>TORNADO|THUNDERSTORM|FLASH FLOOD) DAMAGE THREAT\.\.\.(?P<v>CONSIDERABLE|DESTRUCTIVE|CATASTROPHIC)")
_TORNADO_RANK = {"": 0, "POSSIBLE": 1, "RADAR INDICATED": 2, "OBSERVED": 3}
_THREAT_RANK = {"": 0, "CONSIDERABLE": 1, "DESTRUCTIVE": 2, "CATASTROPHIC": 3}
_END_ACTIONS = ("CAN", "EXP", "UPG")


def _pairs(text: str) -> list[list[float]]:
    nums = text.split()
    out = []
    for i in range(0, len(nums) - 1, 2):
        lat = int(nums[i]) / 100.0
        lon = -int(nums[i + 1]) / 100.0          # west positive in the product
        out.append([lat, lon])
    return out


def _vtec_ts(s: str) -> float | None:
    if s.startswith("000000"):
        return None
    try:
        return datetime.strptime(s, "%y%m%dT%H%MZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def parse_segments(body: str) -> list[dict]:
    """One dict for each storm-based warning segment in a product. Pure: no I/O."""
    out = []
    for seg in body.split("$$"):
        poly_m = _LATLON.search(seg)
        for v in _VTEC_FULL.finditer(seg):
            key = (v.group("phen"), v.group("sig"))
            if key not in PUSH_WARNINGS:
                continue
            office = v.group("office")
            office = office[1:] if len(office) == 4 and office.startswith("K") else office
            mot = _MOTLOC.search(seg)
            hail = _HAIL.search(seg)
            wind = _WIND.search(seg)
            tor = _TORNADO.search(seg)
            threat = max((_THREAT_RANK[t.group("v")] for t in _THREAT.finditer(seg)), default=0)
            cell = None
            if mot:
                pts = _pairs(mot.group("pts"))
                cell = {"at": pts[0] if pts else None, "dir": int(mot.group("dir")), "kt": int(mot.group("kt")),
                        "time": mot.group("t") + "Z"}
            out.append({
                "key": f"{office}.{key[0]}.{key[1]}.{v.group('etn')}",
                "action": v.group("action"), "office": office, "phen": key[0], "sig": key[1],
                "etn": v.group("etn"), "event": PUSH_WARNINGS[key][0], "priority": PUSH_WARNINGS[key][1],
                "expires": _vtec_ts(v.group("end")),
                "polygon": _pairs(poly_m.group(1)) if poly_m else [],
                "cell": cell,
                "hail_in": float(hail.group("v")) if hail else 0.0,
                "wind_mph": int(wind.group("v")) if wind else 0,
                "tornado": tor.group("v") if tor else "",
                "threat": threat,
            })
    return out


def decide(prev: dict, seg: dict, airports_in: list[str], now: float) -> tuple[bool, dict, str]:
    """Pure: (push, new record, reason) for one segment against the stored record of its event key."""
    if seg["action"] in _END_ACTIONS:
        if prev and not prev.get("ended"):
            return False, {**prev, "ended": now}, "ended"
        return False, prev, ""
    rec = {**prev, **{k: seg[k] for k in ("key", "office", "phen", "sig", "etn", "event", "priority", "cell")}}
    rec["expires"] = seg["expires"] or prev.get("expires") or now + 3600
    rec["polygon"] = seg["polygon"] or prev.get("polygon") or []
    seen = set(prev.get("airports_pushed") or [])
    rec["airports_in"] = airports_in
    if not airports_in:
        rec.setdefault("airports_pushed", sorted(seen))
        return False, rec, ""
    reasons = []
    if not prev.get("pushed_at"):
        reasons.append("new warning")
    else:
        new_apts = sorted(set(airports_in) - seen)
        if new_apts:
            reasons.append("now covers " + ", ".join(new_apts))
        if seg["hail_in"] > (prev.get("hail_in") or 0):
            reasons.append(f"hail {prev.get('hail_in') or 0:g} -> {seg['hail_in']:g} in")
        if seg["wind_mph"] > (prev.get("wind_mph") or 0):
            reasons.append(f"wind {prev.get('wind_mph') or 0} -> {seg['wind_mph']} mph")
        if _TORNADO_RANK[seg["tornado"]] > _TORNADO_RANK.get(prev.get("tornado") or "", 0):
            reasons.append(f"tornado {seg['tornado'].lower()}")
        if seg["threat"] > (prev.get("threat") or 0):
            reasons.append("damage threat up")
    for k in ("hail_in", "wind_mph", "threat"):
        rec[k] = max(seg[k], prev.get(k) or 0)
    if _TORNADO_RANK[seg["tornado"]] >= _TORNADO_RANK.get(prev.get("tornado") or "", 0):
        rec["tornado"] = seg["tornado"]
    if not reasons:
        return False, rec, ""
    rec["airports_pushed"] = sorted(seen | set(airports_in))
    rec["pushed_at"] = now
    return True, rec, "; ".join(reasons)


def _priority_airports_in(polygon: list[list[float]]) -> list[str]:
    if not polygon:
        return []
    try:
        from common import airport_priority as ap
        codes = sorted({ap.icao(c) for c in ap.priority_codes()} | {ap.icao(c) for c in ap.watched()[0]})
    except Exception as e:   # noqa: BLE001
        log.debug("priority airports unavailable: %s", e)
        return []
    coords = xl.airport_coords(codes)
    return sorted(c for c, (lat, lon) in coords.items() if xl.point_in_polygon(lat, lon, polygon))


def _when(ts: float) -> str:
    from zoneinfo import ZoneInfo
    d = datetime.fromtimestamp(ts, tz=timezone.utc)
    return f"{d:%H:%MZ} ({d.astimezone(ZoneInfo('America/New_York')):%H:%M ET})"


def message(rec: dict, reason: str, now: float) -> tuple[str, str, str]:
    title = f"NWS {rec['event']} — {', '.join(rec['airports_in'])}"
    lines = [f"{rec['event']} {rec['office']} #{rec['etn']} until {_when(rec['expires'])} ({reason})",
             "Airports inside: " + ", ".join(rec["airports_in"])]
    tags = []
    if rec.get("tornado"):
        tags.append(f"tornado {rec['tornado'].lower()}")
    if rec.get("hail_in"):
        tags.append(f"hail {rec['hail_in']:g} in")
    if rec.get("wind_mph"):
        tags.append(f"wind {rec['wind_mph']} mph")
    if rec.get("threat"):
        tags.append("damage threat " + {1: "considerable", 2: "destructive", 3: "catastrophic"}[rec["threat"]])
    if tags:
        lines.append("Hazards: " + ", ".join(tags))
    cell = rec.get("cell") or {}
    if cell.get("at"):
        lines.append(f"Storm at {cell['at'][0]:.2f},{cell['at'][1]:.2f} at {cell['time']}, "
                     f"from {cell['dir']:03d} deg at {cell['kt']} kt")
    link = xl.itws_line_for_nws(rec["airports_in"], now)
    if link:
        lines.append(link)
    detail = "\n".join(lines)
    dispatch = f"{rec['event']}: {', '.join(rec['airports_in'])} until {_when(rec['expires'])}"
    return title, detail, dispatch


def handle_product(body: str, now: float | None = None) -> int:
    """Store every storm-based warning segment and push the ones that escalate. Returns pushes sent."""
    now = now or time.time()
    sent = 0
    for seg in parse_segments(body or ""):
        slot = f"w:{seg['key']}"
        prev = xl.nws_store.get_raw(slot)
        apts = _priority_airports_in(seg["polygon"] or prev.get("polygon") or [])
        push, rec, reason = decide(prev, seg, apts, now)
        if rec and rec != prev:
            xl.nws_store.set_raw(slot, rec)        # before the push: a failed push never repeats each statement
        if not push:
            continue
        title, detail, dispatch = message(rec, reason, now)
        try:
            from shared.watchlist import _fire_ntfy_dual
            _fire_ntfy_dual("wx-alerts", title, detail, dispatch, priority=rec["priority"])
            sent += 1
        except Exception as e:   # noqa: BLE001
            log.error("nws warning push failed for %s: %s", seg["key"], e)
    return sent
