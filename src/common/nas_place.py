"""common/nas_place.py -- infra_locate: where a NAS infrastructure item is drawn (spec v4 section 8; 2026-12-13).
Pure logic: the reference data comes from common.nasr.load_reference(); nothing here reads a store.

Rules (section 8):
  STDDS RVR / TDLS / ASDE-X / ASSC links ("<site>_<SYS>")  -> the airport (a 4-letter K code also tried without
                                                              its K, the NASR id)
  STDDS STARS links ("<tracon>_STARS")                     -> the TRACON, drawn as the convex hull of the airports
                                                              whose approach provider it is; else the airport
  TBFM interface "STAR:<facility>"                         -> that facility (TRACON hull, else airport)
  any other TBFM interface                                 -> the centre's boundary
  equipment restrictions                                   -> the airports named; "ALL" (or none) -> the issuing
                                                              facility
  ERAM status, FDPS and centre heartbeat                   -> the centre's boundary
Anything that cannot be placed returns None and the caller lists it under `unplaced` -- never dropped.
Severity: down red, degraded amber, info grey.
"""
from __future__ import annotations

DOWN_STATES = frozenset({"FAILED", "UNAVAILABLE", "OFFLINE", "DN", "DOWN", "INA", "VANISHED"})
DEGRADED_STATES = frozenset({"DEGRADED", "STANDBY", "PARTIAL", "FROZEN"})
AIRPORT_SYSTEMS = frozenset({"RVR", "TDLS", "ASDEX", "ASDE-X", "ASSC", "ASDE"})
CENTRE_SOURCES = frozenset({"eram_status", "artcc_status", "centre_heartbeat", "fdps"})


def severity(state: str | None) -> str:
    s = (state or "").upper()
    if s in DOWN_STATES:
        return "red"
    if s in DEGRADED_STATES:
        return "amber"
    return "grey"


def convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Monotone-chain hull of (lat, lon) points, counter-clockwise, no repeated closing point."""
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _airport(ref: dict, code: str | None) -> dict | None:
    if not code:
        return None
    c = code.strip().upper()
    a = ref.get("airports", {}).get(c)
    if a is None and len(c) == 4 and c.startswith("K"):
        a = ref.get("airports", {}).get(c[1:])
    return a


def place_airport(ref: dict, code: str | None) -> dict | None:
    a = _airport(ref, code)
    if not a or a.get("lat") is None:
        return None
    return {"kind": "airport", "id": a["nasr_id"], "name": a.get("name"),
            "geometry": {"type": "Point", "coordinates": [a["lon"], a["lat"]]}}


def place_tracon(ref: dict, code: str | None) -> dict | None:
    """The TRACON hull when NASR names it as an approach provider (one airport -> a point at it), else the airport."""
    c = (code or "").strip().upper()
    members = ref.get("tracons", {}).get(c) or []
    pts = [(m["lat"], m["lon"]) for m in members if m.get("lat") is not None]
    if pts:
        hull = convex_hull(pts)
        if len(hull) >= 3:
            ring = [[lon, lat] for lat, lon in hull] + [[hull[0][1], hull[0][0]]]
            geom = {"type": "Polygon", "coordinates": [ring]}
        else:
            geom = {"type": "Point", "coordinates": [pts[0][1], pts[0][0]]}
        return {"kind": "tracon", "id": c, "name": None, "geometry": geom, "airports": len(pts)}
    return place_airport(ref, c)


def place_centre(ref: dict, code: str | None) -> dict | None:
    c = (code or "").strip().upper()
    ring = ref.get("boundaries", {}).get(c)
    if not ring or len(ring) < 3:
        return None
    coords = [[lon, lat] for lat, lon in ring]
    if coords[0] != coords[-1]:
        coords.append(coords[0])
    return {"kind": "centre", "id": c, "name": None, "geometry": {"type": "Polygon", "coordinates": [coords]}}


def infra_locate(item: dict, ref: dict) -> list[dict]:
    """Places for one item {source, facility, system, airports?}. [] = unplaceable (the caller lists it)."""
    src = (item.get("source") or "").lower()
    fac = (item.get("facility") or "").strip().upper()
    sysname = (item.get("system") or "").strip().upper()
    if src in ("stdds_link", "stdds_ls"):
        site, _, kind = sysname.rpartition("_")
        site = site or fac
        if kind == "STARS":
            p = place_tracon(ref, site)
        elif kind in AIRPORT_SYSTEMS:
            p = place_airport(ref, site)
        else:
            p = place_airport(ref, site) or place_tracon(ref, fac)
        return [p] if p else []
    if src == "tbfm_iface":
        ift, _, ifn = sysname.partition(":")
        if ift == "STAR" and ifn:
            p = place_tracon(ref, ifn)
            return [p] if p else []
        p = place_centre(ref, fac)
        return [p] if p else []
    if src in ("tfms_restriction", "eq"):
        named = [a for a in (item.get("airports") or []) if a and a.strip().upper() != "ALL"]
        places = [p for p in (place_airport(ref, a) for a in named) if p]
        if places:
            return places
        p = place_centre(ref, fac) or place_tracon(ref, fac)
        return [p] if p else []
    if src in CENTRE_SOURCES:
        p = place_centre(ref, fac)
        return [p] if p else []
    return []
