"""Notification centre (finished jobs, reminders, failures) - polled by the status bar."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update

from ..db import session_scope
from ..models import Notification
from ..security.auth import api_user

router = APIRouter()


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
    unread: bool = False, after: int = 0, limit: int = Query(30, ge=1, le=200), session=Depends(api_user)
):
    stmt = select(Notification).order_by(Notification.id.desc()).limit(limit)
    if unread:
        stmt = stmt.where(Notification.read.is_(False))
    if after:
        stmt = stmt.where(Notification.id > after)
    async with session_scope() as db:
        rows = (await db.execute(stmt)).scalars().all()
        unread_count = await db.scalar(select(func.count(Notification.id)).where(Notification.read.is_(False)))
    return {"items": [_serialize(row) for row in rows], "unread": unread_count or 0}


class ReadIn(BaseModel):
    ids: list[int] = Field(default_factory=list, max_length=500)
    all: bool = False


@router.post("/api/notifications/read")
async def mark_read(body: ReadIn, session=Depends(api_user)):
    async with session_scope() as db:
        stmt = update(Notification).values(read=True)
        if not body.all:
            stmt = stmt.where(Notification.id.in_(body.ids or [-1]))
        await db.execute(stmt)
    return {"ok": True}


@router.delete("/api/notifications")
async def clear_notifications(session=Depends(api_user)):
    async with session_scope() as db:
        await db.execute(delete(Notification).where(Notification.read.is_(True)))
    return {"ok": True}
