"""
web/routes/fids.py
------------------
Airport FIDS routes -- gate, terminal and baggage carousel ONLY.

2026-10-18 (operator, gate batch): FIDS never supplies a time, a status or a
tail. GET /{airport}/{flight} no longer returns status, scheduled, estimated,
remaining or tail (they came straight from MWAA's display); it stays a FIDS
diagnostic (a 404 when MWAA has no row is honest there). For a flight's gate
and baggage from every source, use GET /api/v1/flights/{ident}/assignments
(web/routes/assignments.py), which answers 200 even with FIDS down.

GET /api/v1/fids/{airport}           -- snapshot (arrivals/departures counts)
GET /api/v1/fids/{airport}/arrivals  -- SWIM-timed forward arrivals lookup
                                        (website tier removed 2026-10-19)
GET /api/v1/fids/{airport}/{flight}  -- single flight lookup, e.g. AA1557

Snapshot + single-flight routes: DCA, IAD only (website scrape).
Arrivals route: DCA, IAD, BWI, SWIM only. ~~(SWIM primary, website fallback
for DCA/IAD -- see common/flight_resolver.py for why BWI is SWIM-only).~~
(2026-10-19, operator: the FIDS published time no longer selects forward-window
rows; FIDS-only arrivals drop out.)
Tier 0 -- no auth required (same as /api/v1/weather).

NOTE ON ROUTE ORDER: /{airport}/arrivals must stay registered before
/{airport}/{flight} below -- FastAPI/Starlette matches path routes in
registration order, and "/DCA/arrivals" would otherwise be swallowed by
the single-flight route (treating "arrivals" as a flight number) since
both patterns match the same path shape.
"""

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse

from common.airport_fids import AIRPORTS, get_data, lookup_arrival
from auth.auth import resolve_withheld
from common import withheld
from common.flight_resolver import resolve_arrivals, SUPPORTED_HUB_AIRPORTS

router = APIRouter(prefix="/api/v1/fids", tags=["fids"])

# FIDS never supplies these (operator 2026-10-18).
FIDS_FORBIDDEN_FIELDS = ("status", "scheduled", "estimated", "remaining", "tail")


def _validate(airport: str) -> str:
    a = airport.upper()
    if a not in AIRPORTS:
        raise HTTPException(
            status_code=400,
            detail=f"airport must be one of: {', '.join(sorted(AIRPORTS))}",
        )
    return a


@router.get("/{airport}")
def fids_snapshot(airport: str) -> JSONResponse:
    """
    Feed health snapshot for an airport -- Tier 0.
    Returns arrival/departure counts and cache freshness.
    """
    airport = _validate(airport)
    data = get_data(airport)
    if data is None:
        raise HTTPException(status_code=503, detail=f"{airport} FIDS unavailable")
    return JSONResponse({
        "airport":          airport,
        "arrivals_count":   len(data.get("arrivals", [])),
        "departures_count": len(data.get("departures", [])),
        "ts":               datetime.utcnow().isoformat() + "Z",
    })


@router.get("/{airport}/arrivals")
def fids_arrivals(
    airport: str,
    carriers: Optional[str] = Query(
        default=None,
        description="Comma-separated IATA carrier codes, e.g. AA,UA (default: all carriers)",
    ),
    within_minutes: int = Query(
        default=90,
        ge=1,
        le=720,
        description="Forward-looking window in minutes",
    ),
    held=Depends(resolve_withheld),
) -> JSONResponse:
    """
    Layered arrivals lookup -- Tier 0.

    Source: FAA SWIM (flight_events table, ingest-populated), SWIM times only.
    ~~Fallback: MWAA airport-website FIDS scrape (DCA/IAD only)~~ (removed
    2026-10-19, operator: FIDS-only arrivals drop out of the forward list).

    Response includes "source_used" (swim/none) and a "note"
    explaining why, so callers can tell a genuinely-empty window apart
    from a missing-source situation.
    """
    a = airport.upper()
    if a not in SUPPORTED_HUB_AIRPORTS:
        raise HTTPException(
            status_code=400,
            detail=f"airport must be one of: {', '.join(SUPPORTED_HUB_AIRPORTS)}",
        )
    carrier_list = [c.strip() for c in carriers.split(",") if c.strip()] if carriers else None
    result = dict(resolve_arrivals(a, carrier_list, within_minutes))
    # 2026-12-08 (11-24 review, LADD exposure): the forward list named every SWIM arrival, withheld aircraft
    # included, to anonymous callers. Screened like /flightplan: holders see all (audited), others a count;
    # a lookup failure withholds the list (fail closed).
    try:
        kept, n_held = withheld.screen(held, "aircraft", list(result.get("results") or []))
    except withheld.WithheldUnavailable:
        kept, n_held = [], len(result.get("results") or [])
    result["results"] = kept
    if n_held:
        result["withheld"] = n_held
    return JSONResponse(result)


@router.get("/{airport}/{flight}")
def fids_flight(
    airport: str,
    flight: str,
    date: Optional[str] = Query(
        default=None,
        description="Date filter YYYY-MM-DD (default: today)",
        pattern=r"^\d{4}-\d{2}-\d{2}$",
    ),
) -> JSONResponse:
    """
    Gate + terminal + baggage carousel for a specific arrival -- Tier 0.

    flight = IATA carrier code + flight number, e.g. AA1557, UA928, DL404.

    Returns:
        airport, iata, flight_number, gate, terminal, baggage (carousel),
        dep_airport, dep_gate, dep_terminal
    (2026-10-18: status, scheduled, estimated, remaining and tail removed --
    FIDS is not a time, status or tail source.)
    """
    airport = _validate(airport)
    flight = flight.upper().strip()

    # Split alpha prefix from numeric suffix
    iata = ""
    number = ""
    for i, ch in enumerate(flight):
        if ch.isdigit():
            iata = flight[:i]
            number = flight[i:]
            break

    if not iata or not number:
        raise HTTPException(
            status_code=400,
            detail="flight must be carrier + number, e.g. AA1557 or UA928",
        )

    result = lookup_arrival(
        airport=airport,
        iata=iata,
        flight_number=number,
        date_str=date,
    )

    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"{flight} not found in {airport} FIDS"
                   + (f" for {date}" if date else ""),
        )

    # Belt and braces: whatever lookup_arrival() returns, these never leave the route.
    for k in FIDS_FORBIDDEN_FIELDS:
        result.pop(k, None)
    return JSONResponse(result)
