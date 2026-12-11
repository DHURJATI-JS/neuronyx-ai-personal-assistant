"""FastAPI dependencies for authentication (session cookie or API key)."""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..redisx import get_redis, key
from . import apikeys, csrf
from .ratelimit import hit
from .sessions import Session, load_session


class LoginRequired(Exception):
    """Raised by page dependencies; turned into a redirect to /login."""

    def __init__(self, next_path: str = "/") -> None:
        self.next_path = next_path


class LegalRequired(Exception):
    """Raised until the user has accepted the no-liability terms."""


LEGAL_CACHE_KEY = key("legal", "accepted")


async def legal_accepted() -> bool:
    return bool(await get_redis().get(LEGAL_CACHE_KEY))


async def _session(request: Request) -> Session | None:
    if "nyx_session" not in request.scope.setdefault("state", {}):
        request.scope["state"]["nyx_session"] = await load_session(request)
    return request.scope["state"]["nyx_session"]


async def optional_user(request: Request) -> Session | None:
    return await _session(request)


async def page_user(request: Request) -> Session:
    """For HTML pages: redirect to login (or the terms page) instead of a 401."""
    session = await _session(request)
    if session is None:
        target = request.url.path
        if request.url.query:
            target += "?" + request.url.query
        raise LoginRequired(target)
    if not await legal_accepted() and not request.url.path.startswith("/legal"):
        raise LegalRequired()
    return session


async def api_user(request: Request) -> Session:
    """For JSON APIs: 401 without a session, CSRF enforced on unsafe methods."""
    session = await _session(request)
    if session is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Not signed in")
    csrf.check_request(request, session.csrf)
    return session


async def api_key_user(request: Request, db: AsyncSession = Depends(get_session)) -> dict:
    """For the OpenAI-compatible /v1 endpoints: ``Authorization: Bearer nyx_...``."""
    header = request.headers.get("authorization", "")
    raw = ""
    if header[:7].lower() == "bearer ":
        raw = header[7:].strip()
    elif request.headers.get("x-api-key"):
        raw = request.headers.get("x-api-key", "").strip()
    identity = await apikeys.authenticate(db, raw) if raw else None
    if identity is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            detail={"error": {"message": "Invalid or revoked API key", "type": "invalid_request_error"}},
            headers={"WWW-Authenticate": "Bearer"},
        )
    limit = await hit(f"apikey:{identity['id']}", limit=120, window_s=60)
    if not limit.allowed:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}},
            headers={"Retry-After": str(limit.reset_in)},
        )
    return identity
