"""Recycle bin API. Restoring is one click; permanent deletion requires the user to type DELETE.

There is deliberately no job, action kind or API-key route that can purge anything: only a signed-in
browser session (session cookie + CSRF token) with an explicit typed confirmation reaches these handlers.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..core import recycle as recycle_core
from ..db import session_scope
from ..models import RecycleItem
from ..security.auth import api_user

router = APIRouter()
CONFIRM_WORD = "DELETE"


def item_json(item: RecycleItem) -> dict:
    return {
        "id": item.id,
        "kind": item.kind,
        "name": item.original_path.rsplit("/", 1)[-1],
        "original_path": item.original_path,
        "size": item.size,
        "folder": bool((item.meta or {}).get("folder")),
        "deleted_at": item.deleted_at.isoformat(),
    }


@router.get("/api/recycle")
async def list_bin(session=Depends(api_user)):
    async with session_scope() as db:
        rows = (await db.execute(select(RecycleItem).order_by(RecycleItem.deleted_at.desc()).limit(1000))).scalars().all()
        total = await db.scalar(select(func.coalesce(func.sum(RecycleItem.size), 0)))
    return {"items": [item_json(r) for r in rows], "total_size": int(total or 0)}


@router.post("/api/recycle/{item_id}/restore")
async def restore(item_id: int, session=Depends(api_user)):
    try:
        async with session_scope() as db:
            restored = await recycle_core.restore(db, item_id)
    except recycle_core.RecycleError as exc:
        raise HTTPException(404 if "not found" in str(exc) else 409, str(exc)) from exc
    return {"restored": restored}


class ConfirmIn(BaseModel):
    confirm: str = Field(default="", max_length=20)


@router.post("/api/recycle/{item_id}/purge")
async def purge(item_id: int, body: ConfirmIn, session=Depends(api_user)):
    if body.confirm != CONFIRM_WORD:
        raise HTTPException(400, f"permanent deletion needs the typed confirmation {CONFIRM_WORD}")
    try:
        async with session_scope() as db:
            await recycle_core.purge(db, item_id)
    except recycle_core.RecycleError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True}


@router.post("/api/recycle/empty")
async def empty(body: ConfirmIn, session=Depends(api_user)):
    if body.confirm != CONFIRM_WORD:
        raise HTTPException(400, f"emptying the bin needs the typed confirmation {CONFIRM_WORD}")
    async with session_scope() as db:
        ids = (await db.execute(select(RecycleItem.id))).scalars().all()
    removed = 0
    for item_id in ids:
        try:
            async with session_scope() as db:
                await recycle_core.purge(db, item_id)
            removed += 1
        except recycle_core.RecycleError:
            continue
    return {"removed": removed}
