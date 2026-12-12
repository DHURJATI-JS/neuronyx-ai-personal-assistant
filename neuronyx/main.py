"""Application factory."""

from __future__ import annotations

import asyncio
import importlib
import logging
import mimetypes
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import get_settings
from .core.jobs import WorkerPool
from .core.paths import get_paths
from .db import dispose_engine, init_db, query_counter
from .redisx import close_redis, get_redis
from .security.auth import LegalRequired, LoginRequired
from .security.headers import TalismanMiddleware, install_secweb
from .state import build_state, close_state
from .templating import STATIC_DIR, render

log = logging.getLogger("neuronyx")

# Windows can map .js to text/plain via the registry; with nosniff that breaks ES modules.
for _mime, _ext in (
    ("text/javascript", ".js"), ("text/javascript", ".mjs"), ("text/css", ".css"), ("image/svg+xml", ".svg"),
    ("font/woff2", ".woff2"), ("application/manifest+json", ".webmanifest"), ("application/json", ".json"),
    ("audio/wav", ".wav"), ("audio/mpeg", ".mp3"), ("video/mp4", ".mp4"), ("video/webm", ".webm"),
):
    mimetypes.add_type(_mime, _ext)

ROUTER_MODULES = [
    "pages", "auth", "system", "jobs", "chat", "live", "tts", "characters", "search", "memory", "mail",
    "media", "workspace", "recycle", "office", "productivity", "planner", "terminal", "apikeys",
    "openai_api", "actions", "notifications", "settings", "images", "browser", "browser_engine", "vault",
]
SERVICE_MODULES = [  # importing registers their job handlers
    "chat", "memory", "embedding_worker", "actions", "office_jobs", "mail", "planner", "media", "reminders",
    "characters", "imagegen", "browser", "browser_downloads", "browser_blocker", "browser_translate",
]

# upload ceilings by path prefix (MB); everything else gets the default JSON ceiling
DEFAULT_BODY_MB = 24


class BodyLimitMiddleware:
    """Reject oversized request bodies early (Content-Length) and while streaming (chunked)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        settings = get_settings()
        self.rules = [
            ("/api/media/upload", settings.max_media_upload_mb),
            ("/api/files/upload", settings.max_upload_mb),
            ("/api/chat/images", settings.chat_image_max_mb * settings.chat_images_per_message + 1),
            ("/api/office/import", settings.max_upload_mb),
            ("/api/characters", settings.max_image_mb + settings.max_voice_mb + 1),
            ("/api/live/stt", settings.max_voice_mb * 3),
        ]

    def _limit(self, path: str) -> int:
        for prefix, mb in self.rules:
            if path.startswith(prefix):
                return mb * 1024 * 1024
        return DEFAULT_BODY_MB * 1024 * 1024

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._limit(scope.get("path", ""))
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    if int(value) > limit:
                        await self._reject(send)
                        return
                except ValueError:
                    await self._reject(send, 400, b'{"detail":"bad content-length"}')
                    return
        received = 0

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(413, "Request body too large")
            return message

        await self.app(scope, limited_receive, send)

    @staticmethod
    async def _reject(send: Send, status: int = 413, body: bytes = b'{"detail":"Request body too large"}') -> None:
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})


class QueryCountMiddleware:
    """Dev/test only: expose the number of SQL statements per request as X-Nyx-Queries."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        box = [0]
        token = query_counter.set(box)

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append((b"x-nyx-queries", str(box[0]).encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            query_counter.reset(token)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    get_paths()
    await init_db()
    await get_redis().ping()
    app_state = build_state(settings)
    for module in SERVICE_MODULES:
        importlib.import_module(f".services.{module}", __package__)
    from .services import bootstrap, imagegen, voiceclone

    await asyncio.to_thread(imagegen.kill_stale)
    await asyncio.to_thread(voiceclone.kill_stale)
    await bootstrap.seed()
    from .services import browser_blocker

    await browser_blocker.load()  # the built-in browser's ad / component blocker rules, before the first page
    if settings.run_workers:
        from .services.embedding_worker import embed_loop
        from .services.reminders import reminder_loop

        pool = WorkerPool(settings.workers)
        await pool.start(extra_loops=[embed_loop, reminder_loop])
        app_state.pool = pool
    log.info("NEURONYX ready on %s:%s", settings.host, settings.port)
    try:
        yield
    finally:
        await imagegen.shutdown()
        await voiceclone.shutdown()
        await close_state()
        await close_redis()
        await dispose_engine()


def _wants_html(request: Request) -> bool:
    path = request.url.path
    if path.startswith(("/api/", "/v1/", "/ws/", "/static/")):
        return False
    return "text/html" in request.headers.get("accept", "")


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title="NEURONYX",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    for name in ROUTER_MODULES:
        module = importlib.import_module(f".routers.{name}", __package__)
        app.include_router(module.router)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(LoginRequired)
    async def _login_required(request: Request, exc: LoginRequired):
        from urllib.parse import quote

        return RedirectResponse(f"/login?next={quote(exc.next_path, safe='/')}", status_code=303)

    @app.exception_handler(LegalRequired)
    async def _legal_required(request: Request, exc: LegalRequired):
        return RedirectResponse("/legal/accept", status_code=303)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if _wants_html(request) and exc.status_code in (403, 404, 405, 429, 500, 503):
            return render(request, "error.html", status_code=exc.status_code, status=exc.status_code, detail=str(exc.detail))
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError):
        errors = [
            {"loc": [str(part) for part in err.get("loc", [])], "msg": err.get("msg", "invalid")}
            for err in exc.errors()
        ]
        return JSONResponse({"detail": "Invalid request", "errors": errors}, status_code=422)

    # Middleware: last added runs first (outermost).
    if settings.env in ("dev", "test"):
        app.add_middleware(QueryCountMiddleware)
    app.add_middleware(BodyLimitMiddleware)
    install_secweb(app, settings)
    app.add_middleware(TalismanMiddleware)
    return app


app = create_app()
