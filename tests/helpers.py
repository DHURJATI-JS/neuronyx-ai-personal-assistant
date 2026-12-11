"""Shared helpers for tests: login, CSRF, following job streams, controlling the mock universe."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

USERNAME = "tester"
PASSWORD = "correct horse battery staple"


def meta(html: str, name: str) -> str:
    marker = f'name="{name}" content="'
    start = html.index(marker) + len(marker)
    return html[start: html.index('"', start)]


async def login(base_url: str, accept_terms: bool = True) -> httpx.AsyncClient:
    session = httpx.AsyncClient(base_url=base_url, timeout=60)
    page = await session.get("/login")
    token = meta(page.text, "csrf-token")
    resp = await session.post("/api/auth/login", json={"username": USERNAME, "password": PASSWORD}, headers={"X-CSRF-Token": token})
    resp.raise_for_status()
    page = await session.get("/legal/accept")
    csrf = meta(page.text, "csrf-token")
    session.headers["X-CSRF-Token"] = csrf
    if accept_terms:
        (await session.post("/api/legal/accept", json={"accept": True})).raise_for_status()
    return session


class JobResult:
    def __init__(self) -> None:
        self.events: list[tuple[str, Any]] = []
        self.text = ""
        self.status: str | None = None
        self.result: Any = None
        self.error: Any = None
        self.provider: str | None = None

    def types(self) -> list[str]:
        return [etype for etype, _ in self.events]


async def follow_job(client: httpx.AsyncClient, job_id: str, timeout: float = 45.0, stop_after: int | None = None) -> JobResult:
    """Read /api/jobs/{id}/events until 'end' (or until ``stop_after`` events, to simulate a closed tab)."""
    out = JobResult()
    deadline = time.monotonic() + timeout
    async with client.stream("GET", f"/api/jobs/{job_id}/events", timeout=timeout) as resp:
        resp.raise_for_status()
        etype = None
        async for line in resp.aiter_lines():
            if time.monotonic() > deadline:
                raise TimeoutError(f"job {job_id} did not finish in {timeout}s")
            if line.startswith("event: "):
                etype = line[7:]
            elif line.startswith("data: ") and etype:
                data = json.loads(line[6:])
                out.events.append((etype, data))
                if etype == "delta":
                    out.text += data["text"]
                elif etype == "provider":
                    out.provider = data.get("provider")
                elif etype == "result":
                    out.result = data
                elif etype == "error":
                    out.error = data
                elif etype == "end":
                    out.status = data.get("status")
                    return out
                if stop_after is not None and len(out.events) >= stop_after:
                    return out
    return out


async def wait_job_status(client: httpx.AsyncClient, job_id: str, statuses=("succeeded", "failed", "cancelled"), timeout: float = 45.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snap = (await client.get(f"/api/jobs/{job_id}")).json()
        if snap["status"] in statuses:
            return snap
        await asyncio.sleep(0.2)
    raise TimeoutError(f"job {job_id} still {snap['status']}")


async def wait_until(predicate, timeout: float = 20.0, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise TimeoutError(f"condition not met in {timeout}s (last={last!r})")


def queries(resp: httpx.Response) -> int:
    return int(resp.headers["x-nyx-queries"])


class MockControl:
    def __init__(self, base: str) -> None:
        self.http = httpx.AsyncClient(base_url=base, timeout=10)

    async def set(self, provider: str, mode: str = "ok", delay_ms: int = 0) -> None:
        (await self.http.post(f"/_control/{provider}", json={"mode": mode, "delay_ms": delay_ms})).raise_for_status()

    async def stt(self, text: str) -> None:
        (await self.http.post("/_control/stt", json={"text": text})).raise_for_status()

    async def reset(self) -> None:
        (await self.http.post("/_reset")).raise_for_status()

    async def requests(self) -> list[dict]:
        return (await self.http.get("/_requests")).json()["requests"]

    async def log(self) -> dict:
        return (await self.http.get("/_requests")).json()

    async def mails(self) -> list[dict]:
        return (await self.http.get("/_mail")).json()["mails"]

    async def close(self) -> None:
        await self.http.aclose()
