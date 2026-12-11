"""Load-test a running NEURONYX server (real models) and print a latency/throughput report.

    uv run python scripts/stress.py --url http://127.0.0.1:8770 --user admin --password ... [--seconds 30] [--concurrency 32] [--chats 12]

Phases: (1) read-heavy API mix, (2) write mix, (3) parallel chat replies through the real LLM router,
(4) semantic search. Reports p50/p95/p99, req/s and error counts per endpoint.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections import defaultdict

import httpx


def meta(html: str, name: str) -> str:
    marker = f'name="{name}" content="'
    start = html.index(marker) + len(marker)
    return html[start: html.index('"', start)]


async def login(url: str, user: str, password: str) -> httpx.AsyncClient:
    client = httpx.AsyncClient(base_url=url, timeout=120, limits=httpx.Limits(max_connections=200))
    page = await client.get("/login")
    resp = await client.post("/api/auth/login", json={"username": user, "password": password}, headers={"X-CSRF-Token": meta(page.text, "csrf-token")})
    resp.raise_for_status()
    page = await client.get("/", follow_redirects=True)
    client.headers["X-CSRF-Token"] = meta(page.text, "csrf-token")
    return client


class Recorder:
    def __init__(self) -> None:
        self.lat: dict[str, list[float]] = defaultdict(list)
        self.err: dict[str, int] = defaultdict(int)

    async def run(self, name: str, coro) -> httpx.Response | None:
        start = time.perf_counter()
        try:
            resp = await coro
        except httpx.HTTPError:
            self.err[name] += 1
            return None
        self.lat[name].append((time.perf_counter() - start) * 1000)
        if resp.status_code >= 400:
            self.err[name] += 1
        return resp

    def report(self, title: str, elapsed: float) -> dict:
        total = sum(len(v) for v in self.lat.values())
        print(f"\n== {title}: {total} requests in {elapsed:.1f}s ({total / max(elapsed, 1e-9):.0f} req/s)")
        print(f"{'endpoint':38s} {'n':>6s} {'p50':>8s} {'p95':>8s} {'p99':>8s} {'errors':>7s}")
        rows = {}
        for name, values in sorted(self.lat.items()):
            ordered = sorted(values)
            p = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))]  # noqa: E731
            rows[name] = {"n": len(values), "p50": statistics.median(values), "p95": p(0.95), "p99": p(0.99), "errors": self.err[name]}
            print(f"{name:38s} {len(values):6d} {rows[name]['p50']:7.0f}ms {rows[name]['p95']:7.0f}ms {rows[name]['p99']:7.0f}ms {self.err[name]:7d}")
        return {"title": title, "elapsed_s": elapsed, "requests": total, "rows": rows}


async def phase(client: httpx.AsyncClient, seconds: float, concurrency: int, plan: list[tuple[str, callable]], title: str) -> dict:
    rec = Recorder()
    deadline = time.perf_counter() + seconds
    counter = 0

    async def worker() -> None:
        nonlocal counter
        while time.perf_counter() < deadline:
            name, make = plan[counter % len(plan)]
            counter += 1
            await rec.run(name, make())

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return rec.report(title, time.perf_counter() - started)


async def chats(client: httpx.AsyncClient, count: int) -> dict:
    prompts = [
        "Give me one sentence about the ocean.", "Write a python one-liner to reverse a string.",
        "Suggest a name for a cozy cafe.", "What is 17 * 23?", "Write a SQL query counting rows in a table named users.",
        "One tip for better sleep?",
    ]
    started = time.perf_counter()
    sends = await asyncio.gather(*(client.post("/api/chat/send", json={"text": prompts[i % len(prompts)]}) for i in range(count)))
    jobs = [r.json()["job_id"] for r in sends if r.status_code == 200]

    async def finish(job_id: str) -> dict:
        while True:
            snap = (await client.get(f"/api/jobs/{job_id}")).json()
            if snap["status"] in ("succeeded", "failed", "cancelled"):
                return snap
            await asyncio.sleep(0.5)

    snaps = await asyncio.gather(*(finish(j) for j in jobs))
    elapsed = time.perf_counter() - started
    providers = defaultdict(int)
    for snap in snaps:
        providers[(snap.get("result") or {}).get("provider") or snap["status"]] += 1
    durations = [
        (time.mktime(time.strptime(s["finished_at"][:19], "%Y-%m-%dT%H:%M:%S")) - time.mktime(time.strptime(s["created_at"][:19], "%Y-%m-%dT%H:%M:%S")))
        for s in snaps if s.get("finished_at")
    ]
    ok = sum(1 for s in snaps if s["status"] == "succeeded")
    print(f"\n== parallel chat: {ok}/{count} replies succeeded in {elapsed:.1f}s; providers {dict(providers)}; "
          f"median job time {statistics.median(durations) if durations else 0:.1f}s")
    return {"title": "parallel chat", "count": count, "succeeded": ok, "elapsed_s": elapsed, "providers": dict(providers)}


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8770")
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--concurrency", type=int, default=32)
    parser.add_argument("--chats", type=int, default=12)
    parser.add_argument("--json", default="")
    args = parser.parse_args()
    client = await login(args.url, args.user, args.password)
    results = []
    reads = [
        ("GET /api/conversations", lambda: client.get("/api/conversations?limit=50")),
        ("GET /api/todos", lambda: client.get("/api/todos?show=all")),
        ("GET /api/system/status", lambda: client.get("/api/system/status")),
        ("GET /api/suggestions", lambda: client.get("/api/suggestions?context=email")),
        ("GET /api/notifications", lambda: client.get("/api/notifications")),
        ("GET / (dashboard html)", lambda: client.get("/", headers={"accept": "text/html"})),
        ("GET /api/system/neofetch", lambda: client.get("/api/system/neofetch")),
    ]
    results.append(await phase(client, args.seconds, args.concurrency, reads, "read mix"))
    writes = [
        ("POST /api/todos", lambda: client.post("/api/todos", json={"title": "load test task"})),
        ("POST /api/notes", lambda: client.post("/api/notes", json={"title": "load", "body": "load test note " * 10})),
        ("POST /api/jobs/selftest", lambda: client.post("/api/jobs/selftest", json={"count": 2, "seconds": 0.2})),
    ]
    results.append(await phase(client, args.seconds / 2, max(4, args.concurrency // 2), writes, "write mix"))
    results.append(await chats(client, args.chats))
    search = [("GET /api/search", lambda: client.get("/api/search?q=ocean sleep cafe"))]
    results.append(await phase(client, args.seconds / 2, max(4, args.concurrency // 4), search, "semantic search"))
    await client.aclose()
    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=2, default=str)


if __name__ == "__main__":
    asyncio.run(main())
