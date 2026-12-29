"""TFDM pre-departure source authority (2026-11-19, operator).

Operator: "add TFDM into the source authority and allow it to precede SFDPS, as it is actually a
pre-departure clearance and would come out, presumably in most cases, prior to the flight plan
itself. It could also alert on a flight plan that is still awaiting clearances, as well as EDCTs or
CDRs, prior to a flight plan being officially deployed and filed."

Case behind it: UA4006 = ASH4006 KSAV-KIAD, 2026-11-18. The watch waited for a tail all
afternoon because the leg's first FDPS message reached us only after takeoff; the 11-18 fleet-wide
check found 80-94 % of legs on every carrier have no stored pre-departure FDPS route version.

What this module does, for WATCHED legs only, from one TTP Flight Data record
(ingest.parsers.tfdm_parser):

1. Identity (2026-12-28: before departure AND airborne). A watch still waiting for its tail binds to the record's
   aircraft/@registration (ATD-2 TTP FIXM table: AircraftRegistrationMark) when ALL hold:
     - same occurrence: the record's off-block time (TOBT, else scheduled, earliest, initial)
       falls on the watch's own America/New_York date, and origin and destination agree;
     - (2026-12-28, operator) airborne is no longer a bar: an international aircraft has no other tail source;
     - registry cross-check (2026-12-28): the FAA registry, the OpenSky registry or this box's own
       sightings (local_aircraft) give a hex for the registration. One is enough, so international
       aircraft bind; two that know it and disagree are "conflicting": nothing binds and one push says so.
   The TTP documents carry no ICAO 24-bit address, so the hex always comes from the registry.
   2026-11-24: if a record does carry FIXM Core's aircraft/@aircraftAddress ([VERIFY], never seen
   live), it is a cross-check only: an address the registry contradicts is "conflicting" (no
   bind); a record with an address and no registration binds only when the registries give the
   registration for that hex (registry_registration: any one source, none disagreeing).
   A watch that already has a tail is never repointed here; after OFF the FDPS/TBFM/TFMS order is
   unchanged (flight_instance.AUTHORITATIVE_TAIL_SOURCES lists "tfdm" for this path only).
   LADD: the confirmation push withholds the identifier exactly as shared.pending_identity does.

2. Alerts, through the push parity gate (dedupe on stable fields, never timestamps):
     - fdps_plan_missing_predeparture, state plan_missing_predeparture: the SAME kind and state the
       poller's guard (common.fdps_predeparture) uses, so whichever source notices first sends the
       one push and the other is suppressed. TFDM adds its off-block time to the text, named by kind (target/scheduled/earliest/initial).
     - tfdm_awaiting_clearance: no clearance on the record by CLEARANCE_LEAD_MIN before off-block.
       [VERIFY] the clearance field's path is not in the ATD-2 FIXM table, so this alert stays off
       until the feed has been seen to carry a clearance element on any flight (self-calibrating;
       otherwise every flight would look uncleared).
     - tfdm_tmi: the record's TMI identifiers (departureDelay/@tmiIdentifier), once per distinct set.
     - tfdm_apreq_release: an APREQ release time (approvalRequestReleaseTime), once per value.
   EDCT and CDR are not in the TTP documents: EDCT keeps coming from TFMS (kind tfms_edct), and no
   CDR alert exists until a source documents one.
"""
from __future__ import annotations

import logging
import os
import threading
import time

log = logging.getLogger("common.tfdm_authority")

LEAD_MIN = float(os.environ.get("TFDM_PLAN_MISSING_LEAD_MIN", "45"))      # same as fdps_predeparture
CLEARANCE_LEAD_MIN = float(os.environ.get("TFDM_CLEARANCE_LEAD_MIN", "30"))
AIRBORNE_PHASES = ("off", "on", "in")
_WATCH_TTL_S = 60.0

_lock = threading.Lock()
_watch_cache: dict = {"at": 0.0, "by_callsign": {}}
_clearance_field_seen = False


def _now(now: float | None) -> float:
    return time.time() if now is None else now


def _fmt(ep: float | None) -> str:
    if ep is None:
        return "?"
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    z = datetime.fromtimestamp(ep, timezone.utc)
    et = z.astimezone(ZoneInfo("America/New_York"))
    return f"{z:%H:%M}Z ({et:%H:%M} ET)"


_OFF_BLOCK_FIELDS = (("tobt", "target"), ("sched_off_block", "scheduled"),
                     ("earliest_off_block", "earliest"), ("initial_off_block", "initial"))


def off_block_source(rec: dict) -> tuple[float | None, str | None]:
    """(epoch, kind) of the record's best pre-departure off-block time: TOBT, then scheduled,
    earliest, initial. kind names it in push text: on 2026-11-19 a push said "off-block 23:10Z"
    for the airline's INITIAL time while UAL376 sat at the stand until after 23:39Z."""
    from common.flight_instance import to_epoch
    for k, kind in _OFF_BLOCK_FIELDS:
        t = to_epoch(rec.get(k))
        if t is not None:
            return t, kind
    return None, None


def off_block_epoch(rec: dict) -> float | None:
    """The record's best pre-departure off-block time: TOBT, then scheduled, earliest, initial."""
    return off_block_source(rec)[0]


def same_occurrence(entry: dict, rec: dict, now: float | None = None) -> str | None:
    """Why this TFDM record is NOT the watch's dated leg, or None when it is. Fail closed: no
    off-block time at all, or an airport that disagrees, is a rejection."""
    from common import flight_instance as fi
    t = off_block_epoch(rec)
    if t is None:
        return "record_has_no_off_block_time"
    day0, day1 = fi.watch_day_start(entry, now), fi.watch_day_end(entry, now)
    if not (day0 <= t < day1):
        return "other_day_occurrence"
    if fi.airports_agree(entry.get("origin"), rec.get("departure_airport")) is False:
        return "origin_disagrees"
    if fi.airports_agree(entry.get("destination"), rec.get("destination_airport")) is False:
        return "destination_disagrees"
    return None


# TFDM's own surface state (flightStatus/tfdmFlightState/@value). Only states seen in live samples
# are listed; any other value asserts nothing either way.
AIRBORNE_TFDM_STATES = frozenset({"EN_ROUTE"})


def airborne(entry: dict, rec: dict) -> bool:
    return (bool(rec.get("actual_takeoff")) or (rec.get("flight_state") or "") in AIRBORNE_TFDM_STATES
            or (entry.get("oooi_phase") or "").lower() in AIRBORNE_PHASES)


# 2026-12-28 (operator, restating the November rule): one registry is enough. FAA covers US N-numbers only, so an
# internationally registered aircraft (a UK "G-" airliner on an EGLL-KIAD leg) never had an FAA row, every check came
# back "unknown", and its watch never took a tail before departure. Now a valid registration in EITHER registry binds
# (FAA or OpenSky), and so does an aircraft this box has already seen (local_aircraft: our own receiver's hex and
# registration). Two sources that both know the aircraft and disagree are still "conflicting": nothing binds.
def _seen_hex(registration: str) -> str | None:
    """The hex this box has already seen for a registration (local_aircraft), else None."""
    from common import db
    want = _norm_reg(registration)
    if not want:
        return None
    try:
        with db.conn() as c:
            rows = c.execute("SELECT icao_hex, registration FROM local_aircraft "
                             "WHERE UPPER(REPLACE(registration, '-', '')) = ?", (want,)).fetchall()
    except Exception as e:
        log.debug("tfdm: local_aircraft by registration: %s", type(e).__name__)
        return None
    hits = {(r[0] or "").lower().strip() for r in rows if _norm_reg(r[1]) == want and r[0]}
    return hits.pop() if len(hits) == 1 else None


def _seen_registration(hex_id: str) -> str | None:
    """The registration this box has already seen for a hex (local_aircraft), else None."""
    from common import db
    try:
        with db.conn() as c:
            row = c.execute("SELECT registration FROM local_aircraft WHERE icao_hex = ?",
                            ((hex_id or "").lower().strip(),)).fetchone()
    except Exception as e:
        log.debug("tfdm: local_aircraft by hex: %s", type(e).__name__)
        return None
    reg = (row[0] if row else "") or ""
    return reg.upper().strip() or None


def _one_answer(values: list[str | None], norm=lambda v: v) -> tuple[str | None, str]:
    """(value, verdict) from several independent sources: 'agree' when at least one knows it and all that know it
    agree, 'conflicting' when two that know it differ, 'unknown' when none knows it."""
    known = [v for v in values if v]
    if not known:
        return None, "unknown"
    if len({norm(v) for v in known}) > 1:
        return None, "conflicting"
    return known[0], "agree"


def registry_hex(registration: str) -> tuple[str | None, str]:
    """(hex, verdict) for a registration: the FAA registry, the OpenSky registry and what this box has already seen
    (local_aircraft). Any one of them is enough; two that disagree are 'conflicting'."""
    from common import db
    faa = osk = None
    try:
        row = db.faa_lookup_by_n_number(registration)
        faa = (row or {}).get("mode_s_hex")
    except Exception as e:
        log.debug("tfdm: FAA registry %s: %s", registration, type(e).__name__)
    try:
        row = db.opensky_lookup_by_registration(registration)
        osk = (row or {}).get("icao24")
    except Exception as e:
        log.debug("tfdm: OpenSky registry %s: %s", registration, type(e).__name__)
    faa = faa.lower().strip() if faa else None
    osk = osk.lower().strip() if osk else None
    return _one_answer([faa, osk, _seen_hex(registration)])


def _norm_reg(r: str | None) -> str:
    return (r or "").upper().replace("-", "").strip()


def registry_registration(hex_id: str) -> tuple[str | None, str]:
    """(registration, verdict) for an ICAO 24-bit address, the reverse of registry_hex: the FAA registry's N-number
    for the hex (stored without its leading N), OpenSky's registration, and what this box has already seen. Any one
    is enough; two that disagree are 'conflicting'."""
    from common import db
    faa = osk = None
    try:
        n = ((db.faa_lookup_by_hex(hex_id) or {}).get("n_number") or "").upper().strip()
        faa = (n if n.startswith("N") else "N" + n) if n else None
    except Exception as e:
        log.debug("tfdm: FAA registry by hex: %s", type(e).__name__)
    try:
        osk = ((db.opensky_lookup_by_hex(hex_id) or {}).get("registration") or "").upper().strip() or None
    except Exception as e:
        log.debug("tfdm: OpenSky registry by hex: %s", type(e).__name__)
    return _one_answer([faa, osk, _seen_registration(hex_id)], norm=_norm_reg)


def resolve_record_identity(rec: dict) -> tuple[str | None, str | None, str]:
    """(hex, registration, verdict) for one TTP record, through the registries only.
    The registration is the tail (registry_hex). The record's own ICAO 24-bit address
    (aircraft/@aircraftAddress, [VERIFY]: FIXM Core, not in the TTP documents) never binds by
    itself: with a registration it is a cross-check (an address the registry contradicts is
    'conflicting'); without one, the registries must give the registration for it
    (registry_registration)."""
    reg, addr = rec.get("registration"), rec.get("aircraft_address")
    if reg:
        hx, verdict = registry_hex(reg)
        if verdict == "agree" and addr and addr != hx:
            return None, None, "conflicting"
        return hx, (reg if hx else None), verdict
    if addr:
        reg, verdict = registry_registration(addr)
        return (addr if reg else None), reg, verdict
    return None, None, "no_identity"


def _watched(now: float) -> dict[str, list[dict]]:
    """callsign -> flight watch entries answering to it (identifier, codeshare both ways and the
    regional partners: common.fdps_predeparture.candidate_identities). Cached 60 s, so a feed that
    carries every aerodrome costs one dict lookup per flight."""
    with _lock:
        if now - _watch_cache["at"] < _WATCH_TTL_S:
            return _watch_cache["by_callsign"]
    from common import db
    from common.fdps_predeparture import candidate_identities
    by: dict[str, list[dict]] = {}
    try:
        for e in db.get_watchlist_entries():
            if (e.get("entry_type") or "flight") != "flight" or not e.get("identifier"):
                continue
            for cs, _rel in candidate_identities(e["identifier"], e.get("origin"), e.get("destination")):
                by.setdefault(cs.upper(), []).append(e)
    except Exception as ex:
        log.debug("tfdm: watch list: %s", type(ex).__name__)
    with _lock:
        _watch_cache.update(at=now, by_callsign=by)
    return by


def _hit(entry: dict, summary: str, detail: dict, priority: int) -> None:
    from shared.watchlist import watchlist_event_hit
    watchlist_event_hit(entry["id"], summary, {**detail, "source": "tfdm"}, priority=priority)


def bind_identity(entry: dict, rec: dict, now: float | None = None) -> str:
    """Bind a pending watch's tail from TFDM. Returns what happened (for logs and tests)."""
    from common import db
    if entry.get("hex_id") or entry.get("registration"):
        return "already_identified"
    if not rec.get("registration") and not rec.get("aircraft_address"):
        return "no_registration"
    # 2026-12-28 (operator): an airborne leg with no tail binds too. Before, "airborne" ended the TFDM path, so an
    # internationally registered aircraft (no FAA row, no registration from FDPS/TBFM/TFMS) never locked once it was
    # off the ground. A watch that already has a tail is still never repointed (the check above).
    up = airborne(entry, rec)
    why = same_occurrence(entry, rec, now)
    if why:
        return why
    hx, reg, verdict = resolve_record_identity(rec)
    if verdict == "conflicting":
        _hit(entry, f"{entry.get('identifier')}: TFDM aircraft does not match the registries "
                    f"(FAA, OpenSky, TFDM address); not bound, still awaiting tail",
             {"watchlist_trigger": "identity_mismatch_reg", "state": "tfdm_registry_conflict"}, 4)
        return "conflicting"
    if not hx:
        return "registry_unknown"
    db.set_watchlist_identity(entry["id"], hex_id=hx, registration=reg, source="tfdm")
    entry["hex_id"], entry["registration"] = hx, reg     # the 60 s watch cache must not re-bind
    from shared.pending_identity import confirmed_summary
    from shared.watchlist import is_private_watch
    summary, withheld = confirmed_summary(hx, reg, private=is_private_watch(entry))
    detail = {"watchlist_trigger": "identity_resolved", "lookup": "tfdm", "withheld": withheld,
              "off_block": off_block_epoch(rec)}
    if not withheld:
        detail.update({"hex_id": hx, "registration": reg,
                       "tracking_url": f"https://globe.airplanes.live/?icao={hx}"})
    when = "airborne" if up else "before departure"
    _hit(entry, summary + f" (TFDM, {when})", detail, 3)
    log.info("tfdm: %s bound to its tail %s (registry agree)", entry.get("id"), when)
    return "bound"


def alerts(entry: dict, rec: dict, now: float | None = None, has_fdps_plan=None) -> list[str]:
    """Send the pre-departure alerts for one watched, same-occurrence record. Returns their kinds."""
    global _clearance_field_seen
    now = _now(now)
    sent: list[str] = []
    if same_occurrence(entry, rec, now) or airborne(entry, rec):
        return sent
    t, kind = off_block_source(rec)
    ob = f"{kind} off-block {_fmt(t)}"
    leg = f"{entry.get('identifier')} {entry.get('origin')}-{entry.get('destination')}"
    if has_fdps_plan is None:
        from shared.pending_identity import _has_occurrence_plan
        has_fdps_plan = _has_occurrence_plan
    try:
        plan_on_file = bool(has_fdps_plan(entry))
    except Exception:
        plan_on_file = True                      # unknown -> say nothing rather than a false alarm
    if not plan_on_file and t is not None and now >= t - LEAD_MIN * 60:
        _hit(entry, f"{leg}: no FDPS plan for this leg yet; TFDM has the flight ({ob}); "
                    f"tail confirmation is waiting on it",
             {"watchlist_trigger": "fdps_plan_missing_predeparture", "state": "plan_missing_predeparture",
              "scheduled_departure": t}, 4)
        sent.append("fdps_plan_missing_predeparture")
    if rec.get("clearance_delivery"):
        _clearance_field_seen = True
    elif _clearance_field_seen and t is not None and now >= t - CLEARANCE_LEAD_MIN * 60:
        _hit(entry, f"{leg}: awaiting clearance (TFDM shows none; {ob})",
             {"watchlist_trigger": "tfdm_awaiting_clearance", "state": "awaiting_clearance"}, 4)
        sent.append("tfdm_awaiting_clearance")
    if rec.get("tmi_ids"):
        ids = ",".join(rec["tmi_ids"])
        _hit(entry, f"{leg}: traffic management initiative on this departure ({ids})",
             {"watchlist_trigger": "tfdm_tmi", "tmi": ids}, 4)
        sent.append("tfdm_tmi")
    if rec.get("apreq_release"):
        from common.flight_instance import to_epoch
        _hit(entry, f"{leg}: APREQ release time {_fmt(to_epoch(rec['apreq_release']))}",
             {"watchlist_trigger": "tfdm_apreq_release", "release": rec["apreq_release"]}, 4)
        sent.append("tfdm_apreq_release")
    return sent


# 2026-12-14 (operator): arrival gate conflicts for watched legs. TFDM publishes predictedGateConflict on the
# DESTINATION's arrival record, which often carries no off-block time, so the occurrence is matched on TFDM's
# estimated runway arrival instead (fail closed without one). One push when a conflict is predicted (p4), one when
# it clears after having been predicted (p3); the push policy dedupes on the state.
ARRIVAL_AFTER_DAY_S = 18 * 3600
_gate_pushed: dict[str, str] = {}


def arrival_occurrence(entry: dict, rec: dict, now: float | None = None) -> str | None:
    """Why this destination-published record is NOT the watch's dated arrival, or None when it is."""
    from common import flight_instance as fi
    if fi.airports_agree(rec.get("aerodrome"), entry.get("destination")) is not True:
        return "not_the_destination_publication"
    try:
        eta = fi.to_epoch(rec.get("runway_arrival_estimated")) if rec.get("runway_arrival_estimated") else None
    except Exception:
        eta = None
    if eta is None:
        return "record_has_no_runway_eta"
    day0, day1 = fi.watch_day_start(entry, now), fi.watch_day_end(entry, now)
    if not (day0 <= eta < day1 + ARRIVAL_AFTER_DAY_S):
        return "other_day_occurrence"
    if fi.airports_agree(entry.get("origin"), rec.get("departure_airport")) is False:
        return "origin_disagrees"
    return None


def gate_alerts(entry: dict, rec: dict, now: float | None = None) -> list[str]:
    conflict = rec.get("gate_conflict")
    if conflict is None or arrival_occurrence(entry, rec, now):
        return []
    eid = str(entry.get("id"))
    prev = _gate_pushed.get(eid)
    leg = f"{entry.get('identifier')} {entry.get('origin')}-{entry.get('destination')}"
    region = rec.get("arrival_spot_region")
    taxi = rec.get("taxi_in_total_s")
    if conflict and prev != "predicted":
        extra = []
        if region:
            extra.append(f"ramp region {region}")
        if taxi is not None:
            extra.append(f"TFDM taxi-in estimate {round(taxi / 60)} min")
        tail = f" ({'; '.join(extra)})" if extra else ""
        _hit(entry, f"{leg}: TFDM predicts a gate conflict on arrival{tail}; expect a wait for the gate after landing",
             {"watchlist_trigger": "tfdm_gate_conflict", "state": "predicted", "spot_region": region,
              "taxi_in_total_s": taxi}, 4)
        _gate_pushed[eid] = "predicted"
        return ["tfdm_gate_conflict"]
    if not conflict and prev == "predicted":
        _hit(entry, f"{leg}: gate conflict cleared (TFDM)",
             {"watchlist_trigger": "tfdm_gate_conflict", "state": "cleared", "spot_region": region}, 3)
        _gate_pushed[eid] = "cleared"
        return ["tfdm_gate_conflict"]
    return []


def process(rec: dict, now: float | None = None) -> bool:
    """Entry point from the TFDM handler. True when a watch was bound. Never raises."""
    try:
        now = _now(now)
        cs = (rec.get("callsign") or "").upper()
        if not cs:
            return False
        bound = False
        for entry in _watched(now).get(cs, ()):
            gate_alerts(entry, rec, now)
            if same_occurrence(entry, rec, now):
                continue
            if bind_identity(entry, rec, now) == "bound":
                bound = True
            alerts(entry, rec, now)
        return bound
    except Exception as e:
        log.debug("tfdm: authority for %s: %s", rec.get("callsign"), type(e).__name__)
        return False
