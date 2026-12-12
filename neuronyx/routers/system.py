"""Health, service status (status-bar lights) and neofetch-style system info."""

from __future__ import annotations

import asyncio
import platform
import time
from typing import Any

import httpx
from fastapi import APIRouter, Depends
from sqlalchemy import func, select, text

from ..config import get_settings
from ..core.scanner import clamav_ping
from ..db import session_scope
from ..models import ApiKey, Character, Conversation, MediaItem, Message, Todo, WorkspaceFile
from ..redisx import get_json, get_redis, key, set_json
from ..security.auth import api_user
from ..services import tts as tts_service
from ..state import state

router = APIRouter()
VERSION = "1.0.0"


@router.get("/healthz")
async def healthz():
    return {"ok": True}


async def _http_ok(url: str, timeout: float = 3.0) -> bool:
    if not url:
        return False
    try:
        resp = await state().http.get(url, timeout=httpx.Timeout(timeout, connect=1.5))
        return resp.status_code < 500
    except httpx.HTTPError:
        return False


async def collect_status() -> dict[str, Any]:
    settings = get_settings()
    app_state = state()

    async def db_ok() -> bool:
        try:
            async with session_scope() as db:
                await db.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def redis_ok() -> bool:
        try:
            return bool(await get_redis().ping())
        except Exception:
            return False

    (providers, embed, kokoro, clone, stt, clam, database, cache) = await asyncio.gather(
        app_state.router.status(),
        app_state.embedder.ping(),
        _http_ok(settings.kokoro_base_url.rstrip("/") + "/audio/voices"),
        tts_service.clone_health(),  # NEURONYX's own GPU voice server counts as up while it sleeps (starts on demand)
        _http_ok(settings.stt_url.rstrip("/") + "/health") if settings.stt_url else asyncio.sleep(0, result=False),
        clamav_ping(),
        db_ok(),
        redis_ok(),
    )
    pool = app_state.pool
    return {
        "version": VERSION,
        "uptime_s": int(time.time() - app_state.started_at),
        "providers": providers,
        "services": {
            "embeddings": embed,
            "kokoro": kokoro,
            "voice_clone": clone,
            "stt": stt,
            "clamav": clam,
            "postgres": database,
            "redis": cache,
            "smtp": settings.smtp_configured,
            "imap": settings.imap_configured,
        },
        "workers": {
            "count": pool.concurrency if pool else 0,
            "active": len(pool.active) if pool else 0,
            "running": sorted(set(pool.active.values())) if pool else [],
        },
        "routing": {"general": settings.general_chain, "code": settings.coding_chain},
    }


_refreshing: set[str] = set()


async def _refresh_status(cache_key: str) -> dict[str, Any]:
    data = await collect_status()
    await set_json(cache_key, {"at": time.time(), "data": data}, ttl=600)
    return data


async def status_snapshot(fresh: bool = False) -> dict[str, Any]:
    """Stale-while-revalidate: probes run at most once per 8 s; concurrent callers get the cached copy."""
    cache_key = key("status")
    cached = None if fresh else await get_json(cache_key)
    if cached is not None:
        if time.time() - cached.get("at", 0) > 8:
            lock = key("status", "lock")
            if await get_redis().set(lock, b"1", nx=True, ex=15) and cache_key not in _refreshing:
                _refreshing.add(cache_key)
                task = asyncio.create_task(_refresh_status(cache_key))
                task.add_done_callback(lambda _t: _refreshing.discard(cache_key))
        return cached["data"]
    return await _refresh_status(cache_key)


@router.get("/api/system/status")
async def system_status(fresh: bool = False, session=Depends(api_user)):
    return await status_snapshot(fresh)


@router.get("/api/system/neofetch")
async def neofetch(session=Depends(api_user)):
    settings = get_settings()
    async with session_scope() as db:
        row = (
            await db.execute(
                select(
                    select(func.count(Conversation.id)).scalar_subquery(),
                    select(func.count(Message.id)).scalar_subquery(),
                    select(func.count(Message.id)).where(Message.embedding.is_not(None)).scalar_subquery(),
                    select(func.count(Character.id)).scalar_subquery(),
                    select(func.count(MediaItem.id)).where(MediaItem.trashed.is_(False)).scalar_subquery(),
                    select(func.count(WorkspaceFile.id)).where(WorkspaceFile.trashed.is_(False)).scalar_subquery(),
                    select(func.count(Todo.id)).where(Todo.done.is_(False)).scalar_subquery(),
                    select(func.count(ApiKey.id)).where(ApiKey.revoked_at.is_(None)).scalar_subquery(),
                )
            )
        ).one()
    uptime = int(time.time() - state().started_at)
    return {
        "user": session.user,
        "host": "neuronyx",
        "os": "NEURONYX // tty x86_64",
        "kernel": f"nyx-{VERSION}-arch",
        "python": platform.python_version(),
        "platform": platform.platform(terse=True),
        "uptime": f"{uptime // 3600}h {uptime % 3600 // 60}m",
        "shell": "nyxsh 1.0",
        "primary_model": f"{settings.gateway_model} @ gateway",
        "coder_model": settings.qwen_model,
        "embeddings": f"{settings.embed_model} ({settings.embed_dim}d)",
        "conversations": row[0],
        "messages": row[1],
        "embedded": row[2],
        "characters": row[3],
        "media": row[4],
        "files": row[5],
        "open_todos": row[6],
        "api_keys": row[7],
    }
