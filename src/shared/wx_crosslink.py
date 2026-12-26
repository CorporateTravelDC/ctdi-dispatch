"""shared.wx_crosslink -- the NWS warning store and the ITWS <-> NWS cross-links (operator 2026-12-26).

Topic split:
  * NWS warnings (NWWS-OI, VTEC + polygon) push to "wx-alerts". That topic carries NWS content only
    (plus the pusher's METAR wind changes, unchanged).
  * ITWS (the FAA terminal weather products) push only to "itws-alerts" and "itws-<zone>".
Each push stands alone: it has the full facts of its own source. When the other source has the same storm,
the push adds one line that names it and the topic to read ("see wx-alerts" / "see itws-alerts").

Shared state: two PushDedup files on the state volume that the ingest units share
(/var/lib/corporatetraveldc). NWWS runs in ingest-core and ITWS in ingest-itws, so the link goes through
those files, never through process memory:
  * pusher-nws-warnings-dedup.json   "w:<office>.<phen>.<sig>.<etn>" -> the warning record (polygon,
                                     expiry, airports in the polygon, the highest hazard tags pushed)
  * pusher-itws-alerts-dedup.json    "ep:<airport>:<family>" -> the ITWS episode (itws_parser writes it)
"""
from __future__ import annotations

import logging
import time

from common.push_dedup import PushDedup

log = logging.getLogger("shared.wx_crosslink")

nws_store = PushDedup("nws-warnings", dedup_secs=3600)
itws_store = PushDedup("itws-alerts", dedup_secs=1200)     # the same file itws_parser._itws_dedup uses

ITWS_FAMILIES = ("atis", "gust_front", "storms")
ITWS_FAMILY_LABEL = {"atis": "wind shear / microburst", "gust_front": "gust front", "storms": "storm cells"}
ITWS_IDLE_SECS = 1800             # the same value as itws_parser.ITWS_EPISODE_IDLE_SECS
CELL_MATCH_NM = 10.0              # an ITWS cell this close to a warning polygon edge counts as the same storm

_coords_cache: dict[str, tuple[float, float] | None] = {}
_coords_at = 0.0


def airport_coords(codes) -> dict[str, tuple[float, float]]:
    """{ICAO: (lat, lon)} from the CIFP reference table, cached for 1 h. A code that does not resolve is absent."""
    global _coords_at
    now = time.time()
    if now - _coords_at > 3600:
        _coords_cache.clear()
        _coords_at = now
    want = [c for c in {(c or "").upper() for c in codes} if c and c not in _coords_cache]
    if want:
        try:
            from common import db
            got = db.get_airport_coords(want)
        except Exception as e:   # noqa: BLE001 -- a missing reference table means no link, never a crash
            log.debug("airport_coords: %s", e)
            got = {}
        for c in want:
            _coords_cache[c] = got.get(c)
    return {c: _coords_cache[c] for c in {(c or "").upper() for c in codes} if _coords_cache.get(c)}


def point_in_polygon(lat: float, lon: float, poly: list[list[float]]) -> bool:
    """Ray cast. poly is [[lat, lon], ...] (open or closed ring)."""
    inside = False
    n = len(poly)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        yi, xi = poly[i]
        yj, xj = poly[j]
        if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi:
            inside = not inside
        j = i
    return inside


def _nm_to_polygon(lat: float, lon: float, poly: list[list[float]]) -> float:
    """Rough distance (nm) from a point to the nearest polygon vertex. Good enough for a 10 nm match."""
    import math
    best = float("inf")
    for plat, plon in poly:
        dlat = (plat - lat) * 60.0
        dlon = (plon - lon) * 60.0 * math.cos(math.radians((plat + lat) / 2))
        best = min(best, math.hypot(dlat, dlon))
    return best


# ── NWS side ─────────────────────────────────────────────────────────────────

def active_warnings(now: float | None = None) -> list[dict]:
    now = now or time.time()
    out = []
    for k, rec in nws_store.all_raw().items():
        if k.startswith("w:") and not rec.get("ended") and (rec.get("expires") or 0) > now:
            out.append(rec)
    return out


def warnings_at(lat: float, lon: float, now: float | None = None, near_nm: float = 0.0) -> list[dict]:
    """Active NWS warnings whose polygon holds the point (or, with near_nm, comes that close to it)."""
    hits = []
    for rec in active_warnings(now):
        poly = rec.get("polygon") or []
        if point_in_polygon(lat, lon, poly) or (near_nm and _nm_to_polygon(lat, lon, poly) <= near_nm):
            hits.append(rec)
    return hits


def nws_line_for_itws(airport: str, cell: tuple[float, float] | None = None, now: float | None = None) -> str:
    """The cross-link line for an ITWS push: the NWS warnings that cover the airport or the ITWS cell."""
    hits: dict[str, dict] = {}
    pt = airport_coords([airport]).get(airport.upper())
    if pt:
        for r in warnings_at(pt[0], pt[1], now):
            hits[r["key"]] = r
    if cell:
        for r in warnings_at(cell[0], cell[1], now, near_nm=CELL_MATCH_NM):
            hits[r["key"]] = r
    if not hits:
        return ""
    parts = [f"{r['event']} {r['office']} #{r['etn']} until {_hhmmz(r['expires'])}" for r in
             sorted(hits.values(), key=lambda r: r["expires"])]
    return "NWS: " + "; ".join(parts) + " (see wx-alerts)"


# ── ITWS side ────────────────────────────────────────────────────────────────

def itws_active(airports, now: float | None = None) -> dict[str, list[str]]:
    """{airport: [family label, ...]} for the ITWS episodes that are open now at these airports."""
    now = now or time.time()
    out: dict[str, list[str]] = {}
    for apt in airports:
        for fam in ITWS_FAMILIES:
            ep = itws_store.get_raw(f"ep:{apt}:{fam}")
            if (ep.get("open") and ep.get("off_since") is None
                    and now - (ep.get("last_seen") or 0) < ITWS_IDLE_SECS):
                out.setdefault(apt, []).append(ITWS_FAMILY_LABEL[fam])
    return out


def itws_line_for_nws(airports, now: float | None = None) -> str:
    act = itws_active(airports, now)
    if not act:
        return ""
    return "ITWS: " + "; ".join(f"{a} {', '.join(f)}" for a, f in sorted(act.items())) + " (see itws-alerts)"


def _hhmmz(ts: float) -> str:
    return time.strftime("%H:%MZ", time.gmtime(ts))
