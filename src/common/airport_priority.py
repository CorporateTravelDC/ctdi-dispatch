"""common.airport_priority -- one priority tier per airport, on top of nationwide awareness (operator 2026-12-24).

Standing rule: every parser and alert sees the whole NAS; a tier only decides how loud a notice is.
  dc_metro     tier 1, high      the DC Metro airports (DC_METRO)
  learned      tier 2, high      airports the system has learned are ours: origins and destinations in our own watch
                                 history (from the stamped file), plus every airport on an active watch (passed in)
  top_into_dc  tier 3, elevated  the top 30 origins, US or international, by arrivals into a DC airport (stamped file)
  national     everything else, normal priority, aggregated
tier_for(code, watched=()) never raises. Codes are compared in one form: a 4-letter ICAO code starting with K is
read as its FAA 3-letter code ("KQAA" -> "QAA"); every other code is kept as given (an international ICAO code).

Tiers 2 and 3 come from a STAMPED JSON file that a later change computes:
  {"stamp": {"generated": "<UTC ISO>", "source": "<what computed it>", "sha256": "<hex>"},
   "learned": ["QAA", ...], "top_into_dc": ["QBB", ...]}
stamp.sha256 is the SHA-256 of json.dumps({"learned": [...], "top_into_dc": [...]}, sort_keys=True) (see stamp()).
A missing, unreadable or wrongly stamped file gives tiers 1 and national only (logged once), never an error.
Path: AIRPORT_PRIORITY_FILE, else /var/lib/corporatetraveldc/airport-priority.json (STATE_FILE: the file that
scripts/airport-priority-build.py writes daily; every ingest and poller container mounts that folder), else
~/.local/state/ctdc/airport-priority.json, else config/airport-priority.json.

2026-12-24 (nationwide parsers): ALERT_TIERS (tiers 1-3) is the set that alerts and keeps full retention in the
busy SWIM feeds. priority_codes() gives those codes, ordered() gives the file order (top_into_dc is ranked),
watched() gives the airports and callsigns of active flight watches (cached), icao() gives the 4-letter form.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
STATE_FILE = Path("/var/lib/corporatetraveldc/airport-priority.json")
DC_METRO = frozenset({"DCA", "IAD", "BWI"})
TIERS = ("dc_metro", "learned", "top_into_dc", "national")
HIGH = frozenset({"dc_metro", "learned"})
ALERT_TIERS = frozenset({"dc_metro", "learned", "top_into_dc"})     # tiers 1-3
# ntfy priority per tier (3 is ntfy's default). national is also aggregated by its callers.
PRIORITY = {"dc_metro": 4, "learned": 4, "top_into_dc": 3, "national": 3}

_CACHE: dict = {"path": None, "mtime": None, "data": None, "ordered": None}
_WATCHED: dict = {"at": 0.0, "data": (frozenset(), frozenset())}
WATCHED_TTL_S = 60.0
_WARNED: set[str] = set()


def norm(code) -> str:
    c = str(code or "").strip().upper()
    return c[1:] if len(c) == 4 and c.startswith("K") else c


def stamp(learned, top_into_dc) -> str:
    body = {"learned": sorted({norm(a) for a in learned if norm(a)}),
            "top_into_dc": sorted({norm(a) for a in top_into_dc if norm(a)})}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _path() -> Path | None:
    env = os.environ.get("AIRPORT_PRIORITY_FILE")
    if env:
        return Path(env)
    for p in (STATE_FILE, Path.home() / ".local/state/ctdc/airport-priority.json",
              ROOT / "config/airport-priority.json"):
        if p.exists():
            return p
    return None


def _warn(msg: str) -> None:
    if msg not in _WARNED:
        _WARNED.add(msg)
        log.warning("airport_priority: %s; tiers 2 and 3 are off (dc_metro and national only)", msg)


def lists() -> dict[str, frozenset]:
    """{"learned": ..., "top_into_dc": ...} from the stamped file; empty sets when it is missing or not valid."""
    empty = {"learned": frozenset(), "top_into_dc": frozenset()}
    p = _path()
    if p is None or not p.exists():
        return empty
    try:
        mtime = p.stat().st_mtime
        if _CACHE["path"] == str(p) and _CACHE["mtime"] == mtime:
            return _CACHE["data"]
        raw = json.loads(p.read_text())
        learned, top = raw.get("learned") or [], raw.get("top_into_dc") or []
        if not isinstance(learned, list) or not isinstance(top, list):
            _warn(f"{p.name}: lists are not lists")
            return empty
        if (raw.get("stamp") or {}).get("sha256") != stamp(learned, top):
            _warn(f"{p.name}: stamp does not match its lists")
            return empty
        data = {"learned": frozenset(norm(a) for a in learned if norm(a)),
                "top_into_dc": frozenset(norm(a) for a in top if norm(a))}
        order = {"learned": _dedup(learned), "top_into_dc": _dedup(top)}
        _CACHE.update(path=str(p), mtime=mtime, data=data, ordered=order)
        return data
    except (OSError, ValueError, AttributeError, TypeError) as e:
        _warn(f"{p.name} not read ({type(e).__name__})")
        return empty


def _dedup(codes) -> list[str]:
    out: list[str] = []
    for a in codes:
        c = norm(a)
        if c and c not in out:
            out.append(c)
    return out


def ordered() -> dict[str, list[str]]:
    """The lists in file order (top_into_dc is ranked by arrivals into DC); empty lists when the file is not valid."""
    if not lists()["learned"] and not lists()["top_into_dc"]:
        return {"learned": [], "top_into_dc": []}
    return dict(_CACHE.get("ordered") or {"learned": [], "top_into_dc": []})


def priority_codes() -> frozenset:
    """Every tier 1-3 airport, FAA 3-letter form (international codes as given). DC_METRO alone without the file."""
    lst = lists()
    return frozenset(DC_METRO | lst["learned"] | lst["top_into_dc"])


def icao(code) -> str:
    """The 4-letter form: "QAA" -> "KQAA"; a 4-letter or other code is kept as given."""
    c = norm(code)
    return "K" + c if len(c) == 3 and c.isalpha() else c


def forms(codes) -> frozenset:
    """Both forms of each code ("QAA" and "KQAA"), for a match against a column that holds either."""
    out = set()
    for a in codes:
        c = norm(a)
        if c:
            out.add(c)
            out.add(icao(c))
    return frozenset(out)


def watched(now: float | None = None) -> tuple[frozenset, frozenset]:
    """(airports, callsigns) of the active flight watches, cached WATCHED_TTL_S. Airports in 3-letter form. Empty
    sets on a read error, never an exception (a hot ingest path calls this)."""
    import time
    t = time.time() if now is None else now
    if t - _WATCHED["at"] < WATCHED_TTL_S:
        return _WATCHED["data"]
    apts: set[str] = set()
    calls: set[str] = set()
    try:
        from common import db
        for w in db.get_watchlist_entries_cached(entry_type="flight") or []:
            for k in ("origin", "destination"):
                if norm(w.get(k)):
                    apts.add(norm(w.get(k)))
            ident = str(w.get("identifier") or "").strip().upper().replace(" ", "")
            if ident:
                calls.add(ident)
    except Exception as e:   # noqa: BLE001
        log.debug("airport_priority: watches not read (%s)", type(e).__name__)
    data = (frozenset(apts), frozenset(calls))
    _WATCHED.update(at=t, data=data)
    return data


def in_priority(code, watched_airports=None) -> bool:
    """True when the airport is in tiers 1-3 (an active watch's airport counts as learned)."""
    w = watched()[0] if watched_airports is None else watched_airports
    return tier_for(code, w) in ALERT_TIERS


def tier_for(code, watched=()) -> str:
    c = norm(code)
    if not c:
        return "national"
    if c in DC_METRO:
        return "dc_metro"
    lst = lists()
    if c in lst["learned"] or c in {norm(w) for w in watched}:
        return "learned"
    if c in lst["top_into_dc"]:
        return "top_into_dc"
    return "national"


def priority_for(tier: str) -> int:
    return PRIORITY.get(tier, 3)
