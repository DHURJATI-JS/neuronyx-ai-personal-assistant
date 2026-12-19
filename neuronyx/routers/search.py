"""Semantic search across every conversation (chat, live voice, terminal, API), notes and memories."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import func, literal, or_, select

from ..core.paging import PageCursor, list_page
from ..db import session_scope
from ..llm.embeddings import EmbeddingUnavailable
from ..models import MemoryFact, Note
from ..security.auth import api_user, page_user
from ..services.memory import Hit, hybrid_search
from ..state import state
from ..templating import render

router = APIRouter()

MAX_HITS = 100  # how deep the fused ranking goes; "more results" ends here: refine the search instead
CONTENT_CHARS = 3000  # a result is a preview: the whole message is one click away


@router.get("/search")
async def search_page(request: Request, q: str = "", session=Depends(page_user)):
    return render(request, "search.html", page="search", title="search", query=q[:200])


def _result(hit: Hit) -> dict[str, Any]:
    return {**hit.as_dict(), "content": hit.content[:CONTENT_CHARS], "truncated": len(hit.content) > CONTENT_CHARS}


@router.get("/api/search")
async def search(
    q: str = Query(min_length=1, max_length=500),
    limit: int = Query(20, ge=1, le=MAX_HITS),
    cursor: PageCursor = None,
    exclude_conversation: int | None = None,
    session=Depends(api_user),
):
    """Best matches first. A fused ranking has no column to continue from and shifts with the number of candidates, so
    every page is cut from the same bounded ranking; its cursor is the position in it. Notes and memories (the five
    closest) come with the first page only."""
    q = q.replace("\x00", " ")
    hits, engine = await hybrid_search(q, limit=MAX_HITS, exclude_conversation=exclude_conversation)
    page = list_page(list(enumerate(hits)), lambda item: (item[0],), limit=limit, cursor=cursor, tag="search")
    notes: list[dict] = []
    facts: list[dict] = []
    answer = {"query": q, "engine": engine, "results": [_result(hit) for _, hit in page.items], "next_cursor": page.next_cursor}
    if cursor:
        return {**answer, "notes": notes, "facts": facts}
    body = func.left(Note.body, 300)
    try:
        vector = await state().embedder.embed_query(q)
        async with session_scope() as db:
            note_distance = Note.embedding.cosine_distance(vector)
            note_rows = (
                await db.execute(
                    select(Note.id, Note.title, body, (literal(1.0) - note_distance).label("sim"))
                    .where(Note.embedding.is_not(None))
                    .order_by(note_distance)
                    .limit(5)
                )
            ).all()
            fact_distance = MemoryFact.embedding.cosine_distance(vector)
            fact_rows = (
                await db.execute(
                    select(MemoryFact.id, MemoryFact.kind, MemoryFact.text, (literal(1.0) - fact_distance).label("sim"))
                    .where(MemoryFact.embedding.is_not(None), MemoryFact.dismissed.is_(False))
                    .order_by(fact_distance)
                    .limit(5)
                )
            ).all()
        notes = [{"id": r[0], "title": r[1], "body": r[2], "similarity": round(float(r[3]), 4)} for r in note_rows if r[3] >= 0.35]
        facts = [{"id": r[0], "kind": r[1], "text": r[2], "similarity": round(float(r[3]), 4)} for r in fact_rows if r[3] >= 0.35]
    except EmbeddingUnavailable:
        words = q[:100]
        async with session_scope() as db:
            found = or_(Note.title.icontains(words, autoescape=True), Note.body.icontains(words, autoescape=True))
            note_rows = (await db.execute(select(Note.id, Note.title, body).where(found).limit(5))).all()
        notes = [{"id": r[0], "title": r[1], "body": r[2], "similarity": None} for r in note_rows]
    return {**answer, "notes": notes, "facts": facts}
