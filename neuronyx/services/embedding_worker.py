"""Background loop that embeds every new message/fact/note/media item with EmbeddingGemma.

Rows are written without vectors (chat stays fast) and picked up here with
``FOR UPDATE SKIP LOCKED`` so several worker processes can share the load.
When the embedding server is down the loop backs off; rows keep a NULL vector
and are embedded once it is back (full-text search covers the gap).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import func, select, update

from ..db import session_scope
from ..llm.embeddings import EmbeddingUnavailable
from ..models import MediaItem, MemoryFact, Message, Note
from ..state import state

log = logging.getLogger("neuronyx.embed")

BATCH = 24


def _media_text(item: MediaItem) -> str:
    parts = [item.title, item.artist, item.category, " ".join(item.moods or []), " ".join(item.tags or []), item.description]
    return f"{item.kind}: " + " | ".join(part for part in parts if part)


async def embed_pending_batch() -> int:
    embedder = state().embedder
    total = 0
    async with session_scope() as db:
        rows = (
            await db.execute(
                select(Message.id, Message.content)
                .where(Message.embedding.is_(None), Message.status == "done", Message.role.in_(("user", "assistant")),
                       func.length(Message.content) > 1)
                .order_by(Message.id.desc())
                .limit(BATCH)
                .with_for_update(skip_locked=True)
            )
        ).all()
        if rows:
            vectors = await embedder.embed([row[1] for row in rows], kind="doc")
            now = datetime.now(UTC)
            await db.execute(update(Message), [{"id": row[0], "embedding": vec, "embedded_at": now} for row, vec in zip(rows, vectors)])
            total += len(rows)
    async with session_scope() as db:
        facts = (
            await db.execute(
                select(MemoryFact.id, MemoryFact.text).where(MemoryFact.embedding.is_(None)).limit(BATCH).with_for_update(skip_locked=True)
            )
        ).all()
        if facts:
            vectors = await embedder.embed([row[1] for row in facts], kind="doc")
            await db.execute(update(MemoryFact), [{"id": row[0], "embedding": vec} for row, vec in zip(facts, vectors)])
            total += len(facts)
    async with session_scope() as db:
        notes = (
            await db.execute(
                select(Note.id, Note.title, Note.body, Note.updated_at).where(Note.embedding.is_(None)).limit(BATCH).with_for_update(skip_locked=True)
            )
        ).all()
        if notes:
            vectors = await embedder.embed([f"{row[1]}\n{row[2]}" for row in notes], kind="doc")
            # hand updated_at back: indexing is not an edit, and the column's onupdate would move old notes to the top
            await db.execute(update(Note), [{"id": row[0], "embedding": vec, "updated_at": row[3]} for row, vec in zip(notes, vectors)])
            total += len(notes)
    async with session_scope() as db:
        media = (
            await db.execute(
                select(MediaItem).where(MediaItem.embedding.is_(None), MediaItem.trashed.is_(False)).limit(BATCH).with_for_update(skip_locked=True)
            )
        ).scalars().all()
        if media:
            vectors = await embedder.embed([_media_text(item) for item in media], kind="doc")
            await db.execute(update(MediaItem), [{"id": item.id, "embedding": vec} for item, vec in zip(media, vectors)])
            total += len(media)
    return total


async def embed_loop(stop: asyncio.Event) -> None:
    delay = 2.0
    while not stop.is_set():
        try:
            count = await embed_pending_batch()
            delay = 0.3 if count else 3.0
        except asyncio.CancelledError:
            raise
        except EmbeddingUnavailable as exc:
            log.info("embedding server unavailable (%s); retrying later", exc)
            delay = min(60.0, max(10.0, delay * 2))
        except Exception:
            log.exception("embedding batch failed")
            delay = 15.0
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass
