"""Login / logout for the single user defined in `.env`."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from ..config import get_settings
from ..redisx import get_redis, key
from ..security import csrf
from ..security.auth import api_user, optional_user
from ..security.passwords import verify_credentials
from ..security.ratelimit import hit
from ..security.sessions import Session, client_ip, create_session, destroy_all_sessions, destroy_session
from ..templating import render

router = APIRouter()


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=512)
    next: str = Field(default="/", max_length=500)


def _safe_next(target: str) -> str:
    """Only allow local, absolute paths (no //host or scheme: open redirects)."""
    if not target.startswith("/") or target.startswith("//") or target.startswith("/\\"):
        return "/"
    if any(ord(ch) < 32 for ch in target) or "\\" in target:
        return "/"
    return target


@router.get("/login")
async def login_page(request: Request, next: str = "/", session: Session | None = Depends(optional_user)):
    if session is not None:
        return RedirectResponse(_safe_next(next), status_code=303)
    token = csrf.new_pre_login_token()
    request.scope.setdefault("state", {})["pre_csrf"] = token  # embedded in the page's meta tag
    page = render(request, "login.html", next=_safe_next(next))
    csrf.set_pre_login_cookie(page, token)
    return page


@router.post("/api/auth/login")
async def login(request: Request, body: LoginIn):
    csrf.check_pre_login(request)
    settings = get_settings()
    ip = client_ip(request)
    redis = get_redis()
    lock_key = key("loginlock", ip)
    if await redis.exists(lock_key):
        ttl = await redis.ttl(lock_key)
        raise HTTPException(429, f"Too many failed attempts. Try again in {max(1, ttl // 60)} min.", headers={"Retry-After": str(max(ttl, 1))})
    burst = await hit(f"login:{ip}", limit=20, window_s=60)
    if not burst.allowed:
        raise HTTPException(429, "Slow down.", headers={"Retry-After": str(burst.reset_in)})
    if not verify_credentials(settings, body.username, body.password):
        fails = await redis.incr(key("loginfail", ip))
        await redis.expire(key("loginfail", ip), settings.lockout_minutes * 60)
        if fails >= settings.max_login_failures:
            await redis.set(lock_key, b"1", ex=settings.lockout_minutes * 60)
            await redis.delete(key("loginfail", ip))
        raise HTTPException(401, "Invalid username or password")
    await redis.delete(key("loginfail", ip))
    response = JSONResponse({"ok": True, "next": _safe_next(body.next)})
    await create_session(response, request, settings.admin_username)
    return response


@router.post("/api/auth/logout")
async def logout(request: Request, session: Session = Depends(api_user)):
    response = JSONResponse({"ok": True})
    await destroy_session(request, response)
    return response


@router.post("/api/auth/logout-all")
async def logout_all(request: Request, session: Session = Depends(api_user)):
    removed = await destroy_all_sessions()
    response = JSONResponse({"ok": True, "sessions_closed": removed})
    response.delete_cookie("nyx_sid", path="/")
    return response
