"""
web.routes.watchlist — Permanent + transient watchlist REST API.

GET  /api/v1/watchlist              List all active entries (Tier 1: Tailscale/token)
GET  /api/v1/watchlist/history      Recent events (Tier 1: Tailscale/token)
POST /api/v1/watchlist/flights      Add transient flight entry (Admin)
POST /api/v1/watchlist/trains       Add transient train entry (Admin)
DELETE /api/v1/watchlist/{id}       Remove an entry (Admin)

VIP watchlist contents (who/what is being tracked) are not Tier 0: this
hostname has no Cloudflare Access gate, so Tier 0 here means the raw
public internet. Reads require at least Tier 1 (on Tailscale, or a
cert/shares/admin bearer token); writes remain Admin-only as before.
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from auth.auth import Tier, report_usage, require_admin, require_tier, resolve_withheld
from common import db
from common.flight_instance import FDPS_OCCURRENCE_WINDOW_H, watch_id_date
from shared.watchlist import _fire_ntfy_dual, PERMANENT_WATCHLIST_DIR

router = APIRouter(prefix="/api/v1/watchlist", tags=["watchlist"])


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_id(entry_type: str, identifier: str,
             scheduled_departure: Optional[str] = None) -> str:
    # 2026-10-22: date part = America/New_York date of the leg's scheduled
    # departure (else of now), not the UTC date -- see watch_id_date.
    date_str = watch_id_date(scheduled_departure)
    ident_slug = identifier.lower().replace(" ", "-")
    return f"wl-{entry_type}-{ident_slug}-{date_str}"


def _default_auto_remove_at(scheduled_arrival: Optional[str],
                             buffer_hours: float,
                             fallback_hours: float = 24.0) -> str:
    """
    Compute a transient watchlist entry's expiry when the caller doesn't
    supply one. Without this, entries created via the normal add flow
    (which historically never set auto_remove_at) get auto_remove_at=NULL
    and the sweep's `WHERE auto_remove_at IS NOT NULL` clause can never
    match them -- functionally permanent despite being tagged transient.
    This was the root cause of UA1453/DL2962 never sweeping (2026-07-21).

    If a scheduled_arrival is known, expire buffer_hours after it (covers
    delays/diversions without leaving a dead entry indefinitely). If not
    known yet (e.g. added pre-departure), fall back to added-time +
    fallback_hours so a bad/missing arrival estimate can't make the entry
    immortal either.
    """
    from datetime import timedelta

    base = None
    if scheduled_arrival:
        try:
            base = datetime.fromisoformat(scheduled_arrival.replace("Z", "+00:00"))
        except ValueError:
            base = None

    if base is not None:
        expiry = base + timedelta(hours=buffer_hours)
    else:
        expiry = datetime.now(timezone.utc) + timedelta(hours=fallback_hours)

    return expiry.strftime("%Y-%m-%dT%H:%M:%SZ")


# 2026-10-21: max distance (seconds) between an FDPS plan's own time and the
# reference time for that plan to count as TODAY's leg when filling a watch's
# hex/registration. The plan's time is its filed departure_time when present,
# else its updated_at; the reference is the caller's scheduled_departure when
# sent, else now.
# 2026-11-04 operator: 3 h, was 18 h (flight_instance.FDPS_OCCURRENCE_WINDOW_H).
# 18 h let yesterday afternoon's plan bind an early add for the same number;
# an early filing outside 3 h leaves the watch hex-pending until the poller
# sees a plan inside the window.
FDPS_IDENTITY_FRESH_WINDOW_S = int(FDPS_OCCURRENCE_WINDOW_H * 3600)


def _fdps_plan_is_current_leg(plan: dict, scheduled_departure: Optional[str],
                              now_epoch: Optional[float] = None) -> bool:
    """True only if `plan` plausibly belongs to the leg being added.

    Seen live 2026-10-21: a regional add with no tail filled hex+registration
    from a plan four days old (a different airframe) because FDPS had not
    filed today's plan yet and the only check was that the origin did not
    contradict. A plan with no usable time is not trusted."""
    plan_t = plan.get("departure_time") or plan.get("updated_at")
    try:
        plan_t = float(plan_t)
    except (TypeError, ValueError):
        return False
    ref = None
    if scheduled_departure:
        try:
            ref_dt = datetime.fromisoformat(
                scheduled_departure.strip().replace("Z", "+00:00"))
            if ref_dt.tzinfo is None:
                ref_dt = ref_dt.replace(tzinfo=timezone.utc)
            ref = ref_dt.timestamp()
        except ValueError:
            ref = None
    if ref is None:
        ref = time.time() if now_epoch is None else now_epoch
    return abs(plan_t - ref) <= FDPS_IDENTITY_FRESH_WINDOW_S


# ── GET /api/v1/watchlist ─────────────────────────────────────────────────────

# 2026-11-02: watch entry type -> withheld category (common.withheld).
_WATCH_CATEGORY = {"flight": "aircraft", "train": "rail", "vessel": "vessel"}
# 2026-11-02: what a withheld watch keeps -- what the operator typed
# when adding it and the panel's layout flags; every tracking-derived field
# (identity, OOOI, SWIM/FIDS status, event summaries, notes) is nulled.
_WITHHELD_KEEP = {"id", "entry_type", "tier", "identifier", "origin", "destination", "route_name",
                  "scheduled_departure", "scheduled_arrival", "auto_remove_at", "added_at", "added_by",
                  "subsection", "show_national", "show_regional", "days_active",
                  "milestone_sources"}   # a push setting, not a tracking field (2026-12-21)

@router.get("")
async def list_watchlist_entries(
    tier: Tier = Depends(require_tier(Tier.T1)),
    include: Optional[str] = Query(None),
    held=Depends(resolve_withheld),
) -> JSONResponse:
    """List all active watchlist entries (permanent + transient). Tier 1+.

    2026-10-20: with `?include=eta` each flight entry carries `eta` -- the
    watch ETA from SWIM only (common.watch_eta: TBFM destination-center STA >
    TFMS > FDPS) with its source, tier, the point the time refers to, the fix
    for a fix time, and a UTC-with-ET `label`; null when no SWIM source has
    one. Never FIDS/AeroAPI. Opt-in on purpose (operator 2026-10-20): an ETA
    goes out only in answer to a request that asks for it -- the runner
    panel's 60 s background poll never asks, so it never carries one.

    `?include=eta_public` is the same minus every LADD-listed flight (by
    identifier, registration or hex, through the production filter): those
    get `eta: null`. A LADD lookup failure withholds every ETA (fail closed).
    The runner proxy rewrites `eta` to `eta_public` for any request that is
    not tailnet/LAN-origin; internal use is not LADD-restricted, public use is
    (operator 2026-10-20).

    2026-11-02 (operator) SUPERSEDES the internal/public split above: a watch whose
    flight, train or vessel is on a withheld list (common.withheld: LADD aircraft,
    privileged trains and vessels) shows its tracking fields and ETA only to that
    category's pass or the master token. Everyone else -- the tailnet panel
    included -- gets those fields nulled and `availability` = "No aircraft / train /
    vessel available"; `eta_public` always withholds. A list lookup failure
    withholds every entry of that type (fail closed)."""
    from common import withheld
    entries = db.get_watchlist_entries()
    wanted = {p.strip() for p in (include or "").split(",")}
    public = "eta_public" in wanted
    view = withheld.ANON if public else withheld.view_of(held)
    withheld_ids: set[int] = set()
    for etype, cat_name in _WATCH_CATEGORY.items():
        group = [e for e in entries if (e.get("entry_type") or "") == etype]
        if not group:
            continue
        items = [{"identifier": e.get("identifier"), "registration": e.get("registration") if etype == "flight" else None,
                  "hex_id": e.get("hex_id") if etype == "flight" else None, "_id": id(e)} for e in group]
        try:
            kept, _ = withheld.screen(view, cat_name, items)
            shown = {k["_id"] for k in kept}
        except withheld.WithheldUnavailable:
            import logging
            logging.getLogger(__name__).warning("watchlist %s list check failed, identities withheld", cat_name)
            shown = set()
        for e in group:
            if id(e) not in shown:
                withheld_ids.add(id(e))
                for k in list(e):
                    if k not in _WITHHELD_KEEP:
                        e[k] = None
                e["availability"] = withheld.category(cat_name).not_available
    # 2026-11-18: a flight watch with no verified airframe is shown as QUEUED for tail
    # confirmation (shared.pending_identity), with when it was queued. Withheld entries
    # keep only _WITHHELD_KEEP, so they carry neither.
    from shared import pending_identity
    for e in entries:
        if (e.get("entry_type") or "") == "flight" and id(e) not in withheld_ids:
            e["identity_state"] = pending_identity.identity_state(e)
            if e["identity_state"] == pending_identity.PENDING:
                e["queued_at"] = e.get("added_at")
                # 2026-11-21 (operator): a queued tail shows the leg's proposed departure once a
                # plan (or the airline schedule) lists one; UTC with ET beside it.
                pd = pending_identity.proposed_departure(e)
                if pd:
                    e["proposed_departure"] = {"epoch": pd[0], "source": pd[1],
                                               "label": pending_identity._utc_et(pd[0])}
    if not public and "eta" not in wanted:
        return JSONResponse({"entries": entries, "count": len(entries)})
    from common import watch_eta
    for e in entries:
        if (e.get("entry_type") or "") != "flight":
            continue
        if id(e) in withheld_ids:
            e["eta"] = None
            continue
        try:
            w = watch_eta.resolve_for_watch(e)
        except Exception as exc:  # the list must still load; the miss is logged
            import logging
            logging.getLogger(__name__).warning("watch eta for %s: %s", e.get("id"), exc)
            w = None
        e["eta"] = w.as_dict() if w else None
    return JSONResponse({"entries": entries, "count": len(entries)})


# ── GET /api/v1/watchlist/history ─────────────────────────────────────────────

@router.get("/history")
async def watchlist_history(
    # 2026-08-26 fix (Opus blind review C-20): the old `min(limit, 200)`
    # only capped the upper bound -- min(-1, 200) is still -1, and SQLite's
    # LIMIT -1 means "no limit," so a negative value dumped the whole
    # table instead of being clamped. ge=1 closes that.
    limit: int = Query(default=50, ge=1, le=200),
    tier: Tier = Depends(require_tier(Tier.T1)),
) -> JSONResponse:
    """Recent watchlist events. Tier 1+."""
    rows = db.get_watchlist_history(limit=limit)
    return JSONResponse({"history": rows, "count": len(rows)})


# ── GET /api/v1/watchlist/registrations ───────────────────────────────────────
# 2026-10-16 (operator: keep the LADD list for Jumpseat). The acars-watcher
# container has no database, so its ACARS Drama Jumpseat poller built its
# per-registration query list straight from GET /api/v1/watchlist and sent
# every watched registration -- LADD-listed ones included -- to a third-party
# search endpoint. This route is the ONLY list the Jumpseat thread may use:
# the same flight-watch identifiers the watcher derives (entries + active
# sessions, normalised the way the watcher does), minus every one the
# production LADD filter lists. A lookup error is a 503, never an unfiltered
# list, and the removed identifiers are never returned, only counted.

def _watcher_normalize_reg(reg) -> str:
    """Mirror of acars_watcher.normalize_reg(): upper-case, dashes removed."""
    return str(reg).upper().replace("-", "").strip() if reg else ""


def ladd_filtered_watch_registrations() -> tuple[list[str], int]:
    """(kept identifiers sorted, number of LADD-listed identifiers removed).

    One group per flight watch entry (identifier + registration, LADD-checked
    by either form and by the entry's hex through faa_lookup_by_hex) and per
    active flight session (registration or subject). A listed group drops
    all of its identifiers; an identifier shared with a listed group stays
    out even if another group carries it. Raises on any lookup failure --
    the route turns that into 503 (fail closed)."""
    groups: list[tuple[set[str], str | None]] = []
    for e in db.get_watchlist_entries(entry_type="flight"):
        idents = {_watcher_normalize_reg(e.get("identifier")),
                  _watcher_normalize_reg(e.get("registration"))}
        idents.discard("")
        groups.append((idents, (e.get("hex_id") or "").strip() or None))
    for s in db.get_active_watchlists():
        if s.get("session_type") != "flight":
            continue
        idents = {_watcher_normalize_reg(s.get("registration") or s.get("subject"))}
        idents.discard("")
        groups.append((idents, None))

    kept: set[str] = set()
    removed: set[str] = set()
    for idents, hex_id in groups:
        if not idents:
            continue
        listed = any(db.faa_is_ladd(i) for i in idents)
        if not listed and hex_id:
            rec = db.faa_lookup_by_hex(hex_id)
            listed = bool(rec and rec.get("ladd"))
        (removed if listed else kept).update(idents)
    kept -= removed
    return sorted(kept), len(removed)


@router.get("/registrations")
async def watchlist_registrations(
    tier: Tier = Depends(require_tier(Tier.T1)),
) -> JSONResponse:
    """Flight-watch registrations with every LADD-listed one removed. Tier 1+.

    Consumer: acars-watcher's Jumpseat thread (the only list it polls from).
    503 when the LADD lookup fails; the filtered identifiers are counted,
    never listed."""
    try:
        regs, n_filtered = ladd_filtered_watch_registrations()
    except Exception as exc:  # noqa: BLE001 -- any lookup failure fails closed
        raise HTTPException(
            status_code=503,
            detail="LADD filter unavailable; no unfiltered registration list is served",
        ) from exc
    return JSONResponse({
        "registrations": regs,
        "count": len(regs),
        "ladd_filtered": n_filtered,
        "checked_at": _now_iso(),
    })


# ── POST /api/v1/watchlist/flights ────────────────────────────────────────────

class FlightWatchlistRequest(BaseModel):
    identifier: str
    origin: Optional[str] = None
    destination: Optional[str] = None
    scheduled_departure: Optional[str] = None
    scheduled_arrival: Optional[str] = None
    auto_remove_at: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "api"
    # 2026-07-22: hex_id/registration were already columns on
    # watchlist_entries (schema v18) and already read by
    # poller._check_flight_airplanes_live's identity-mismatch check --
    # but this endpoint never exposed a way to *set* them on add, so
    # every transient entry ever created here had expected_hex=None.
    # Combined with `identifier` never being normalized to an ICAO
    # callsign (airplanes.live's callsign endpoint wants "AAL2773", not
    # the IATA-style "AA2773" callers were passing), this meant
    # transient flight entries could silently never resolve on
    # airplanes.live at all -- they'd fall through to the weaker
    # schedule-inference fallback while permanent entries (manually
    # pre-formatted with correct ICAO identifiers in
    # permanent_flights.json) resolved fine. Found 2026-07-22 when the
    # operator noticed transient flight-alerts were mostly missing.
    hex_id: Optional[str] = None
    registration: Optional[str] = None
    # 2026-10-13: FIDS (GET /api/v1/fids/...) and flight-hifi-track call the
    # airframe "tail"; a body carrying {"tail": ...} was silently dropped by
    # pydantic (extra keys are ignored) and stored registration=None. ~~Accepted
    # as an alias of `registration` (registration wins if both are given).~~
    # 2026-10-18 (operator, gate batch): NOT stored. "tail" is FIDS's name for
    # the field, and this alias was the channel through which a FIDS tail could
    # become a stored registration (tails are SWIM-only). The field is still
    # declared so a body carrying it is answered with `ignored_fields: ["tail"]`
    # instead of being dropped silently.
    tail: Optional[str] = None
    # 2026-12-21 (operator): the source families whose MILESTONE pushes this watch takes, for
    # example ["tbfm"] (common.milestone_sources.FAMILIES). Omitted = every source on a new watch,
    # and the stored value kept on a refresh (a POST of the same id); ["all"] resets it.
    # Identity queueing, binding, expiry, cancellations and diversions are never filtered.
    milestone_sources: Optional[List[str]] = None


def _milestone_sources_or_400(value) -> list[str] | None:
    from common import milestone_sources
    try:
        return milestone_sources.normalize(value)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/flights", status_code=201)
async def add_flight_watchlist(
    body: FlightWatchlistRequest,
    tier: Tier = Depends(require_admin("watchlist.flight.add")),
) -> JSONResponse:
    """Add a transient flight watchlist entry. Admin required."""
    report_usage("watch_add_flight")   # licence key phase 1 (2026-12-24): report only, never blocks
    ident = body.identifier.strip().upper()
    if not ident:
        raise HTTPException(400, "identifier is required")
    wanted_sources = _milestone_sources_or_400(body.milestone_sources)

    entry_id = _make_id("flight", ident, body.scheduled_departure)
    now = _now_iso()

    # 2026-07-28: auto-resolve tail -> hex whenever a registration is given
    # and no hex_id was supplied directly. Same dual-registry logic as
    # GET /api/v1/aircraft/{identifier} (FAA authoritative for US N-numbers,
    # OpenSky fallback/cross-check) -- operator request: "for FDPS departures
    # with tail numbers let's always resolve it" so a provisional tail
    # doesn't sit un-trackable on airplanes.live just because nobody
    # remembered to look it up by hand.
    resolved_hex_id = (body.hex_id or "").strip() or None
    resolved_registration = (body.registration or "").strip().upper() or None   # never body.tail (2026-10-18)
    if resolved_registration and not resolved_hex_id:
        try:
            faa_rec = db.faa_lookup_by_n_number(resolved_registration)
            osky_rec = db.opensky_lookup_by_registration(resolved_registration)
            faa_hex = (faa_rec.get("mode_s_hex") or "").lower() if faa_rec else None
            osky_hex = (osky_rec.get("icao24") or "").lower() if osky_rec else None
            resolved_hex_id = faa_hex or osky_hex or None
        except Exception:
            # Registry lookup is a nice-to-have at add time, never block
            # the watchlist add itself if it errors.
            resolved_hex_id = None

    # 2026-07-27: cross-check FDPS (FAA FIXM flight-plan feed, see
    # /api/v1/flightplan/{callsign}) for this callsign. If the caller didn't
    # supply origin/destination, backfill from FDPS's filed flight plan
    # rather than leaving the entry with no route at all -- this is the
    # FAA's own filed plan, not a guess. Never overwrites an origin/
    # destination the caller actually supplied.
    #
    # 2026-07-28: get_flight_plan_by_callsign() only matches on the airline
    # code embedded in `ident` itself -- for a codeshare/regional-operated
    # flight (e.g. "UAL4044" marketed by United, actually flown as "ASH4044"
    # by Mesa/United Express) FDPS carries the record under the OPERATING
    # carrier's code, so the direct-identifier lookup silently returns None
    # even though FAA absolutely has a live flight plan for this flight.
    # Fall back to a flight_num (+ origin, if known) match across all
    # carriers when the direct lookup misses -- this is what actually
    # caught ASH4044/ASH4056 for UAL4044/UAL4056 during manual checking.
    # 2026-11-29 (operator: every add checks the operating carrier, not just the
    # marketing number): THIS leg's plan across every identity first --
    # codeshare links both ways and the regional partners, same occurrence and
    # route (fdps_predeparture.leg_plan). The old order below only tried the
    # operating carrier when the marketing number had no plan at all, so another
    # day's plan under the marketing number hid the operating one.
    operating_callsign = None
    operating_relation = None
    fdps_plan = None
    try:
        from common.fdps_predeparture import leg_plan
        _leg = leg_plan({"id": entry_id, "identifier": ident,
                         "origin": (body.origin or "").strip().upper() or None,
                         "destination": (body.destination or "").strip().upper() or None,
                         "scheduled_departure": body.scheduled_departure}, ident)
    except Exception:
        _leg = None
    if _leg:
        _leg_cs, operating_relation, fdps_plan = _leg
        operating_callsign = _leg_cs if _leg_cs != ident else None
    if not fdps_plan:
        fdps_plan = db.get_flight_plan_by_callsign(ident)
    # 2026-10-05: a marketed number (AC8825 / UA8366) resolves through
    # codeshare_map to its operating flight (JZA825) before the blind
    # flight-number fallback below, which can never match an offset number.
    if not fdps_plan:
        try:
            operating_callsign = db.resolve_operating_callsign(ident)
            if operating_callsign:
                fdps_plan = db.get_flight_plan_by_callsign(operating_callsign)
        except Exception:
            operating_callsign = None
    if not fdps_plan:
        fallback_origin = (body.origin or "").strip().upper() or None
        fdps_plan = db.get_flight_plan_by_flight_num(ident, origin=fallback_origin)
    fdps_origin = (fdps_plan or {}).get("origin")
    fdps_dest = (fdps_plan or {}).get("destination")

    # 2026-10-13 (wl-flight-ual4520-20261011 stored registration=None): the
    # only path that ever set registration was the caller's own body field,
    # so three common adds lost it --
    #   1. a hex-only add (the caller had the ADS-B hex, not the tail): the
    #      tail was never reverse-resolved from the registries;
    #   2. a body using "tail" (FIDS's name for it): dropped by pydantic;
    #   3. no identity at all, while the FAA flight plan found above (the
    #      operating GJS4520 plan, via codeshare_map) carried both the hex
    #      and the registration -- discarded.
    # (2) is the `tail` alias above. Here: fill from the FAA plan when the
    # caller supplied nothing and the plan is THIS leg (its origin does not
    # contradict the caller's; only the direct/codeshare lookups carry
    # hex/registration -- the blind flight-number fallback never does), then
    # reverse-resolve a missing tail from the hex. A caller-supplied value
    # is never overwritten.
    # 2026-10-21: "this leg" also requires the plan to be TODAY's
    # (_fdps_plan_is_current_leg / FDPS_IDENTITY_FRESH_WINDOW_S) -- a stale
    # plan for the same number carries a different airframe. No fresh plan
    # -> leave hex/registration empty (hex-pending; the poller resolves it
    # later from SWIM). Never filled from FIDS.
    # 2026-11-04: the +/-18 h window alone let an EARLY add with no schedule
    # take yesterday afternoon's plan; the plan must also fit the watch's
    # dated occurrence (flight_instance.fdps_plan_occurrence_rejection).
    fdps_identity = False
    if fdps_plan and not resolved_hex_id and not resolved_registration:
        from common.flight_instance import airports_agree
        from common.flight_instance import fdps_plan_occurrence_rejection as fi_occurrence_rejection
        if airports_agree(body.origin, fdps_origin) is not False and \
                _fdps_plan_is_current_leg(fdps_plan, body.scheduled_departure) and \
                fi_occurrence_rejection({"id": entry_id, "scheduled_departure": body.scheduled_departure},
                                        fdps_plan) is None and \
                (fdps_plan.get("hex") or fdps_plan.get("registration")):
            resolved_hex_id = (fdps_plan.get("hex") or "").lower() or None
            resolved_registration = (fdps_plan.get("registration") or "").upper() or None
            fdps_identity = True
    if resolved_hex_id and not resolved_registration:
        if fdps_plan and (fdps_plan.get("hex") or "").lower() == resolved_hex_id.lower():
            resolved_registration = (fdps_plan.get("registration") or "").upper() or None
        if not resolved_registration:
            from common.flight_instance import registration_for_hex
            resolved_registration = registration_for_hex(resolved_hex_id)
    if resolved_registration and not resolved_hex_id and fdps_plan and \
            (fdps_plan.get("registration") or "").upper() == resolved_registration:
        resolved_hex_id = (fdps_plan.get("hex") or "").lower() or None
    # "Confirmed" means FAA's own feed shows this exact flight as actively
    # filed/moving right now -- "proposed" (not yet filed), "cancelled",
    # "dropped", or no record at all are all fdps_confirmed=False, just
    # with a different reason visible in last_fdps_status.
    fdps_confirmed = bool(fdps_plan) and fdps_plan.get("status") == "active"

    # 2026-07-28 (codeshare_map Phase 1): the flight_num fallback above only
    # fires when the direct callsign lookup missed -- which means, whenever
    # it DOES find a plan, FDPS just confirmed this physical flight is filed
    # under a different carrier code than the marketing identifier the
    # caller gave us. That's a live, real-world marketing<->operating
    # confirmation -- record it instead of discarding it, so the mapping
    # accumulates on its own from ordinary dispatch use.
    if fdps_plan:
        _mkt_match = re.match(r"^([A-Za-z]+)(\d+[A-Za-z]?)$", ident.strip())
        if _mkt_match:
            _marketing_carrier, _marketing_num = _mkt_match.group(1).upper(), _mkt_match.group(2)
            _operating_carrier = (fdps_plan.get("airline") or "").upper() or None
            # A reverse match (the caller gave the operating number and the plan sits
            # under a marketing code) must never be learned backwards.
            if _operating_carrier and _operating_carrier != _marketing_carrier and \
                    operating_relation not in ("codeshare_reverse", "partner_fallback_marketing"):
                try:
                    db.upsert_codeshare_mapping(
                        marketing_carrier=_marketing_carrier,
                        marketing_flight_num=_marketing_num,
                        operating_carrier=_operating_carrier,
                        operating_flight_num=fdps_plan.get("flight_num"),
                        origin=fdps_origin,
                        destination=fdps_dest,
                        source=("leg_plan_" + operating_relation) if operating_relation else "fdps_fallback_match",
                    )
                except Exception:
                    pass

    # 2026-12-13 (a private-aircraft watch stored origin MYNN): the route fill used ANY plan found, with none of the
    # identity fill's checks -- a 11-08 MYNN->MYAM plan filled the origin of a watch the caller sent to KIAD, and a
    # wrong origin makes the real leg's plan fail the both-airports-agree match. The plan fills a missing airport only
    # when it is THIS leg: current, fits the dated occurrence, and neither airport contradicts the caller's.
    route_fill_ok = False
    if fdps_plan:
        try:
            from common.flight_instance import airports_agree as _agree
            from common.flight_instance import fdps_plan_occurrence_rejection as _occ_rej
            route_fill_ok = (_fdps_plan_is_current_leg(fdps_plan, body.scheduled_departure)
                             and _occ_rej({"id": entry_id, "scheduled_departure": body.scheduled_departure},
                                          fdps_plan) is None
                             and _agree(body.origin, fdps_origin) is not False
                             and _agree(body.destination, fdps_dest) is not False)
        except Exception:
            route_fill_ok = False
    fill_origin = fdps_origin if route_fill_ok else None
    fill_dest = fdps_dest if route_fill_ok else None

    entry = {
        "id": entry_id,
        "entry_type": "flight",
        "tier": "transient",
        "identifier": ident,
        "origin": (body.origin or "").upper() or fill_origin or None,
        "destination": (body.destination or "").upper() or fill_dest or None,
        "route_name": None,
        "scheduled_departure": body.scheduled_departure,
        "scheduled_arrival": body.scheduled_arrival,
        "auto_remove_at": body.auto_remove_at or _default_auto_remove_at(
            body.scheduled_arrival, buffer_hours=6.0),
        "added_at": now,
        "added_by": body.added_by,
        "notes": body.notes,
        "hex_id": resolved_hex_id,
        "registration": resolved_registration,
        "last_event_at": None,
        "last_event_summary": None,
        # None = not given (a refresh keeps the stored filter); [] never reaches here
        "milestone_sources": (wanted_sources or ["all"]) if body.milestone_sources is not None else None,
    }
    db.upsert_watchlist_entry(entry)
    if fdps_identity:
        # provenance: this identity came from the FAA flight plan, not the caller
        db.set_watchlist_identity(entry_id, hex_id=resolved_hex_id,
                                  registration=resolved_registration, source="fdps")

    # Persist the FDPS read at add-time (previously response-only, see
    # docstring on update_watchlist_fdps_confirmation for why this matters --
    # a GET on this entry a minute later used to show no trace of what FDPS
    # said when it was added).
    fdps_status_value = (fdps_plan or {}).get("status")
    db.update_watchlist_fdps_confirmation(entry_id, fdps_status_value, now)

    # 2026-10-05: a watch added mid-flight learns the departure it missed from
    # TFMS (departure side only; see shared.watchlist.seed_departure_phase_from_tfms).
    try:
        from shared.watchlist import seed_departure_phase_from_tfms
        seeded_phase = seed_departure_phase_from_tfms(entry)
    except Exception:
        seeded_phase = None

    origin = entry["origin"] or ""
    dest = entry["destination"] or ""
    route = f"{origin}→{dest}" if origin or dest else ""
    expire_str = ""
    if body.auto_remove_at:
        try:
            exp = datetime.fromisoformat(body.auto_remove_at.replace("Z", "+00:00"))
            expire_str = f" — auto-expire {exp.strftime('%H:%M')} UTC"
        except ValueError:
            expire_str = f" — auto-expire {body.auto_remove_at}"

    # 2026-07-27: hex_id/registration have been real columns (and real
    # request fields, see FlightWatchlistRequest above) since the
    # 2026-07-22 fix, but this notification never surfaced them -- the
    # "Watching <ident>" push looked identical whether or not the caller
    # supplied a hex, so there was no quick glance confirmation of which
    # physical airframe got matched. Found 2026-07-27 when the operator
    # noticed the watchlist-add push for UAL2670 had no hex in it.
    id_tag = f" [{entry['hex_id']}]" if entry["hex_id"] else ""
    reg_tag = f" {entry['registration']}" if entry["registration"] else ""
    # 2026-07-28: plain yes/no FDPS tag on the push itself, not just buried
    # in the API response -- operator request, so it is glanceable on the
    # phone the moment the watchlist-add push lands, same as the hex tag.
    fdps_tag = " FDPS:Y" if fdps_confirmed else " FDPS:N"

    # 2026-10-20: watch-keyed topic (shared.watch_topic). A transient add is never a
    # bellwether, so this stays flight-alerts; the helper keeps every site on one rule.
    # 2026-11-18 (operator, UA4006 SAV-IAD): no verified airframe yet -> the one push at
    # creation says so ("QUEUED ... awaiting tail confirmation", p3 through the parity gate)
    # instead of a "Watching" push that looks like any other; shared.pending_identity then
    # runs the pre-departure checks until it binds, expires or departs.
    from shared import pending_identity
    identity_state = pending_identity.identity_state(entry)
    if identity_state == pending_identity.PENDING:
        try:
            # "plan filed" only when the plan found is this leg's (it just carried no airframe).
            # 2026-11-21: same occurrence AND same route -- the day's ORD-KDJT inbound plan counted as
            # "plan filed" for a KDJT-KIAD watch of the same number (UA2072). With a plan, the push
            # carries the leg's proposed departure.
            plan_filed = pending_identity.plan_is_this_leg(
                {**entry, "id": entry_id, "scheduled_departure": body.scheduled_departure}, fdps_plan)
            proposed = pending_identity.proposed_departure(entry, fdps_plan if plan_filed else None)
            pending_identity.queued_push(entry, plan_filed=plan_filed, proposed=proposed)
        except Exception as e:  # never block the add on the push
            import logging
            logging.getLogger(__name__).warning("watchlist add %s: queued push failed: %s", entry_id, e)
    else:
        from shared.watch_topic import topic_for_entry
        _fire_ntfy_dual(
            domain_topic=topic_for_entry(entry, "flight"),
            title=f"Watching {ident}{id_tag} {route}",
            detail_body=f"Flight {ident}{id_tag}{reg_tag} {route} added to watchlist{expire_str}{fdps_tag}",
            dispatch_body=f"Watchlist: {ident}{id_tag} added (transient){fdps_tag}",
            priority=2,
        )

    response = dict(entry)
    # the filter as stored (a refresh with no value keeps the earlier one); None = every source
    response["milestone_sources"] = _stored_milestone_sources(entry_id)
    response["identity_state"] = identity_state
    if identity_state == pending_identity.PENDING:
        response["queued_at"] = entry["added_at"]
    if body.tail:
        response["ignored_fields"] = ["tail"]
    response["fdps_confirmed"] = fdps_confirmed
    response["oooi_phase_seeded"] = seeded_phase
    response["operating_callsign"] = operating_callsign
    response["operating_relation"] = operating_relation
    if fdps_plan:
        response["fdps_detail"] = {
            "aircraft_type": fdps_plan.get("aircraft_type"),
            "status": fdps_plan.get("status"),
            "origin_used": fill_origin is not None and not body.origin,
            "destination_used": fill_dest is not None and not body.destination,
        }

    # 2026-08-20: real (not proxied) on-time departure/arrival history for
    # this flight number, from actual TFMS-reported airline OOOI times vs.
    # TFMS's originalDeparture/originalArrival -- see
    # db.get_flight_ontime_history()'s docstring. Only ever non-empty for a
    # flight number that has itself been watchlisted before (TFMS OOOI
    # capture is watchlist-gated, same as the rest of tfms_parser.py) --
    # "insufficient_data" is the honest, expected state for a
    # never-before-watched flight number or one added before 2026-08-20,
    # not a bug or a sign the flight isn't operating.
    _m = re.match(r"^([A-Za-z]+)(\d+[A-Za-z]?)$", ident)
    if _m:
        try:
            response["ontime_history_14d"] = db.get_flight_ontime_history(
                _m.group(1), _m.group(2), days=14)
        except Exception:
            # Never block the watchlist add itself if this errors -- same
            # philosophy as the tail->hex resolution above.
            response["ontime_history_14d"] = {"insufficient_data": True}

    return JSONResponse(response, status_code=201)


def _stored_milestone_sources(entry_id: str) -> list[str] | None:
    try:
        e = next((x for x in db.get_watchlist_entries(entry_type="flight") if x["id"] == entry_id), None)
    except Exception:
        return None
    return (e or {}).get("milestone_sources")


# ── POST /api/v1/watchlist/trains ─────────────────────────────────────────────

class TrainWatchlistRequest(BaseModel):
    identifier: str
    route_name: Optional[str] = None
    origin: Optional[str] = None
    destination: Optional[str] = None
    scheduled_departure: Optional[str] = None
    scheduled_arrival: Optional[str] = None
    auto_remove_at: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "api"


@router.post("/trains", status_code=201)
async def add_train_watchlist(
    body: TrainWatchlistRequest,
    tier: Tier = Depends(require_admin("watchlist.train.add")),
) -> JSONResponse:
    """Add a transient train watchlist entry. Admin required."""
    report_usage("watch_add_train")   # licence key phase 1 (2026-12-24): report only, never blocks
    ident = body.identifier.strip()
    if not ident:
        raise HTTPException(400, "identifier is required")

    entry_id = _make_id("train", ident, body.scheduled_departure)
    now = _now_iso()
    entry = {
        "id": entry_id,
        "entry_type": "train",
        "tier": "transient",
        "identifier": ident,
        "origin": body.origin,
        "destination": body.destination,
        "route_name": body.route_name,
        "scheduled_departure": body.scheduled_departure,
        "scheduled_arrival": body.scheduled_arrival,
        "auto_remove_at": body.auto_remove_at or _default_auto_remove_at(
            body.scheduled_arrival, buffer_hours=3.0),
        "added_at": now,
        "added_by": body.added_by,
        "notes": body.notes,
        "last_event_at": None,
        "last_event_summary": None,
    }
    db.upsert_watchlist_entry(entry)

    route = body.route_name or ""
    origin = body.origin or ""
    dest = body.destination or ""
    route_str = f"{route} " if route else ""
    leg = f"{origin}→{dest}" if origin or dest else ""
    expire_str = ""
    if body.auto_remove_at:
        try:
            exp = datetime.fromisoformat(body.auto_remove_at.replace("Z", "+00:00"))
            expire_str = f" — auto-expire {exp.strftime('%H:%M')} UTC"
        except ValueError:
            expire_str = f" — auto-expire {body.auto_remove_at}"

    _fire_ntfy_dual(
        domain_topic="train-alerts",
        title=f"Watching {route_str}#{ident} {leg}",
        detail_body=f"Train {route_str}#{ident} {leg} added to watchlist{expire_str}",
        dispatch_body=f"Watchlist: {ident} added (transient)",
        priority=2,
    )

    return JSONResponse(entry, status_code=201)


# ── POST /api/v1/watchlist/vessels ────────────────────────────────────────────
# Stub, added 2026-07-21 per operator directive -- yachts/cruise ships,
# identified by MMSI (Maritime Mobile Service Identity, the AIS equivalent
# of a flight's hex). Mirrors the flight/train transient-add shape. Live
# AIS status checking (arrival/dead-sweep parity with flights/trains) is
# NOT wired yet -- this only covers add/store/list/permanent-sync. The
# standalone ais_watcher.py already exists and pulls MMSI matches off the
# local AIS-catcher feed but has never been connected to this watchlist API
# (its own docstring says so); that connection is a follow-up, not part of
# this stub.

class VesselWatchlistRequest(BaseModel):
    identifier: str  # MMSI, 9 digits
    origin: Optional[str] = None       # home port / departure port
    destination: Optional[str] = None  # destination port
    scheduled_arrival: Optional[str] = None
    auto_remove_at: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "api"


@router.post("/vessels", status_code=201)
async def add_vessel_watchlist(
    body: VesselWatchlistRequest,
    tier: Tier = Depends(require_admin("watchlist.vessel.add")),
) -> JSONResponse:
    """Add a transient vessel (yacht/cruise ship) watchlist entry by MMSI. Admin required."""
    report_usage("watch_add_vessel")   # licence key phase 1 (2026-12-24): report only, never blocks
    ident = body.identifier.strip()
    if not ident:
        raise HTTPException(400, "identifier (MMSI) is required")
    if not ident.isdigit() or len(ident) != 9:
        raise HTTPException(400, "identifier must be a 9-digit MMSI")

    entry_id = _make_id("vessel", ident)
    now = _now_iso()
    entry = {
        "id": entry_id,
        "entry_type": "vessel",
        "tier": "transient",
        "identifier": ident,
        "origin": body.origin,
        "destination": body.destination,
        "route_name": None,
        "scheduled_departure": None,
        "scheduled_arrival": body.scheduled_arrival,
        "auto_remove_at": body.auto_remove_at or _default_auto_remove_at(
            body.scheduled_arrival, buffer_hours=6.0),
        "added_at": now,
        "added_by": body.added_by,
        "notes": body.notes,
        "last_event_at": None,
        "last_event_summary": None,
    }
    db.upsert_watchlist_entry(entry)

    origin = body.origin or ""
    dest = body.destination or ""
    route = f"{origin}→{dest}" if origin or dest else ""

    _fire_ntfy_dual(
        domain_topic="vessel-alerts",
        title=f"Watching vessel MMSI {ident} {route}",
        detail_body=f"Vessel MMSI {ident} {route} added to watchlist",
        dispatch_body=f"Watchlist: vessel {ident} added (transient)",
        priority=2,
    )

    return JSONResponse(entry, status_code=201)


# ── DELETE /api/v1/watchlist/batch ────────────────────────────────────────────
# 2026-08-16 drift audit: this static-path route MUST be registered before the
# dynamic /{entry_id} route below. Starlette matches in registration order, so
# when /{entry_id} came first (it used to), DELETE /batch was captured by it as
# entry_id="batch" -> remove_watchlist_entry -> 404 "no entry 'batch'", and this
# handler was unreachable dead code. Moved above /{entry_id} to fix the shadow.

class BatchDeleteRequest(BaseModel):
    ids: List[str]


@router.delete("/batch", status_code=200)
async def remove_watchlist_batch(
    body: BatchDeleteRequest,
    tier: Tier = Depends(require_admin("watchlist.batch_remove")),
) -> JSONResponse:
    """Remove multiple watchlist entries by ID array. Admin required."""
    now = _now_iso()
    removed: list[str] = []
    not_found: list[str] = []

    for entry_id in body.ids:
        entry = db.delete_watchlist_entry(entry_id)
        if not entry:
            not_found.append(entry_id)
            continue
        db.insert_watchlist_history(
            entry_id=entry_id,
            entry_type=entry["entry_type"],
            identifier=entry["identifier"],
            event_type="manual_removed",
            event_summary="Batch removed via API",
            event_detail={"removed_by": "api", "batch": True},
            fired_at=now,
        )
        removed.append(entry_id)

    if removed:
        _fire_ntfy_dual(
            domain_topic="dispatch",
            title=f"Watchlist batch: {len(removed)} entr{'y' if len(removed) == 1 else 'ies'} removed",
            detail_body=f"Removed {len(removed)} watchlist entries",
            dispatch_body=f"Watchlist batch removed: {len(removed)} entries",
            priority=2,
        )

    return JSONResponse({
        "removed": removed,
        "not_found": not_found,
        "count": len(removed),
    })


# ── DELETE /api/v1/watchlist/{id} ─────────────────────────────────────────────

@router.delete("/{entry_id}", status_code=204)
async def remove_watchlist_entry(
    entry_id: str,
    tier: Tier = Depends(require_admin("watchlist.entry.remove")),
) -> None:
    """Remove a watchlist entry (either tier). Admin required."""
    entry = db.delete_watchlist_entry(entry_id)
    if not entry:
        raise HTTPException(404, f"Watchlist entry {entry_id!r} not found")

    now = _now_iso()
    db.insert_watchlist_history(
        entry_id=entry_id,
        entry_type=entry["entry_type"],
        identifier=entry["identifier"],
        event_type="manual_removed",
        event_summary="Manually removed via API",
        event_detail={"removed_by": "api"},
        fired_at=now,
    )

    ident = entry["identifier"]
    etype = entry["entry_type"]
    _REMOVE_TOPIC = {"flight": "flight-alerts", "train": "train-alerts",
                     "vessel": "vessel-alerts",
                     "drone": "drone-alerts"}   # (operator 2026-10-16): drone removals went to "dispatch" only
    # 2026-10-20 (operator): a bellwether's removal goes to bellwether-alerts
    # (shared.watch_topic; no dispatch copy). Read before the row is gone: the
    # deleted row returned above still carries tier + alert_topic.
    from shared.watch_topic import alert_topic_override
    _fire_ntfy_dual(
        domain_topic=alert_topic_override(entry) or _REMOVE_TOPIC.get(etype, "dispatch"),
        title=f"Watchlist: {ident} removed",
        detail_body=f"{etype.title()} {ident} removed from watchlist",
        dispatch_body=f"Watchlist: {ident} removed",
        priority=2,
    )


def _batch_operating(entry: dict, ident: str) -> tuple[str | None, str | None]:
    """(operating callsign, relation) for one batch item via fdps_predeparture.leg_plan,
    learning a forward marketing->operating link; (None, None) when no plan for this
    leg is on file yet (the pending-identity sweep and live binding keep checking)."""
    try:
        from common.fdps_predeparture import leg_plan
        leg = leg_plan(entry, ident)
    except Exception:
        return None, None
    if not leg:
        return None, None
    cs, rel, plan = leg
    m = re.match(r"^([A-Za-z]+)(\d+[A-Za-z]?)$", ident.strip())
    op_c = (plan.get("airline") or "").upper() or None
    if m and op_c and op_c != m.group(1).upper() and \
            rel not in ("codeshare_reverse", "partner_fallback_marketing"):
        try:
            db.upsert_codeshare_mapping(
                marketing_carrier=m.group(1).upper(), marketing_flight_num=m.group(2),
                operating_carrier=op_c, operating_flight_num=plan.get("flight_num"),
                origin=plan.get("origin"), destination=plan.get("destination"),
                source="leg_plan_" + rel)
        except Exception:
            pass
    return (cs if cs != ident else None), rel


# ── POST /api/v1/watchlist/flights/batch ──────────────────────────────────────

class FlightBatchItem(BaseModel):
    identifier: str
    origin: Optional[str] = None
    destination: Optional[str] = None
    scheduled_departure: Optional[str] = None
    scheduled_arrival: Optional[str] = None
    auto_remove_at: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "api"
    hex_id: Optional[str] = None  # see FlightWatchlistRequest, 2026-07-22
    registration: Optional[str] = None
    tail: Optional[str] = None  # ignored, never stored (2026-10-18), see FlightWatchlistRequest
    milestone_sources: Optional[List[str]] = None  # 2026-12-21, see FlightWatchlistRequest


class FlightBatchRequest(BaseModel):
    entries: List[FlightBatchItem]
    default_tier: str = "transient"


@router.post("/flights/batch", status_code=201)
async def add_flight_watchlist_batch(
    body: FlightBatchRequest,
    tier: Tier = Depends(require_admin("watchlist.flight.add_batch")),
) -> JSONResponse:
    """Add multiple transient flight watchlist entries. Admin required."""
    report_usage("watch_add_flight_batch")   # licence key phase 1 (2026-12-24): report only, never blocks
    now = _now_iso()
    added: list[dict] = []
    errors: list[str] = []

    for item in body.entries:
        ident = item.identifier.strip().upper()
        if not ident:
            errors.append("empty identifier skipped")
            continue
        try:
            from common import milestone_sources as _ms
            item_sources = _ms.normalize(item.milestone_sources)
        except ValueError as exc:
            errors.append(f"{ident}: {exc}")
            continue
        entry_id = _make_id("flight", ident, item.scheduled_departure)
        # 2026-10-13: same registration=None gap as the single add --
        # reverse-resolve a hex-only add from the local registries.
        # (2026-10-18: `tail` is no longer accepted as a registration.)
        item_hex = (item.hex_id or "").strip() or None
        item_reg = (item.registration or "").strip().upper() or None
        if item_hex and not item_reg:
            from common.flight_instance import registration_for_hex
            item_reg = registration_for_hex(item_hex)
        entry = {
            "id": entry_id,
            "entry_type": "flight",
            "tier": "transient",
            "identifier": ident,
            "origin": (item.origin or "").upper() or None,
            "destination": (item.destination or "").upper() or None,
            "route_name": None,
            "scheduled_departure": item.scheduled_departure,
            "scheduled_arrival": item.scheduled_arrival,
            "auto_remove_at": item.auto_remove_at or _default_auto_remove_at(
                item.scheduled_arrival, buffer_hours=6.0),
            "added_at": now,
            "added_by": item.added_by,
            "notes": item.notes,
            "hex_id": item_hex,
            "registration": item_reg,
            "last_event_at": None,
            "last_event_summary": None,
            "milestone_sources": (item_sources or ["all"]) if item.milestone_sources is not None else None,
        }
        # 2026-11-29: the batch add checks the operating carrier too (it checked
        # nothing before). The link is learned the same way as the single add, so
        # the live binding (shared.watchlist._watch_callsigns) can match it.
        op_cs, op_rel = _batch_operating(entry, ident)
        try:
            db.upsert_watchlist_entry(entry)
            added.append({**entry, "operating_callsign": op_cs, "operating_relation": op_rel,
                          "milestone_sources": _stored_milestone_sources(entry_id)})
        except Exception as e:
            errors.append(f"{ident}: {e}")

    if added:
        identifiers = ", ".join(e["identifier"] for e in added)
        _fire_ntfy_dual(
            domain_topic="flight-alerts",
            title=f"Watchlist batch: {len(added)} flight(s) added",
            detail_body=f"Added {len(added)} flight(s): {identifiers}",
            dispatch_body=f"Watchlist batch: {len(added)} flights added ({identifiers})",
            priority=2,
        )

    return JSONResponse(
        {"added": added, "count": len(added), "errors": errors},
        status_code=201,
    )


# ── POST /api/v1/watchlist/trains/batch ───────────────────────────────────────

class TrainBatchItem(BaseModel):
    identifier: str
    route_name: Optional[str] = None
    origin: Optional[str] = None
    destination: Optional[str] = None
    scheduled_departure: Optional[str] = None
    scheduled_arrival: Optional[str] = None
    auto_remove_at: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "api"


class TrainBatchRequest(BaseModel):
    entries: List[TrainBatchItem]
    default_tier: str = "transient"


@router.post("/trains/batch", status_code=201)
async def add_train_watchlist_batch(
    body: TrainBatchRequest,
    tier: Tier = Depends(require_admin("watchlist.train.add_batch")),
) -> JSONResponse:
    """Add multiple transient train watchlist entries. Admin required."""
    report_usage("watch_add_train_batch")   # licence key phase 1 (2026-12-24): report only, never blocks
    now = _now_iso()
    added: list[dict] = []
    errors: list[str] = []

    for item in body.entries:
        ident = item.identifier.strip()
        if not ident:
            errors.append("empty identifier skipped")
            continue
        entry_id = _make_id("train", ident, item.scheduled_departure)
        entry = {
            "id": entry_id,
            "entry_type": "train",
            "tier": "transient",
            "identifier": ident,
            "origin": item.origin,
            "destination": item.destination,
            "route_name": item.route_name,
            "scheduled_departure": item.scheduled_departure,
            "scheduled_arrival": item.scheduled_arrival,
            "auto_remove_at": item.auto_remove_at or _default_auto_remove_at(
                item.scheduled_arrival, buffer_hours=3.0),
            "added_at": now,
            "added_by": item.added_by,
            "notes": item.notes,
            "last_event_at": None,
            "last_event_summary": None,
        }
        try:
            db.upsert_watchlist_entry(entry)
            added.append(entry)
        except Exception as e:
            errors.append(f"{ident}: {e}")

    if added:
        identifiers = ", ".join(e["identifier"] for e in added)
        _fire_ntfy_dual(
            domain_topic="train-alerts",
            title=f"Watchlist batch: {len(added)} train(s) added",
            detail_body=f"Added {len(added)} train(s): {identifiers}",
            dispatch_body=f"Watchlist batch: {len(added)} trains added ({identifiers})",
            priority=2,
        )

    return JSONResponse(
        {"added": added, "count": len(added), "errors": errors},
        status_code=201,
    )


# ── POST /api/v1/watchlist/permanent/batch ────────────────────────────────────

class PermanentFlightItem(BaseModel):
    id: str
    identifier: str
    origin: Optional[str] = None
    destination: Optional[str] = None
    route_name: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "operator"


class PermanentTrainItem(BaseModel):
    id: str
    identifier: str
    route_name: Optional[str] = None
    origin: Optional[str] = None
    destination: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "operator"


class PermanentVesselItem(BaseModel):
    id: str
    identifier: str  # MMSI, 9 digits
    route_name: Optional[str] = None
    origin: Optional[str] = None
    destination: Optional[str] = None
    notes: Optional[str] = None
    added_by: str = "operator"


class PermanentBatchRequest(BaseModel):
    flights: List[PermanentFlightItem] = []
    trains: List[PermanentTrainItem] = []
    vessels: List[PermanentVesselItem] = []


def _merge_permanent_file(filename: str,
                          new_entries: list[dict]) -> tuple[int, int]:
    """
    Atomically merge new_entries into the permanent watchlist JSON file.
    Returns (added, skipped) counts.
    """
    path = PERMANENT_WATCHLIST_DIR / filename
    PERMANENT_WATCHLIST_DIR.mkdir(parents=True, exist_ok=True)

    if path.exists():
        try:
            existing_data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            existing_data = {"watchlist": []}
    else:
        existing_data = {"watchlist": []}

    watchlist: list[dict] = existing_data.get("watchlist", [])
    existing_ids = {e["id"] for e in watchlist if "id" in e}

    now_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    added = 0
    skipped = 0
    for entry in new_entries:
        if entry["id"] in existing_ids:
            skipped += 1
            continue
        entry.setdefault("added", now_date)
        watchlist.append(entry)
        existing_ids.add(entry["id"])
        added += 1

    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"watchlist": watchlist}, indent=2))
    os.replace(tmp, path)
    return added, skipped


@router.post("/permanent/batch", status_code=201)
async def add_permanent_watchlist_batch(
    body: PermanentBatchRequest,
    tier: Tier = Depends(require_admin("watchlist.permanent.add_batch")),
) -> JSONResponse:
    """
    Merge entries into permanent watchlist JSON files atomically.
    Existing entries (by id) are skipped — no duplicates, no overwrites.
    Admin required.
    """
    report_usage("watch_add_permanent_batch")   # licence key phase 1 (2026-12-24): report only, never blocks
    flight_dicts = [f.model_dump() for f in body.flights]
    train_dicts = [t.model_dump() for t in body.trains]
    vessel_dicts = [v.model_dump() for v in body.vessels]

    f_added = f_skipped = t_added = t_skipped = v_added = v_skipped = 0
    if flight_dicts:
        f_added, f_skipped = _merge_permanent_file("permanent_flights.json",
                                                    flight_dicts)
    if train_dicts:
        t_added, t_skipped = _merge_permanent_file("permanent_trains.json",
                                                    train_dicts)
    if vessel_dicts:
        v_added, v_skipped = _merge_permanent_file("permanent_vessels.json",
                                                    vessel_dicts)

    total_added = f_added + t_added + v_added
    if total_added:
        _fire_ntfy_dual(
            domain_topic="dispatch",
            title=f"Permanent watchlist: {total_added} entr{'y' if total_added == 1 else 'ies'} added",
            detail_body=(f"Permanent watchlist updated: {f_added} flight(s), "
                         f"{t_added} train(s), {v_added} vessel(s) added. "
                         f"{f_skipped + t_skipped + v_skipped} skipped (duplicates)."),
            dispatch_body=(f"Permanent watchlist: +{f_added} flights, "
                           f"+{t_added} trains, +{v_added} vessels"),
            priority=2,
        )

    return JSONResponse({
        "flights": {"added": f_added, "skipped": f_skipped},
        "trains": {"added": t_added, "skipped": t_skipped},
        "vessels": {"added": v_added, "skipped": v_skipped},
        "total_added": total_added,
    }, status_code=201)
