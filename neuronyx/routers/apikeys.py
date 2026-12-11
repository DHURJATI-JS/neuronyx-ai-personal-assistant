"""Create, list and revoke API keys for the OpenAI-compatible endpoint."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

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
async def list_keys(session=Depends(api_user)):
    async with session_scope() as db:
        rows = (await db.execute(select(ApiKey).order_by(ApiKey.created_at.desc()).limit(200))).scalars().all()
    return {"keys": [key_json(r) for r in rows]}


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
