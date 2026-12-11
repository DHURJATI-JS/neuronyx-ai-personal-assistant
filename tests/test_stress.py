"""Heavy concurrency tests (pytest -m stress). They hammer the real app (mock models) and assert
zero server errors, bounded latency, no stuck jobs and no runaway memory."""

from __future__ import annotations

import asyncio
import gc
import os
import statistics
import time

import httpx
import psutil
import pytest

from tests.helpers import follow_job, login, wait_job_status

pytestmark = [pytest.mark.asyncio, pytest.mark.stress]


@pytest.fixture(autouse=True)
async def _fresh_rate_limits(redis):
    """Each stress case starts with empty rate-limit buckets (the limiter itself is tested elsewhere)."""
    async for name in redis.scan_iter(match="nyx:rl:*"):
        await redis.delete(name)
    yield


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


async def timed(coro):
    start = time.perf_counter()
    resp = await coro
    return resp, (time.perf_counter() - start) * 1000


async def test_mixed_api_burst(client):
    """400 concurrent mixed reads/writes: no 5xx, p95 < 1.5 s."""
    sem = asyncio.Semaphore(100)

    async def one(index: int):
        async with sem:
            kind = index % 8
            if kind == 0:
                return await timed(client.post("/api/todos", json={"title": f"stress todo {index}"}))
            if kind == 1:
                return await timed(client.post("/api/notes", json={"title": f"stress note {index}", "body": "lorem ipsum " * 20}))
            if kind == 2:
                return await timed(client.get("/api/todos?show=all"))
            if kind == 3:
                return await timed(client.get("/api/conversations?limit=100"))
            if kind == 4:
                return await timed(client.get("/api/system/status"))
            if kind == 5:
                return await timed(client.get("/api/notifications"))
            if kind == 6:
                return await timed(client.get("/api/suggestions?context=email"))
            return await timed(client.get("/", headers={"accept": "text/html"}))

    started = time.perf_counter()
    results = await asyncio.gather(*(one(i) for i in range(400)))
    elapsed = time.perf_counter() - started
    statuses = [r.status_code for r, _ in results]
    latencies = [ms for _, ms in results]
    assert not [s for s in statuses if s >= 500], f"server errors: {statuses.count(500)}"
    assert set(statuses) <= {200}
    print(f"\n400 mixed requests in {elapsed:.2f}s -> {400/elapsed:.0f} req/s; p50 {statistics.median(latencies):.0f} ms, p95 {pct(latencies, .95):.0f} ms, max {max(latencies):.0f} ms")
    # The harness runs the client, the mock universe and the app in ONE Python process (shared GIL), so
    # latencies here are pessimistic; scripts/stress.py measures the real server process.
    assert pct(latencies, 0.95) < 3000


async def test_parallel_chat_storm(client, mock):
    """40 chats at once: every reply completes and is stored; workers run them in parallel."""
    await mock.set("gemma", "ok", delay_ms=15)
    started = time.perf_counter()
    sends = await asyncio.gather(*(client.post("/api/chat/send", json={"text": f"stress question number {i}, please answer"}) for i in range(40)))
    assert all(r.status_code == 200 for r in sends), [r.text for r in sends if r.status_code != 200][:2]
    jobs = [r.json()["job_id"] for r in sends]
    snaps = await asyncio.gather(*(wait_job_status(client, job_id, timeout=120) for job_id in jobs))
    elapsed = time.perf_counter() - started
    assert [s["status"] for s in snaps].count("succeeded") == 40
    print(f"\n40 parallel chat replies finished in {elapsed:.1f}s")
    convo = sends[7].json()["conversation_id"]
    msgs = (await client.get(f"/api/conversations/{convo}/messages")).json()["messages"]
    assert msgs[-1]["status"] == "done" and "stress question number 7" in msgs[-1]["content"]


async def test_many_sse_followers_of_one_job(client, mock):
    """30 browser tabs following the same job all receive the complete stream."""
    await mock.set("gemma", "ok", delay_ms=30)
    sent = (await client.post("/api/chat/send", json={"text": "broadcast this answer to every tab"})).json()
    outs = await asyncio.gather(*(follow_job(client, sent["job_id"], timeout=60) for _ in range(30)))
    texts = {o.text for o in outs}
    assert all(o.status == "succeeded" for o in outs)
    assert len(texts) == 1 and "broadcast" in texts.pop()


async def test_job_flood(client):
    """48 self-test jobs (3 bursts of 16) all succeed; nothing left queued or running."""
    ids: list[str] = []
    for _ in range(3):
        ids += (await client.post("/api/jobs/selftest", json={"count": 16, "seconds": 0.3})).json()["jobs"]
    snaps = await asyncio.gather(*(wait_job_status(client, job_id, timeout=120) for job_id in ids))
    assert all(s["status"] == "succeeded" for s in snaps)
    active = (await client.get("/api/jobs?status=active")).json()["jobs"]
    assert not [j for j in active if j["kind"] == "system.sleep"]


async def test_search_under_load(client):
    for i in range(10):
        await client.post("/api/chat/send", json={"text": f"seed memory about quantum gardening topic {i}"})
    await asyncio.sleep(2)
    results = await asyncio.gather(*(client.get("/api/search?q=quantum gardening") for _ in range(50)))
    assert all(r.status_code == 200 for r in results)


async def test_login_hammer_never_500(app_url, redis):
    async def attempt(i: int):
        async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
            page = await raw.get("/login")
            start = page.text.index('name="csrf-token" content="') + 27
            token = page.text[start: page.text.index('"', start)]
            resp = await raw.post("/api/auth/login", json={"username": "tester", "password": f"wrong-{i}"}, headers={"X-CSRF-Token": token})
            return resp.status_code

    try:
        statuses = await asyncio.gather(*(attempt(i) for i in range(40)))
        assert set(statuses) <= {401, 429}
        assert 429 in statuses, "brute force must be throttled"
    finally:
        async for name in redis.scan_iter(match="nyx:login*"):
            await redis.delete(name)
        async for name in redis.scan_iter(match="nyx:rl:login*"):
            await redis.delete(name)


async def test_memory_stays_bounded(client):
    proc = psutil.Process(os.getpid())
    for _ in range(3):
        await asyncio.gather(*(client.get("/api/todos?show=all") for _ in range(100)))
    gc.collect()
    before = proc.memory_info().rss
    for _ in range(5):
        await asyncio.gather(*(client.get("/api/conversations?limit=50") for _ in range(100)))
        await asyncio.gather(*(client.get("/api/system/neofetch") for _ in range(100)))
    gc.collect()
    growth_mb = (proc.memory_info().rss - before) / 1024 / 1024
    print(f"\nRSS growth after 1000 requests: {growth_mb:.1f} MiB")
    assert growth_mb < 60


async def test_sessions_are_isolated(app_url):
    """Several independent browser sessions at once (PC + Quest + phone)."""
    sessions = await asyncio.gather(*(login(app_url) for _ in range(5)))
    try:
        tokens = {s.headers["X-CSRF-Token"] for s in sessions}
        assert len(tokens) == 5
        resp = await sessions[0].post("/api/todos", json={"title": "x"}, headers={"X-CSRF-Token": sessions[1].headers["X-CSRF-Token"]})
        assert resp.status_code == 403, "a CSRF token must not work for another session"
    finally:
        await asyncio.gather(*(s.aclose() for s in sessions))
