"""
web/routes/nas_map.py -- the NAS infrastructure map (spec v4 section 8; 2026-12-13).

GET /api/v1/nas/infra-map?hours=24&end=ISO
    Tier 1. hours 1..168 (7 days); end defaults to now and is never later than now. Returns places (airport,
    TRACON hull, centre boundary) with folded lines, severity and each place's unusual label, the unplaced list,
    national signals and events, vs_normal (breadth per kind against its 28-day percentiles, and the last 3 hours'
    drops and recoveries) and the one-sentence summary. Facility data only; no aircraft identifier. NASR
    reference data is cached for an hour (common.nasr.load_reference). Built by common.nas_map.build_map.
"""
from __future__ import annotations

import datetime as dt
from typing import Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse

from auth.auth import Tier, require_tier
from common import nas_map

router = APIRouter(tags=["nas"])


def _parse_end(end: Optional[str]) -> float | None:
    if not end:
        return None
    v = end.strip().replace("Z", "+00:00")
    t = dt.datetime.fromisoformat(v)
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.timestamp()


@router.get("/api/v1/nas/infra-map")
def nas_infra_map(
    hours: int = Query(24, ge=1, le=nas_map.MAX_HOURS),
    end: Optional[str] = Query(None, description="ISO 8601 end of the window (UTC if no offset); default now"),
    tier: Tier = Depends(require_tier(Tier.T1)),
) -> JSONResponse:
    try:
        end_ts = _parse_end(end)
    except ValueError:
        return JSONResponse({"detail": "end must be an ISO 8601 time, e.g. 2026-01-01T12:00:00Z"}, status_code=422)
    return JSONResponse(nas_map.build_map(hours, end_ts))
