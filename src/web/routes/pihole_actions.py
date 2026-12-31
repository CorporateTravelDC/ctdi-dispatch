"""web.routes.pihole_actions -- scoped Pi-hole action requests (2026-12-30, operator).

Each route is its own token scope, like the watchlist adds. A request is recorded here (202 + its id) and the root
applier (config/pihole-actions/applier.py) applies or refuses it after its own live checks. Read the outcome with
GET /api/v1/pihole/requests/{id}. common/pihole_requests.py has the actions and the rules.

2026-12-31 (operator): a change over the slice caps (50 a day or 10 an hour, every account together) answers 202 with
state awaiting-approval and its batch id. It applies only after a human GPG-signs and SSH-approves that batch
(scripts/slice-approve.sh sign BATCH; common/slice_overcap.py).

  POST /api/v1/pihole/check            pihole.read             how Pi-hole treats a name now
  GET  /api/v1/pihole/requests[/{id}]  pihole.read             the requests and their outcomes
  POST /api/v1/pihole/allow            pihole.allow.add        {domain, kind: exact|wild, reason}
  POST /api/v1/pihole/deny             pihole.deny.add         {domain, kind: exact|wild, reason}
  POST /api/v1/pihole/remove           pihole.rule.remove      {domain, kind, reason}: an agent-added rule only
  POST /api/v1/pihole/client-label     pihole.client.label     {client, label, reason}
  POST /api/v1/pihole/sanctions-exclude  pihole.sanctions.exclude.add  {domain, reason}: pushes and emails the operator
  GET  /api/v1/pihole/batches          pihole.read             over-cap batches waiting for a human's signed approval
  GET  /api/v1/pihole/pending          pihole.request.apply    the applier only
  POST /api/v1/pihole/requests/{id}/result  pihole.request.apply  the applier only
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from auth.auth import Tier, require_admin
from common import pihole_requests as phr

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/pihole")


def _actor(request: Request) -> str:
    return str(getattr(request.state, "token_label", "") or "unknown")[:80]


def _create(request: Request, action: str, body: dict) -> JSONResponse:
    try:
        fields = phr.validate(action, body or {})
        row = phr.create(_actor(request), fields)
    except phr.Refused as e:
        raise HTTPException(e.status, str(e)) from None
    if action == "sanctions.exclude.add":
        _push_exception(row)
    out = {"id": row["id"], "state": row["state"], "action": action, "read": f"/api/v1/pihole/requests/{row['id']}"}
    if row.get("batch_id"):
        out.update(batch=row["batch_id"], result=row["result"])
    return JSONResponse(out, status_code=202)


def _push_exception(row: dict) -> None:
    """Operator default 2026-12-30 (kept for the sanctions feed, 2026-12-31): an exclusion always tells the
    operator, by push and by email."""
    try:
        from common import platform_sentinels as ps
        ps.push("pihole_sanctions_exception",
                f"{row['actor']} asked to exclude {row['domain']} from the sanctions feed ({row['id']}). "
                f"Reason: {row['reason'] or 'none given'}",
                title="sanctions feed exclusion", priority=4, entity="pihole", email=True,
                detail={"request": row["id"]})
    except Exception as e:   # noqa: BLE001 -- the request stands; the applier records it too
        log.error("pihole: exception push failed (%s)", type(e).__name__)


@router.post("/check", status_code=202)
async def pihole_check(request: Request, body: dict = Body(...),
                       tier: Tier = Depends(require_admin("pihole.read"))) -> JSONResponse:
    return _create(request, "check", body)


@router.post("/allow", status_code=202)
async def pihole_allow(request: Request, body: dict = Body(...),
                       tier: Tier = Depends(require_admin("pihole.allow.add"))) -> JSONResponse:
    return _create(request, "allow.add", body)


@router.post("/deny", status_code=202)
async def pihole_deny(request: Request, body: dict = Body(...),
                      tier: Tier = Depends(require_admin("pihole.deny.add"))) -> JSONResponse:
    return _create(request, "deny.add", body)


@router.post("/remove", status_code=202)
async def pihole_remove(request: Request, body: dict = Body(...),
                        tier: Tier = Depends(require_admin("pihole.rule.remove"))) -> JSONResponse:
    return _create(request, "rule.remove", body)


@router.post("/client-label", status_code=202)
async def pihole_client_label(request: Request, body: dict = Body(...),
                              tier: Tier = Depends(require_admin("pihole.client.label"))) -> JSONResponse:
    return _create(request, "client.label", body)


@router.post("/sanctions-exclude", status_code=202)
async def pihole_sanctions_exclude(request: Request, body: dict = Body(...),
                                   tier: Tier = Depends(require_admin("pihole.sanctions.exclude.add"))) -> JSONResponse:
    return _create(request, "sanctions.exclude.add", body)


@router.get("/requests")
async def pihole_requests(limit: int = 50, state: str | None = None,
                          tier: Tier = Depends(require_admin("pihole.read"))) -> dict:
    if state and state not in phr.STATES:
        raise HTTPException(400, "state: " + ", ".join(phr.STATES))
    return {"requests": phr.listing(limit, state)}


@router.get("/requests/{rid}")
async def pihole_request(rid: str, tier: Tier = Depends(require_admin("pihole.read"))) -> dict:
    row = phr.get(rid)
    if row is None:
        raise HTTPException(404, "no such request")
    return row


@router.get("/batches")
async def pihole_batches(tier: Tier = Depends(require_admin("pihole.read"))) -> dict:
    from common import slice_overcap
    keep = ("id", "actor", "state", "created_at", "sealed_at", "approval_id")
    return {"batches": [{k: b[k] for k in keep} | {"changes": len(phr.batch_lines(b["id"]))}
                        for b in slice_overcap.listing(phr.SLICE)]}


@router.get("/pending")
async def pihole_pending(limit: int = 20, tier: Tier = Depends(require_admin("pihole.request.apply"))) -> dict:
    return {"requests": phr.pending(limit)}


@router.post("/requests/{rid}/result")
async def pihole_result(rid: str, body: dict = Body(...),
                        tier: Tier = Depends(require_admin("pihole.request.apply"))) -> dict:
    try:
        moved = phr.record_result(rid, str(body.get("state") or ""), str(body.get("result") or ""),
                                  body.get("detail") if isinstance(body.get("detail"), dict) else {})
    except phr.Refused as e:
        raise HTTPException(400, str(e)) from None
    if not moved:
        raise HTTPException(409, "not pending (already finished, or no such request)")
    return {"id": rid, "recorded": True}
