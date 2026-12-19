"""Recycle bin API. Restoring is one click; permanent deletion requires the user to type DELETE.

There is deliberately no job, action kind or API-key route that can purge anything: only a signed-in
browser session (session cookie + CSRF token) with an explicit typed confirmation reaches these handlers.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..core import recycle as recycle_core
from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit, fetch_page
from ..db import session_scope
from ..models import RecycleItem
from ..security.auth import api_user

router = APIRouter()
CONFIRM_WORD = "DELETE"


@router.get("/api/recycle")
async def list_bin(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    """The first page also says how much is in the bin altogether (``total`` items, ``total_size`` bytes)."""
    columns = select(RecycleItem.id, RecycleItem.kind, RecycleItem.original_path, RecycleItem.size, RecycleItem.meta["folder"].as_boolean(), RecycleItem.deleted_at)
    async with session_scope() as db:
        page = await fetch_page(db, columns, [RecycleItem.deleted_at.desc(), RecycleItem.id.desc()], limit=limit, cursor=cursor)
        totals = {}
        if cursor is None:
            count, size = (await db.execute(select(func.count(RecycleItem.id), func.coalesce(func.sum(RecycleItem.size), 0)))).one()
            totals = {"total": count, "total_size": int(size)}
    items = [{"id": item_id, "kind": kind, "name": path.rsplit("/", 1)[-1], "original_path": path, "size": size, "folder": bool(folder),
              "deleted_at": deleted_at.isoformat()} for item_id, kind, path, size, folder, deleted_at in page.items]
    return {"items": items, "next_cursor": page.next_cursor, **totals}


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
        raise HTTPException(404 if "not found" in str(exc) else 409, str(exc)) from exc
    return {"ok": True}


@router.post("/api/recycle/empty")
async def empty(body: ConfirmIn, session=Depends(api_user)):
    if body.confirm != CONFIRM_WORD:
        raise HTTPException(400, f"emptying the bin needs the typed confirmation {CONFIRM_WORD}")
    return {"removed": await recycle_core.empty_bin()}
