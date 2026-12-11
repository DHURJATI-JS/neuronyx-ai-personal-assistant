"""Server-side sessions stored in Redis.

The browser only ever holds an opaque random id (``nyx_sid`` cookie, HttpOnly,
SameSite=Lax, Secure under TLS). Redis stores the SHA-256 of that id, so a Redis
dump alone cannot be replayed as a cookie. Each session carries its own CSRF
token, rotated on every login.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any

from starlette.requests import HTTPConnection
from starlette.responses import Response

from ..config import get_settings
from ..redisx import get_redis, key

COOKIE = "nyx_sid"
PRE_COOKIE = "nyx_pre"  # pre-login double-submit CSRF cookie


@dataclass(slots=True)
class Session:
    sid_hash: str
    user: str
    csrf: str
    created: float
    seen: float
    ip: str

    def to_json(self) -> str:
        return json.dumps(
            {"u": self.user, "csrf": self.csrf, "iat": self.created, "seen": self.seen, "ip": self.ip}
        )


def _hash(sid: str) -> str:
    return hashlib.sha256(sid.encode()).hexdigest()


def _ttl() -> int:
    return get_settings().session_ttl_hours * 3600


def client_ip(conn: HTTPConnection) -> str:
    settings = get_settings()
    if settings.trust_proxy_headers:
        forwarded = conn.headers.get("cf-connecting-ip") or conn.headers.get("x-forwarded-for", "")
        first = forwarded.split(",")[0].strip()
        if first:
            return first[:64]
    return conn.client.host if conn.client else "unknown"


async def create_session(response: Response, conn: HTTPConnection, user: str) -> Session:
    old = conn.cookies.get(COOKIE)
    if old:
        await get_redis().delete(key("sess", _hash(old)))
    sid = secrets.token_urlsafe(32)
    now = time.time()
    session = Session(_hash(sid), user, secrets.token_urlsafe(32), now, now, client_ip(conn))
    await get_redis().set(key("sess", session.sid_hash), session.to_json(), ex=_ttl())
    settings = get_settings()
    response.set_cookie(
        COOKIE,
        sid,
        max_age=_ttl(),
        httponly=True,
        secure=settings.secure_cookies,
        samesite="lax",
        path="/",
    )
    response.delete_cookie(PRE_COOKIE, path="/")
    return session


async def load_session(conn: HTTPConnection) -> Session | None:
    sid = conn.cookies.get(COOKIE)
    if not sid or len(sid) > 128:
        return None
    sid_hash = _hash(sid)
    raw = await get_redis().get(key("sess", sid_hash))
    if raw is None:
        return None
    try:
        data: dict[str, Any] = json.loads(raw)
    except ValueError:
        return None
    session = Session(sid_hash, data["u"], data["csrf"], data["iat"], data["seen"], data.get("ip", ""))
    now = time.time()
    if now - session.seen > 60:  # sliding expiry, written at most once a minute
        session.seen = now
        await get_redis().set(key("sess", sid_hash), session.to_json(), ex=_ttl())
    return session


async def destroy_session(conn: HTTPConnection, response: Response) -> None:
    sid = conn.cookies.get(COOKIE)
    if sid:
        await get_redis().delete(key("sess", _hash(sid)))
    response.delete_cookie(COOKIE, path="/")


async def destroy_all_sessions() -> int:
    redis = get_redis()
    removed = 0
    async for name in redis.scan_iter(match=key("sess", "*"), count=200):
        removed += await redis.delete(name)
    return removed
