"""Planner pages and APIs (trips & tours, business problems, code projects, study, events)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import planner as planner_service
from ..services.planner import PlannerError
from ..templating import render

router = APIRouter()


@router.get("/planner")
async def planner_page(request: Request, plan: int | None = None, kind: str = "trip", session=Depends(page_user)):
    kind = kind if kind in planner_service.KINDS else "trip"
    return render(request, "planner.html", page="planner", title="planner", data={"plan": plan, "kind": kind})


@router.get("/api/plans")
async def list_plans(kind: Literal["trip", "business", "code", "study", "event"] | None = None,
                     limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    page = await planner_service.list_plans(kind, limit, cursor)
    return {"plans": page.items, "next_cursor": page.next_cursor}


class PlanIn(BaseModel):
    kind: Literal["trip", "business", "code", "study", "event"]
    request: dict[str, Any] = Field(default_factory=dict)


@router.post("/api/plans")
async def create_plan(body: PlanIn, session=Depends(api_user)):
    if len(body.request) > 40:
        raise HTTPException(422, "too many fields")
    limit = await hit("plans", limit=20, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "Too many plans at once - give the model a moment.", headers={"Retry-After": str(limit.reset_in)})
    try:
        return await planner_service.create_plan(body.kind, body.request)
    except PlannerError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@router.get("/api/plans/{plan_id}")
async def get_plan(plan_id: int, session=Depends(api_user)):
    plan = await planner_service.get_plan(plan_id)
    if plan is None:
        raise HTTPException(404, "plan not found")
    return plan


@router.delete("/api/plans/{plan_id}")
async def delete_plan(plan_id: int, session=Depends(api_user)):
    if not await planner_service.delete_plan(plan_id):
        raise HTTPException(404, "plan not found")
    return {"ok": True}


@router.post("/api/plans/{plan_id}/export")
async def export_plan(plan_id: int, session=Depends(api_user)):
    try:
        return await planner_service.export_docx(plan_id)
    except PlannerError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
