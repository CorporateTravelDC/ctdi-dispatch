"""common/tmi_adjust.py -- ground delay program blankets ("CDM DELAY ADJUSTMENT") from ATCSCC advisories
(operator 2026-12-24).

Why: on 2026-12-24 00:43Z (19:43 ET on 12-23) ATCSCC ADVZY 002 put a 25-minute blanket on a ground delay program
(previous average delay 70, new 95; maximum 177 -> 202; adjustment period 01:00Z-03:29Z; snow and ice). A colleague
heard it as "a TBFM blanket". It is a TFMS traffic management initiative: the Flight Schedule Monitor's Blanket option
adds a fixed number of minutes to every flight in an existing GDP, and ATCSCC publishes it as a "CDM DELAY ADJUSTMENT"
general advisory. Our TFMS feed already stores every general advisory verbatim (nas_advisories, 90 days); this module
reads one and returns its numbers. Consumer flight apps show the late flights, not the program change behind them.

parse(title, body, received_at) -> dict | None. Pure, never raises (returns None on anything it cannot read).
Fields: element, centre, advisory, period_start, period_end (epoch UTC), blanket_min (new average - previous average),
max_delta, previous {total, max, avg}, new {...}, dep_scope, condition, comments.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

TITLE_RX = re.compile(r"\bCDM\s+(?:DELAY\s+ADJUSTMENT|BLANKET)\b", re.I)
TITLE_ELEMENT_RX = re.compile(r"\bADVZY\s+(\d+)\s+([A-Z0-9]{3,4})/([A-Z0-9]{3})\b", re.I)
CTL_RX = re.compile(r"^\s*CTL\s+ELEMENT:\s*([A-Z0-9]{3,5})\s*$", re.I | re.M)
PERIOD_RX = re.compile(r"DELAY\s+ADJUSTMENT\s+PERIOD:\s*(\d{2})/(\d{4})Z\s*-\s*(\d{2})/(\d{4})Z", re.I)
DELAYS_RX = {
    "previous": re.compile(r"PREVIOUS\s+TOTAL,\s*MAXIMUM,\s*AVERAGE\s+DELAYS:\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)", re.I),
    "new": re.compile(r"NEW\s+TOTAL,\s*MAXIMUM,\s*AVERAGE\s+DELAYS:\s*(\d+)\s*/\s*(\d+)\s*/\s*(\d+)", re.I),
}
FIELD_RX = {
    "dep_scope": re.compile(r"^\s*DEP\s+SCOPE:\s*(.+?)\s*$", re.I | re.M),
    "condition": re.compile(r"^\s*IMPACTING\s+CONDITION:\s*(.+?)\s*$", re.I | re.M),
}
COMMENTS_RX = re.compile(r"^\s*COMMENTS:\s*(.+?)(?:\n\s*\d{6}-\d{6}\s*$|\Z)", re.I | re.M | re.S)


def is_adjustment(title: str | None) -> bool:
    return bool(TITLE_RX.search(title or ""))


def _resolve(day: int, hhmm: str, ref: float) -> float | None:
    """DD/HHMMZ -> epoch, choosing the month that puts it nearest the advisory's own time."""
    r = datetime.fromtimestamp(ref, timezone.utc)
    best = None
    for months in (-1, 0, 1):
        y, m = r.year, r.month + months
        if m == 0:
            y, m = y - 1, 12
        elif m == 13:
            y, m = y + 1, 1
        try:
            t = datetime(y, m, day, int(hhmm[:2]), int(hhmm[2:]), tzinfo=timezone.utc)
        except ValueError:
            continue
        if best is None or abs((t - r).total_seconds()) < abs((best - r).total_seconds()):
            best = t
    return best.timestamp() if best else None


def parse(title: str | None, body: str | None, received_at: float) -> dict | None:
    try:
        if not is_adjustment(title):
            return None
        body = body or ""
        out: dict = {"advisory": None, "element": None, "centre": None}
        m = TITLE_ELEMENT_RX.search(title or "")
        if m:
            out.update(advisory=m.group(1), element=m.group(2).upper(), centre=m.group(3).upper())
        c = CTL_RX.search(body)
        if c:
            out["element"] = c.group(1).upper()
        if not out["element"]:
            return None
        p = PERIOD_RX.search(body)
        out["period_start"] = _resolve(int(p.group(1)), p.group(2), received_at) if p else None
        out["period_end"] = _resolve(int(p.group(3)), p.group(4), received_at) if p else None
        if out["period_start"] and out["period_end"] and out["period_end"] < out["period_start"]:
            out["period_odd"] = True              # kept as written; the push says the period could not be read
            out["period_start"] = out["period_end"] = None
        for k, rx in DELAYS_RX.items():
            d = rx.search(body)
            out[k] = {"total": int(d.group(1)), "max": int(d.group(2)), "avg": int(d.group(3))} if d else None
        prev, new = out["previous"], out["new"]
        out["blanket_min"] = (new["avg"] - prev["avg"]) if prev and new else None
        out["max_delta"] = (new["max"] - prev["max"]) if prev and new else None
        for k, rx in FIELD_RX.items():
            f = rx.search(body)
            out[k] = f.group(1)[:80] if f else None
        cm = COMMENTS_RX.search(body)
        out["comments"] = re.sub(r"\s+", " ", cm.group(1)).strip()[:240] if cm else None
        return out
    except Exception:   # noqa: BLE001 -- fail-soft: an unreadable advisory is skipped, never raised
        return None


def summary(a: dict, fmt_time) -> str:
    """One line, at most 200 characters, for a push: element, blanket minutes, delays, period (UTC with ET), cause."""
    parts = [f"{a['element']} ground delay program: blanket"]
    if a.get("blanket_min") is not None:
        parts[0] += f" {a['blanket_min']:+d} min"
    prev, new = a.get("previous"), a.get("new")
    if prev and new:
        parts.append(f"avg {prev['avg']}->{new['avg']}, max {prev['max']}->{new['max']}")
    if a.get("period_start") and a.get("period_end"):
        parts.append(f"{fmt_time(a['period_start'])} to {fmt_time(a['period_end'])}")
    if a.get("condition"):
        parts.append(a["condition"].title())
    return "; ".join(parts)[:200]
