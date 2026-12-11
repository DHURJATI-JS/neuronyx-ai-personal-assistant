"""HTTP hardening: Secweb static headers + a Talisman-style ASGI middleware.

Secweb 2.0 keeps CSP nonces in module-level globals, which is unsafe under
concurrent async requests (one request could ship another request's nonce).
So Secweb is used for the static headers (``X-Content-Type-Options: nosniff``,
COOP/CORP, frame options, referrer policy, ...) with its CSP switched off, and
:class:`TalismanMiddleware` issues a fresh CSP nonce per request in
``scope["state"]["csp_nonce"]`` together with Permissions-Policy, cache rules
and an optional HTTPS redirect.
"""

from __future__ import annotations

import secrets

from Secweb import SecWeb
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import Settings, get_settings

ICON_CDN = "https://img.icons8.com"

PERMISSIONS_POLICY = (
    "microphone=(self), camera=(self), geolocation=(), payment=(), usb=(), serial=(), bluetooth=(), "
    "magnetometer=(), gyroscope=(self), accelerometer=(self), xr-spatial-tracking=(self), "
    "autoplay=(self), fullscreen=(self), picture-in-picture=(self), display-capture=(self)"
)

HOST_SAFE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-:[]")


def install_secweb(app: ASGIApp, settings: Settings) -> None:
    options: dict = {
        "csp": False,  # handled per-request by TalismanMiddleware (nonce safety)
        "cache_control": False,  # handled per-route by TalismanMiddleware
        "coop": "same-origin",
        "corp": "same-origin",
        "coep": {"unsafe-none": True},
        "xframe": "DENY",
        "xdns": "off",
        "xcdp": "none",
        "referrer": ["strict-origin-when-cross-origin"],
    }
    if settings.tls_enabled or settings.force_https:
        options["hsts"] = {"max-age": 31536000, "includeSubDomains": True, "preload": False}
        options["wshsts"] = {"max-age": 31536000, "includeSubDomains": True, "preload": False}
    else:
        options["hsts"] = False
        options["wshsts"] = False
    SecWeb(app=app, options=options)


def _sanitize_host(host: str) -> str:
    host = host.strip()[:255]
    if not host or any(ch not in HOST_SAFE_CHARS for ch in host):
        return ""
    return host


def build_csp(nonce: str, host: str, https: bool) -> str:
    safe_host = _sanitize_host(host)
    sockets = f" ws://{safe_host} wss://{safe_host}" if safe_host else ""
    directives = [
        "default-src 'self'",
        f"script-src 'self' 'nonce-{nonce}'",
        "script-src-attr 'none'",
        f"style-src 'self' 'nonce-{nonce}'",
        f"img-src 'self' data: blob: {ICON_CDN}",
        "media-src 'self' blob: data:",
        "font-src 'self' data:",
        f"connect-src 'self'{sockets}",
        "worker-src 'self' blob:",
        "manifest-src 'self'",
        "frame-src 'none'",
        "frame-ancestors 'none'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "require-trusted-types-for 'script'",
        "trusted-types nyx",
    ]
    if https:
        directives.append("upgrade-insecure-requests")
    return "; ".join(directives)


def _cache_policy(path: str) -> bytes:
    if path.startswith("/static/dist/") or path.startswith("/static/vendor/"):
        return b"public, max-age=31536000, immutable"
    if path.startswith("/static/"):
        return b"public, max-age=3600"
    return b"no-store"


class TalismanMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.settings = get_settings()

    def _scheme(self, scope: Scope) -> str:
        if self.settings.trust_proxy_headers:
            for name, value in scope.get("headers", []):
                if name == b"x-forwarded-proto":
                    return value.decode("latin-1").split(",")[0].strip().lower()
        return scope.get("scheme", "http")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        nonce = secrets.token_urlsafe(18)
        scope.setdefault("state", {})["csp_nonce"] = nonce

        if scope["type"] == "websocket":
            await self.app(scope, receive, send)
            return

        scheme = self._scheme(scope)
        path: str = scope.get("path", "/")
        if self.settings.force_https and scheme == "http" and path != "/healthz":
            host = ""
            for name, value in scope.get("headers", []):
                if name == b"host":
                    host = _sanitize_host(value.decode("latin-1"))
            query = scope.get("query_string", b"").decode("latin-1")
            target = f"https://{host}{path}" + (f"?{query}" if query else "")
            await send({"type": "http.response.start", "status": 308, "headers": [(b"location", target.encode())]})
            await send({"type": "http.response.body", "body": b""})
            return

        host_header = ""
        for name, value in scope.get("headers", []):
            if name == b"host":
                host_header = value.decode("latin-1")
                break
        csp = build_csp(nonce, host_header, scheme == "https").encode()

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = message.setdefault("headers", [])
                present = {name.lower() for name, _ in headers}
                headers.append((b"content-security-policy", csp))
                headers.append((b"permissions-policy", PERMISSIONS_POLICY.encode()))
                headers.append((b"x-robots-tag", b"noindex, nofollow"))
                if b"cache-control" not in present:
                    headers.append((b"cache-control", _cache_policy(path)))
            await send(message)

        await self.app(scope, receive, send_wrapper)
