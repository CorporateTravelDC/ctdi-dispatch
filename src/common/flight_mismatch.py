"""Flight-match mismatch alert (operator 2026-12-03 work order, built 2026-12-06).

A SWIM message that answers to a watch's OWN identity (its exact identifier, or the GUFI the
watch is bound to) but is rejected on airports (flight_instance.leg_rejection: origin_mismatch /
destination_mismatch), or FDPS / TFMS / TBFM disagreeing on the destination, means the watch may
be on the wrong leg or the leg changed. Nothing is applied to the watch; the operator gets ONE
ops-health push per watch and occurrence (kind flight_match_mismatch, registered in
push_policy_registry; push_policy dedups on (state, occurrence) per watch across processes, and
an in-process set keeps a busy feed from calling it again).

Not a mismatch, so never pushed: the other direction of an out-and-back (cross_direction), a
different time of day, and the legs before and after this one on a through flight (the message
ends where the watch starts, or starts where the watch ends). Pushes name the watch and airline
callsigns only, never a hex or a registration.
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

KIND = "flight_match_mismatch"
MISMATCH_REASONS = frozenset({"origin_mismatch", "destination_mismatch", "destination_disagrees"})
_SENT_MAX = 5000
_sent: set[tuple[str, str]] = set()


def clear() -> None:
    _sent.clear()


def _occurrence(entry: dict) -> str:
    from common.flight_instance import _WATCH_ID_DATE_RE, watch_id_date
    m = _WATCH_ID_DATE_RE.search(str(entry.get("id") or ""))
    return m.group(1) if m else watch_id_date(entry.get("scheduled_departure"))


def is_adjacent_leg(entry: dict, origin: str | None, destination: str | None) -> bool:
    """The leg before or after the watched one on a through flight: the message ends at the
    watch's origin or starts at the watch's destination."""
    from common.flight_instance import airports_agree
    return (airports_agree(entry.get("origin"), destination) is True
            or airports_agree(entry.get("destination"), origin) is True)


def note_rejection(entry: dict, *, source: str, why: str | None, how: str | None,
                   callsign: str | None = None, origin: str | None = None,
                   destination: str | None = None, gufi: str | None = None,
                   sched_dep=None, tolerance_h: float = 3.0) -> bool:
    """Called by flight_instance.match_watch_entry for a rejected candidate. Reports only an
    airport rejection of a message carrying the watch's own identifier or bound GUFI, on the
    watch's own time of day."""
    if why not in MISMATCH_REASONS:
        return False
    own_gufi = bool(gufi) and (entry.get("gufi") or "") == gufi
    if how != "identifier" and not own_gufi:
        return False
    if is_adjacent_leg(entry, origin, destination):
        return False
    from common.flight_instance import to_epoch
    w_ep, m_ep = to_epoch(entry.get("scheduled_departure")), to_epoch(sched_dep)
    if w_ep is not None and m_ep is not None and abs(w_ep - m_ep) > tolerance_h * 3600.0:
        return False        # another occurrence of the number, not this leg
    return report(entry, source=source, reason=why, callsign=callsign, origin=origin,
                  destination=destination)


def report(entry: dict, *, source: str, reason: str, callsign: str | None = None,
           origin: str | None = None, destination: str | None = None, note: str | None = None,
           push=None) -> bool:
    """One ops-health push per (watch, occurrence). Returns True when a push was attempted.
    Fail-soft: never raises into an ingest loop."""
    try:
        occ = _occurrence(entry)
        key = (str(entry.get("id") or entry.get("identifier") or ""), occ)
        if not key[0] or key in _sent:
            return False
        if len(_sent) >= _SENT_MAX:
            _sent.clear()
        _sent.add(key)
        from common.flight_instance import parse_flight_ident
        ident = (entry.get("identifier") or "?").upper()
        route = f"{entry.get('origin') or '?'}-{entry.get('destination') or '?'}"
        shown_cs = callsign.upper() if callsign and parse_flight_ident(callsign) else "the flight"
        words = reason.replace("_", " ")
        body = (f"{ident} {route} ({occ}): {source.upper()} message for {shown_cs} "
                f"({origin or '?'}-{destination or '?'}) {words}; not applied to the watch. "
                f"Check the watch is on the right leg.")
        if note:
            body += f" ({note})"
        if push is None:
            from common import platform_sentinels as ps
            push = ps.push
        push(KIND, body, title=f"Flight match mismatch: {ident}", priority=3, entity=key[0],
             detail={"state": "mismatch", "occurrence": occ, "source": source, "reason": reason})
        log.warning("flight_mismatch: watch %s %s via %s (%s)", key[0], reason, source, occ)
        return True
    except Exception as e:  # noqa: BLE001
        log.debug("flight_mismatch: report failed (non-fatal): %s", e)
        return False
