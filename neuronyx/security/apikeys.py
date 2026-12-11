"""API keys for the OpenAI-compatible endpoint (``/v1/*``).

Keys look like ``nyx_<43 url-safe chars>`` and are shown exactly once. Only an
HMAC-SHA256 (keyed with the app secret) is stored, so a database leak does not
reveal usable keys. Lookups are cached in Redis for a minute.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..models import ApiKey
from ..redisx import get_json, get_redis, key, set_json

KEY_PREFIX = "nyx_"


def generate_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(raw: str) -> str:
    secret = get_settings().secret_key.get_secret_value().encode()
    return hmac.new(secret, raw.encode(), hashlib.sha256).hexdigest()


def looks_like_key(raw: str) -> bool:
    if not raw.startswith(KEY_PREFIX) or not (20 <= len(raw) <= 120):
        return False
    body = raw[len(KEY_PREFIX):]
    return all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in body)


async def create_key(session: AsyncSession, name: str) -> tuple[ApiKey, str]:
    raw = generate_key()
    record = ApiKey(name=name.strip()[:80] or "unnamed", prefix=raw[:12], key_hash=hash_key(raw))
    session.add(record)
    await session.commit()
    return record, raw


async def revoke_key(session: AsyncSession, key_id: str) -> bool:
    record = await session.get(ApiKey, key_id)
    if record is None or record.revoked_at is not None:
        return False
    record.revoked_at = datetime.now(UTC)
    await session.commit()
    await get_redis().delete(key("apikey", record.key_hash))
    return True


async def authenticate(session: AsyncSession, raw: str) -> dict | None:
    """Return ``{"id", "name", "prefix"}`` for a valid, unrevoked key."""
    if not looks_like_key(raw):
        return None
    digest = hash_key(raw)
    cache_key = key("apikey", digest)
    cached = await get_json(cache_key)
    if cached == "revoked":
        return None
    if cached is None:
        record = (await session.execute(select(ApiKey).where(ApiKey.key_hash == digest))).scalar_one_or_none()
        if record is None or record.revoked_at is not None:
            await set_json(cache_key, "revoked", ttl=60)
            return None
        cached = {"id": record.id, "name": record.name, "prefix": record.prefix}
        await set_json(cache_key, cached, ttl=60)
    await session.execute(
        update(ApiKey)
        .where(ApiKey.id == cached["id"])
        .values(request_count=ApiKey.request_count + 1, last_used_at=datetime.now(UTC))
    )
    await session.commit()
    return cached
