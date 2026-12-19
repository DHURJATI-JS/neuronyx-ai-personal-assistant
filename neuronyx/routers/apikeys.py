"""Create, list and revoke API keys for the OpenAI-compatible endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import defer

from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit, fetch_page
from ..db import get_session, session_scope
from ..models import ApiKey
from ..security import apikeys
from ..security.auth import api_user

router = APIRouter()


def key_json(record: ApiKey) -> dict:
    return {
        "id": record.id,
        "name": record.name,
        "prefix": record.prefix,
        "request_count": record.request_count,
        "created_at": record.created_at.isoformat(),
        "last_used_at": record.last_used_at.isoformat() if record.last_used_at else None,
        "revoked_at": record.revoked_at.isoformat() if record.revoked_at else None,
    }


@router.get("/api/apikeys")
async def list_keys(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    stmt = select(ApiKey).options(defer(ApiKey.key_hash))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [ApiKey.created_at.desc(), ApiKey.id.desc()], limit=limit, cursor=cursor)
    return {"keys": [key_json(r) for r in page.items], "next_cursor": page.next_cursor}


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


@router.post("/api/apikeys")
async def create_key(body: KeyIn, session=Depends(api_user), db=Depends(get_session)):
    record, raw = await apikeys.create_key(db, body.name)
    return {"key": raw, "record": key_json(record), "note": "Copy this key now - it will not be shown again."}


@router.delete("/api/apikeys/{key_id}")
async def revoke_key(key_id: str, session=Depends(api_user), db=Depends(get_session)):
    if not await apikeys.revoke_key(db, key_id):
        raise HTTPException(404, "key not found or already revoked")
    return {"ok": True}
