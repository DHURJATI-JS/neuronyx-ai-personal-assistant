"""Memory facts and context-aware suggestions ("You said you were sick earlier ...")."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select

from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit, fetch_page
from ..db import session_scope
from ..models import MemoryFact
from ..security.auth import api_user
from ..services import memory as memory_service

router = APIRouter()


@router.get("/api/suggestions")
async def suggestions(context: Literal["email", "chat", "doc"] = "chat", limit: int = Query(5, ge=1, le=12), session=Depends(api_user)):
    return {"context": context, "items": await memory_service.suggestions(context, limit)}


@router.get("/api/memory/facts")
async def facts(include_dismissed: bool = False, limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    """Newest first. ``stats`` counts every message, so only the first page carries it."""
    stmt = select(MemoryFact, MemoryFact.embedding.is_not(None))  # never the vectors themselves
    if not include_dismissed:
        stmt = stmt.where(MemoryFact.dismissed.is_(False))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [MemoryFact.created_at.desc(), MemoryFact.id.desc()], limit=limit, cursor=cursor)
    data = {
        "facts": [
            {
                "id": f.id,
                "kind": f.kind,
                "topic": f.topic,
                "text": f.text,
                "dismissed": f.dismissed,
                "created_at": f.created_at.isoformat(),
                "expires_at": f.expires_at.isoformat() if f.expires_at else None,
                "embedded": embedded,
            }
            for f, embedded in page.items
        ],
        "next_cursor": page.next_cursor,
    }
    if not cursor:
        data["stats"] = await memory_service.stats()
    return data


@router.post("/api/memory/facts/{fact_id}/dismiss")
async def dismiss(fact_id: int, session=Depends(api_user)):
    if not await memory_service.dismiss_fact(fact_id):
        raise HTTPException(404, "fact not found")
    return {"ok": True}
