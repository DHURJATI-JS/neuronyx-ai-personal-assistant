"""Semantic search across every conversation (chat, live voice, terminal, API), notes and memories."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import literal, or_, select

from ..db import session_scope
from ..llm.embeddings import EmbeddingUnavailable
from ..models import MemoryFact, Note
from ..security.auth import api_user, page_user
from ..services.memory import hybrid_search
from ..state import state
from ..templating import render

router = APIRouter()


@router.get("/search")
async def search_page(request: Request, q: str = "", session=Depends(page_user)):
    return render(request, "search.html", page="search", title="search", query=q[:200])


@router.get("/api/search")
async def search(
    q: str = Query(min_length=1, max_length=500),
    limit: int = Query(20, ge=1, le=100),
    exclude_conversation: int | None = None,
    session=Depends(api_user),
):
    hits, engine = await hybrid_search(q, limit=limit, exclude_conversation=exclude_conversation)
    notes: list[dict] = []
    facts: list[dict] = []
    try:
        vector = await state().embedder.embed_query(q)
        async with session_scope() as db:
            note_distance = Note.embedding.cosine_distance(vector)
            note_rows = (
                await db.execute(
                    select(Note.id, Note.title, Note.body, (literal(1.0) - note_distance).label("sim"))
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
        notes = [{"id": r[0], "title": r[1], "body": r[2][:300], "similarity": round(float(r[3]), 4)} for r in note_rows if r[3] >= 0.35]
        facts = [{"id": r[0], "kind": r[1], "text": r[2], "similarity": round(float(r[3]), 4)} for r in fact_rows if r[3] >= 0.35]
    except EmbeddingUnavailable:
        pattern = f"%{q[:100]}%"
        async with session_scope() as db:
            note_rows = (
                await db.execute(select(Note.id, Note.title, Note.body).where(or_(Note.title.ilike(pattern), Note.body.ilike(pattern))).limit(5))
            ).all()
        notes = [{"id": r[0], "title": r[1], "body": r[2][:300], "similarity": None} for r in note_rows]
    return {"query": q, "engine": engine, "results": [hit.as_dict() for hit in hits], "notes": notes, "facts": facts}
