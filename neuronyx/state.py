"""Process-wide singletons created in the app lifespan (and by the standalone worker)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

from .config import Settings, get_settings
from .core.jobs import WorkerPool
from .llm.embeddings import Embedder
from .llm.router import Router


@dataclass(slots=True)
class AppState:
    settings: Settings
    http: httpx.AsyncClient
    router: Router
    embedder: Embedder
    pool: WorkerPool | None = None
    started_at: float = field(default_factory=time.time)


_state: AppState | None = None


def build_state(settings: Settings | None = None) -> AppState:
    global _state
    settings = settings or get_settings()
    http = httpx.AsyncClient(
        limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
        timeout=httpx.Timeout(30.0, connect=4.0),
        follow_redirects=False,
        headers={"user-agent": "neuronyx/1.0"},
    )
    _state = AppState(settings=settings, http=http, router=Router(settings, http), embedder=Embedder(settings, http))
    return _state


def state() -> AppState:
    if _state is None:
        raise RuntimeError("application state is not initialised")
    return _state


async def close_state() -> None:
    global _state
    if _state is not None:
        if _state.pool is not None:
            await _state.pool.stop()
        await _state.http.aclose()
    _state = None
