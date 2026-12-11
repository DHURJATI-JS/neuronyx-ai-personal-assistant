"""Settings / system page: status, API keys, models & routing, memory, security, about.

Configuration itself lives in `.env` (single source of truth) - these endpoints only *describe*
it and never return secrets (API keys, passwords, the app secret).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ..config import get_settings
from ..redisx import get_redis, key
from ..security.auth import api_user, page_user
from ..security.sessions import COOKIE, Session
from ..services import settings_store
from ..state import state
from ..templating import render
from .system import VERSION

router = APIRouter()


@router.get("/settings")
async def settings_page(request: Request, session: Session = Depends(page_user)):
    return render(request, "settings.html", page="settings", title="system settings", version=VERSION)


# ------------------------------------------------------------------ appearance
class ThemeIn(BaseModel):
    theme: Literal["dark", "light", "system"]


def _theme_response(theme: str) -> JSONResponse:
    """The cookie lets the next page render with the right <html data-theme> (no flash, no inline script)."""
    response = JSONResponse({"theme": theme, "options": list(settings_store.THEMES)})
    response.set_cookie(
        settings_store.THEME_COOKIE, theme, max_age=365 * 86400, path="/", samesite="lax",
        secure=get_settings().secure_cookies, httponly=True,
    )
    return response


@router.get("/api/settings/theme")
async def get_theme(session: Session = Depends(api_user)):
    return _theme_response(await settings_store.get_theme())


@router.put("/api/settings/theme")
async def put_theme(body: ThemeIn, session: Session = Depends(api_user)):
    return _theme_response(await settings_store.set_theme(body.theme))


def _endpoint(provider: Any) -> str:
    return str(getattr(provider, "base_url", "") or "")


@router.get("/api/settings/overview")
async def overview(session: Session = Depends(api_user)) -> dict[str, Any]:
    settings = get_settings()
    providers = []
    for name, provider in state().router.providers.items():
        info = provider.describe()
        info["endpoint"] = _endpoint(provider) if name != "claude" else (settings.anthropic_base_url or "https://api.anthropic.com")
        info["max_output_tokens"] = provider.max_output_tokens
        providers.append(info)
    pool = state().pool
    return {
        "version": VERSION,
        "env": settings.env,
        "author": {"name": settings.author_name, "github": settings.author_github},
        "server": {
            "host": settings.host,
            "port": settings.port,
            "tls": settings.tls_enabled,
            "force_https": settings.force_https,
            "public_url": settings.public_url,
            "trust_proxy_headers": settings.trust_proxy_headers,
        },
        "routing": {
            "general": settings.general_chain,
            "code": settings.coding_chain,
            "llm_classifier": settings.router_llm_classifier,
            "circuit_cooldown_s": settings.circuit_cooldown_s,
            "timeout_s": settings.llm_timeout_s,
            "local_slots": settings.llm_max_concurrency,
        },
        "providers": providers,
        "embeddings": {"model": settings.embed_model, "dim": settings.embed_dim, "endpoint": settings.embed_base_url},
        "speech": {
            "kokoro_endpoint": settings.kokoro_base_url,
            "kokoro_default_voice": settings.kokoro_default_voice,
            "clone_endpoint": settings.clone_tts_url,
            "clone_flavor": settings.clone_tts_flavor,
            "stt_endpoint": settings.stt_url,
            "stt_flavor": settings.stt_flavor,
            "live_action_wait_s": settings.live_action_wait_s,
            "voice_sample_seconds": [settings.voice_min_seconds, settings.voice_max_seconds],
        },
        "antivirus": {"enabled": settings.clamav_enabled, "host": settings.clamav_host, "port": settings.clamav_port},
        "mail": {"smtp": settings.smtp_configured, "imap": settings.imap_configured, "from": settings.mail_from},
        "limits": {
            "max_upload_mb": settings.max_upload_mb,
            "max_media_upload_mb": settings.max_media_upload_mb,
            "max_image_mb": settings.max_image_mb,
            "max_voice_mb": settings.max_voice_mb,
            "max_version_mb": settings.max_version_mb,
        },
        "jobs": {
            "workers": pool.concurrency if pool else settings.workers,
            "max_attempts": settings.job_max_attempts,
            "heartbeat_s": settings.job_heartbeat_s,
            "stale_after_s": settings.job_stale_s,
        },
        "security": {
            "session_ttl_hours": settings.session_ttl_hours,
            "max_login_failures": settings.max_login_failures,
            "lockout_minutes": settings.lockout_minutes,
            "secure_cookies": settings.secure_cookies,
            "password_hashed": bool(settings.admin_password_hash),
        },
    }


def _iso(value: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), UTC).isoformat()
    except (TypeError, ValueError):
        return None


async def _session_records() -> list[tuple[str, dict[str, Any]]]:
    redis = get_redis()
    names = [name async for name in redis.scan_iter(match=key("sess", "*"), count=500)]
    if not names:
        return []
    values = await redis.mget(names)
    records: list[tuple[str, dict[str, Any]]] = []
    for name, raw in zip(names, values):
        if raw is None:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        label = name.decode() if isinstance(name, bytes) else str(name)
        records.append((label.rpartition(":")[2], data))
    return records


@router.get("/api/settings/sessions")
async def sessions(session: Session = Depends(api_user)) -> dict[str, Any]:
    items = []
    for sid_hash, data in await _session_records():
        items.append({
            "id": sid_hash[:12],
            "ip": data.get("ip", ""),
            "created_at": _iso(data.get("iat")),
            "last_seen": _iso(data.get("seen")),
            "current": sid_hash == session.sid_hash,
        })
    items.sort(key=lambda item: item["last_seen"] or "", reverse=True)
    return {"sessions": items, "count": len(items)}


@router.delete("/api/settings/sessions/{short_id}")
async def revoke_session(short_id: str, session: Session = Depends(api_user)):
    short_id = short_id.strip().lower()
    if len(short_id) < 8 or any(ch not in "0123456789abcdef" for ch in short_id):
        raise HTTPException(400, "invalid session id")
    matches = [sid for sid, _ in await _session_records() if sid.startswith(short_id)]
    if not matches:
        raise HTTPException(404, "session not found")
    if len(matches) > 1:
        raise HTTPException(409, "ambiguous session id")
    await get_redis().delete(key("sess", matches[0]))
    current = matches[0] == session.sid_hash
    response = JSONResponse({"ok": True, "signed_out_current": current})
    if current:
        response.delete_cookie(COOKIE, path="/")
    return response
