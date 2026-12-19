"""Notification centre (finished jobs, reminders, failures) - polled by the status bar."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update

from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit, fetch_page
from ..db import session_scope
from ..models import Notification
from ..security.auth import api_user

router = APIRouter()

MAX_ID = 2**31 - 1
BATCH = 5000  # rows per transaction of a change to all notifications


def _serialize(item: Notification) -> dict:
    return {
        "id": item.id,
        "kind": item.kind,
        "title": item.title,
        "body": item.body,
        "link": item.link,
        "read": item.read,
        "created_at": item.created_at.isoformat(),
    }


@router.get("/api/notifications")
async def list_notifications(
    unread: bool = False, after: int = Query(0, ge=0, le=MAX_ID), limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None,
    session=Depends(api_user)
):
    """Newest first. A poll passes the last id it has seen as ``after``; when more than one page came in since then,
    ``next_cursor`` is set and leads through the rest of them, down to ``after``."""
    stmt = select(Notification)
    if unread:
        stmt = stmt.where(Notification.read.is_(False))
    if after:
        stmt = stmt.where(Notification.id > after)
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [Notification.id.desc()], limit=limit, cursor=cursor)
        unread_count = await db.scalar(select(func.count(Notification.id)).where(Notification.read.is_(False)))
    return {"items": [_serialize(row) for row in page.items], "unread": unread_count or 0, "next_cursor": page.next_cursor}


async def _in_batches(change, *where) -> None:
    """Change everything that matches, in short transactions: walks up the ids, so no row is looked at twice."""
    last = 0
    while True:
        batch = select(Notification.id).where(*where, Notification.id > last).order_by(Notification.id).limit(BATCH)
        async with session_scope() as db:
            ids = (await db.execute(batch)).scalars().all()
            if not ids:
                return
            last = ids[-1]
            await db.execute(change.where(*where, Notification.id.between(ids[0], last)).execution_options(synchronize_session=False))


class ReadIn(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=500)
    all: bool = False
    up_to: int | None = Field(default=None, ge=0, le=MAX_ID)  # with ``all``: what came in after this one stays unread


@router.post("/api/notifications/read")
async def mark_read(body: ReadIn, session=Depends(api_user)):
    where = [Notification.read.is_(False)]
    if not body.all:
        where.append(Notification.id.in_(body.ids or [-1]))
    elif body.up_to is not None:
        where.append(Notification.id <= body.up_to)
    await _in_batches(update(Notification).values(read=True), *where)
    return {"ok": True}


@router.delete("/api/notifications")
async def clear_notifications(session=Depends(api_user)):
    await _in_batches(delete(Notification), Notification.read.is_(True))
    return {"ok": True}
