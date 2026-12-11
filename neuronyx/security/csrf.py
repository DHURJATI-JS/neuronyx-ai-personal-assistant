"""CSRF protection.

Defense in depth for every state-changing request authenticated by cookie:

1. ``Sec-Fetch-Site`` must be ``same-origin`` or ``none`` when the browser sends it.
2. ``Origin`` (when present) must match the ``Host`` the request was sent to.
3. ``X-CSRF-Token`` must equal the session's token (constant-time compare).

Before login a double-submit token is used: the login page embeds a random token
and sets the same value in an HttpOnly, SameSite=Strict cookie.
API-key requests (``/v1/*``) carry no cookies and are therefore exempt.
"""

from __future__ import annotations

import hmac
import secrets
from urllib.parse import urlsplit

from fastapi import HTTPException, status
from starlette.requests import HTTPConnection, Request
from starlette.responses import Response

from ..config import get_settings
from .sessions import PRE_COOKIE

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
HEADER = "x-csrf-token"


def _forbid(reason: str) -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN, detail=f"CSRF check failed: {reason}")


def origin_allowed(conn: HTTPConnection) -> bool:
    """True when Origin/Sec-Fetch-Site indicate a same-origin request (or are absent)."""
    site = conn.headers.get("sec-fetch-site")
    if site is not None and site not in ("same-origin", "none"):
        return False
    origin = conn.headers.get("origin")
    if origin is None:
        return True
    if origin == "null":
        return False
    host = conn.headers.get("host", "")
    allowed_hosts = {host.lower()}
    public = get_settings().public_url
    if public:
        allowed_hosts.add(urlsplit(public).netloc.lower())
    return urlsplit(origin).netloc.lower() in allowed_hosts


def check_request(request: Request, expected_token: str | None) -> None:
    if request.method in SAFE_METHODS:
        return
    if not origin_allowed(request):
        raise _forbid("cross-site request")
    supplied = request.headers.get(HEADER, "")
    if not expected_token or not supplied or not hmac.compare_digest(supplied.encode(), expected_token.encode()):
        raise _forbid("missing or invalid token")


def new_pre_login_token() -> str:
    return secrets.token_urlsafe(32)


def set_pre_login_cookie(response: Response, token: str) -> str:
    response.set_cookie(
        PRE_COOKIE,
        token,
        max_age=3600,
        httponly=True,
        secure=get_settings().secure_cookies,
        samesite="strict",
        path="/",
    )
    return token


def check_pre_login(request: Request) -> None:
    if not origin_allowed(request):
        raise _forbid("cross-site request")
    cookie = request.cookies.get(PRE_COOKIE, "")
    supplied = request.headers.get(HEADER, "")
    if not cookie or not supplied or not hmac.compare_digest(cookie.encode(), supplied.encode()):
        raise _forbid("missing or invalid login token")
