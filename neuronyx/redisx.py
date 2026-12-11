"""Shared async Redis client (redis.asyncio) and small JSON helpers."""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import BlockingConnectionPool, Redis

from .config import get_settings

_client: Redis | None = None
_pool: BlockingConnectionPool | None = None

PREFIX = "nyx:"


def key(*parts: object) -> str:
    return PREFIX + ":".join(str(p) for p in parts)


def get_redis() -> Redis:
    """One process-wide client on a *blocking* pool.

    redis-py 8 caps the default async pool at 100 connections and raises ``MaxConnectionsError`` when it is
    exhausted. Every open SSE tab holds a connection during its blocking XREAD and every worker during
    XREADGROUP, so under load we wait (bounded) for a free connection instead of failing the request.
    """
    global _client, _pool
    if _client is None:
        settings = get_settings()
        _pool = BlockingConnectionPool.from_url(
            settings.redis_url,
            max_connections=settings.redis_max_connections,
            timeout=20,
            decode_responses=False,
            health_check_interval=30,
            socket_connect_timeout=5,
            # redis-py 8 defaults to a 5 s read timeout, shorter than our blocking XREAD/XREADGROUP
            # calls (up to 15 s); a longer timeout keeps those blocking reads from erroring out.
            socket_timeout=60,
            socket_keepalive=True,
        )
        _client = Redis(connection_pool=_pool)
    return _client


async def close_redis() -> None:
    global _client, _pool
    if _client is not None:
        await _client.aclose()
    if _pool is not None:
        await _pool.disconnect()
    _client = None
    _pool = None


async def get_json(name: str) -> Any:
    raw = await get_redis().get(name)
    if raw is None:
        return None
    return json.loads(raw)


async def set_json(name: str, value: Any, ttl: int | None = None) -> None:
    payload = json.dumps(value, separators=(",", ":"), default=str)
    if ttl:
        await get_redis().set(name, payload, ex=ttl)
    else:
        await get_redis().set(name, payload)
