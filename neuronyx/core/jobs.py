"""Durable, parallel background jobs (the "tab closed" failsafe).

* Every job is a row in ``jobs`` (PostgreSQL) - the source of truth.
* Job ids are delivered through a Redis Stream consumed by a consumer group, so
  N workers (in this process and/or ``python -m neuronyx worker``) run jobs in
  parallel with at-least-once delivery.
* A worker claims a job with ``UPDATE ... WHERE status='queued'`` - duplicate
  deliveries are therefore harmless (idempotent claim).
* Running jobs heartbeat every few seconds; a sweeper re-queues jobs whose
  worker died, and startup recovery re-publishes queued jobs.
* Progress and streamed text are appended to a per-job Redis Stream. Browsers
  follow it over SSE and resume with ``Last-Event-ID`` after a reconnect. If the
  tab is closed the job simply finishes and its result stays in the database;
  when nobody was watching, a notification is created.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.exceptions import ResponseError
from sqlalchemy import select, text, update

from ..config import get_settings
from ..db import session_scope
from ..models import Job, Notification, new_id
from ..redisx import get_redis, key

log = logging.getLogger("neuronyx.jobs")

STREAM = key("jobs", "stream")
GROUP = "nyx-workers"
EVENTS_MAXLEN = 6000
EVENTS_TTL = 24 * 3600

def _timing() -> tuple[float, float, float]:
    settings = get_settings()
    return settings.job_heartbeat_s, settings.job_stale_s, settings.job_sweep_s

Handler = Callable[["JobContext"], Awaitable[dict[str, Any] | None]]
_HANDLERS: dict[str, Handler] = {}


class JobCancelled(Exception):
    pass


class JobFatal(Exception):
    """A failure that must not be retried."""


def handler(kind: str) -> Callable[[Handler], Handler]:
    def register(fn: Handler) -> Handler:
        _HANDLERS[kind] = fn
        return fn

    return register


def registered_kinds() -> list[str]:
    return sorted(_HANDLERS)


def events_key(job_id: str) -> str:
    return key("job", job_id, "ev")


def cancel_key(job_id: str) -> str:
    return key("job", job_id, "cancel")


def watchers_key(job_id: str) -> str:
    return key("job", job_id, "watchers")


WATCHER_STALE_S = 20


async def watcher_beat(job_id: str, conn_id: str) -> None:
    """Called by every open SSE connection at least every few seconds (sorted set: member -> last beat)."""
    redis = get_redis()
    name = watchers_key(job_id)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zadd(name, {conn_id: time.time()})
        pipe.expire(name, 3600)
        await pipe.execute()


async def watcher_leave(job_id: str, conn_id: str) -> None:
    await get_redis().zrem(watchers_key(job_id), conn_id)


async def active_watchers(job_id: str) -> int:
    """Open browser tabs following this job; connections that stopped beating are ignored."""
    redis = get_redis()
    name = watchers_key(job_id)
    await redis.zremrangebyscore(name, 0, time.time() - WATCHER_STALE_S)
    return int(await redis.zcard(name))


async def emit(job_id: str, event_type: str, data: Any = None) -> str:
    redis = get_redis()
    name = events_key(job_id)
    payload = json.dumps(data, separators=(",", ":"), default=str)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.xadd(name, {"t": event_type, "d": payload}, maxlen=EVENTS_MAXLEN, approximate=True)
        pipe.expire(name, EVENTS_TTL)
        event_id, _ = await pipe.execute()
    return event_id.decode() if isinstance(event_id, bytes) else str(event_id)


@dataclass(slots=True)
class JobContext:
    job_id: str
    kind: str
    payload: dict[str, Any]
    attempt: int
    title: str = ""
    _last_progress: float = field(default=0.0)

    async def emit(self, event_type: str, data: Any = None) -> str:
        return await emit(self.job_id, event_type, data)

    async def delta(self, chunk: str) -> None:
        if chunk:
            await emit(self.job_id, "delta", {"text": chunk})

    async def progress(self, pct: int, note: str = "") -> None:
        pct = max(0, min(100, int(pct)))
        await emit(self.job_id, "progress", {"pct": pct, "note": note})
        loop_time = asyncio.get_running_loop().time()
        if loop_time - self._last_progress >= 1.0 or pct in (0, 100):
            self._last_progress = loop_time
            async with session_scope() as db:
                await db.execute(
                    update(Job).where(Job.id == self.job_id).values(progress=pct, progress_note=note[:200])
                )

    async def cancelled(self) -> bool:
        return bool(await get_redis().exists(cancel_key(self.job_id)))

    async def check_cancel(self) -> None:
        if await self.cancelled():
            raise JobCancelled()


# ------------------------------------------------------------------ enqueue
def published_key(job_id: str) -> str:
    return key("job", job_id, "pub")


async def publish(job_id: str) -> None:
    redis = get_redis()
    async with redis.pipeline(transaction=False) as pipe:
        pipe.xadd(STREAM, {"id": job_id}, maxlen=100_000, approximate=True)
        pipe.set(published_key(job_id), b"1", ex=300)
        await pipe.execute()


async def enqueue(
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    title: str = "",
    notify: bool = True,
    max_attempts: int | None = None,
    job_id: str | None = None,
) -> str:
    """Persist a job, then publish it. Returns the job id."""
    if kind not in _HANDLERS:
        raise KeyError(f"no handler registered for job kind {kind!r}")
    job_id = job_id or new_id()
    async with session_scope() as db:
        db.add(
            Job(
                id=job_id,
                kind=kind,
                title=title[:200] or kind,
                payload=payload or {},
                notify=notify,
                max_attempts=max_attempts or get_settings().job_max_attempts,
            )
        )
    await emit(job_id, "queued", {"kind": kind, "title": title})
    await publish(job_id)
    return job_id


async def cancel(job_id: str) -> bool:
    redis = get_redis()
    await redis.set(cancel_key(job_id), b"1", ex=EVENTS_TTL)
    async with session_scope() as db:
        result = await db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == "queued")
            .values(status="cancelled", finished_at=datetime.now(UTC))
            .returning(Job.id)
        )
        was_queued = result.scalar_one_or_none() is not None
        exists = await db.get(Job, job_id)
    if was_queued:
        await emit(job_id, "end", {"status": "cancelled"})
    return exists is not None


async def read_events(job_id: str, last_id: str = "0", block_ms: int = 15000) -> list[tuple[str, str, Any]]:
    response = await get_redis().xread({events_key(job_id): last_id}, count=500, block=block_ms)
    events: list[tuple[str, str, Any]] = []
    for _stream, entries in response or []:
        for event_id, fields in entries:
            eid = event_id.decode() if isinstance(event_id, bytes) else str(event_id)
            etype = fields.get(b"t", b"").decode()
            raw = fields.get(b"d", b"null")
            events.append((eid, etype, json.loads(raw)))
    return events


# ------------------------------------------------------------------ workers
class WorkerPool:
    def __init__(self, concurrency: int, name: str | None = None) -> None:
        self.concurrency = max(1, concurrency)
        self.name = name or f"{socket.gethostname()}-{os.getpid()}"
        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()
        self.active: dict[str, str] = {}  # job id -> kind

    async def start(self, extra_loops: list[Callable[[asyncio.Event], Awaitable[None]]] | None = None) -> None:
        redis = get_redis()
        try:
            await redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        await self.recover(startup=True)
        for index in range(self.concurrency):
            self._tasks.append(asyncio.create_task(self._worker(index), name=f"nyx-worker-{index}"))
        self._tasks.append(asyncio.create_task(self._sweeper(), name="nyx-job-sweeper"))
        for loop_fn in extra_loops or []:
            self._tasks.append(asyncio.create_task(loop_fn(self._stopping)))
        log.info("worker pool %s started with %d workers", self.name, self.concurrency)

    async def stop(self) -> None:
        self._stopping.set()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

    async def recover(self, startup: bool = False) -> int:
        """Re-queue jobs whose worker stopped heart-beating; re-publish queued ones."""
        cutoff = datetime.now(UTC) - timedelta(seconds=_timing()[1])
        async with session_scope() as db:
            stale = await db.execute(
                update(Job)
                .where(Job.status == "running", (Job.heartbeat_at.is_(None)) | (Job.heartbeat_at < cutoff))
                .values(status="queued", worker=None)
                .returning(Job.id)
            )
            requeued = [row[0] for row in stale.all()]
            queued_cutoff = datetime.now(UTC) - timedelta(seconds=0 if startup else 30)
            pending = await db.execute(
                select(Job.id).where(Job.status == "queued", Job.created_at <= queued_cutoff).limit(500)
            )
            queued_ids = [row[0] for row in pending.all()]
        if not startup and queued_ids:
            # only re-publish jobs whose last delivery is old enough to have been lost
            redis = get_redis()
            async with redis.pipeline(transaction=False) as pipe:
                for job_id in queued_ids:
                    pipe.exists(published_key(job_id))
                flags = await pipe.execute()
            queued_ids = [job_id for job_id, flag in zip(queued_ids, flags) if not flag]
        to_publish = set(requeued) | set(queued_ids)
        for job_id in to_publish:
            if job_id in requeued:
                await emit(job_id, "requeued", {"reason": "worker stopped responding"})
            await publish(job_id)
        if requeued:
            log.warning("re-queued %d stale jobs", len(requeued))
        return len(to_publish)

    async def _sweeper(self) -> None:
        while not self._stopping.is_set():
            try:
                await asyncio.sleep(_timing()[2])
                await self.recover()
                # messages delivered to dead consumers: acknowledge, the DB sweeper re-publishes
                redis = get_redis()
                claimed = await redis.xautoclaim(STREAM, GROUP, self.name, min_idle_time=120_000, start_id="0-0", count=50)
                entries = claimed[1] if len(claimed) > 1 else []
                for entry_id, _fields in entries:
                    await redis.xack(STREAM, GROUP, entry_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - keep the sweeper alive
                log.exception("job sweeper iteration failed")

    async def _worker(self, index: int) -> None:
        consumer = f"{self.name}-{index}"
        redis = get_redis()
        while not self._stopping.is_set():
            try:
                response = await redis.xreadgroup(GROUP, consumer, {STREAM: ">"}, count=1, block=5000)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("xreadgroup failed; retrying")
                await asyncio.sleep(2)
                continue
            for _stream, entries in response or []:
                for entry_id, fields in entries:
                    job_id = fields.get(b"id", b"").decode()
                    try:
                        await self._run(job_id, consumer)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        log.exception("unexpected error while running job %s", job_id)
                    finally:
                        await redis.xack(STREAM, GROUP, entry_id)

    async def _heartbeat(self, job_id: str) -> None:
        while True:
            await asyncio.sleep(_timing()[0])
            async with session_scope() as db:
                await db.execute(update(Job).where(Job.id == job_id).values(heartbeat_at=datetime.now(UTC)))

    async def _run(self, job_id: str, consumer: str) -> None:
        if not job_id:
            return
        now = datetime.now(UTC)
        async with session_scope() as db:
            claimed = await db.execute(
                update(Job)
                .where(Job.id == job_id, Job.status == "queued")
                .values(status="running", started_at=now, heartbeat_at=now, worker=consumer, attempts=Job.attempts + 1)
                .returning(Job.kind, Job.payload, Job.attempts, Job.max_attempts, Job.title, Job.notify)
            )
            row = claimed.one_or_none()
        if row is None:
            return  # already taken, finished or cancelled
        kind, payload, attempts, max_attempts, title, notify = row
        fn = _HANDLERS.get(kind)
        ctx = JobContext(job_id=job_id, kind=kind, payload=payload or {}, attempt=attempts, title=title)
        self.active[job_id] = kind
        beat = asyncio.create_task(self._heartbeat(job_id))
        await ctx.emit("start", {"kind": kind, "attempt": attempts})
        status, error, result = "succeeded", None, None
        try:
            if fn is None:
                raise JobFatal(f"no handler for {kind}")
            await ctx.check_cancel()
            result = await fn(ctx)
        except JobCancelled:
            status = "cancelled"
        except asyncio.CancelledError:
            status = "queued"  # shutting down: hand the job back
            raise
        except JobFatal as exc:
            status, error = "failed", str(exc)
        except Exception as exc:  # noqa: BLE001 - retry anything unexpected
            error = f"{type(exc).__name__}: {exc}"
            status = "retry" if attempts < max_attempts else "failed"
            log.warning("job %s (%s) attempt %d failed: %s", job_id, kind, attempts, error)
            log.debug("%s", traceback.format_exc())
        finally:
            beat.cancel()
            self.active.pop(job_id, None)
            await self._finish(ctx, status, result, error, notify, attempts)

    async def _finish(self, ctx: JobContext, status: str, result: dict | None, error: str | None, notify: bool, attempts: int) -> None:
        job_id = ctx.job_id
        finished = datetime.now(UTC)
        if status in ("retry", "queued"):
            async with session_scope() as db:
                await db.execute(
                    update(Job).where(Job.id == job_id).values(status="queued", error=error, worker=None, heartbeat_at=None)
                )
            if status == "retry":
                delay = min(60, 4 * attempts * attempts)
                await ctx.emit("retry", {"error": error, "in_seconds": delay})
                asyncio.get_running_loop().call_later(delay, lambda: asyncio.ensure_future(publish(job_id)))
            return
        async with session_scope() as db:
            await db.execute(
                update(Job)
                .where(Job.id == job_id)
                .values(
                    status=status,
                    result=result,
                    error=error,
                    finished_at=finished,
                    progress=100 if status == "succeeded" else Job.progress,
                )
            )
            watchers = await active_watchers(job_id)
            if notify and (watchers <= 0 or status == "failed"):
                label = ctx.title or ctx.kind
                link = (result or {}).get("link", "") if isinstance(result, dict) else ""
                if status == "succeeded":
                    db.add(Notification(kind="success", title=f"Finished: {label}", body="Completed while you were away.", link=link or "/jobs"))
                elif status == "failed":
                    db.add(Notification(kind="error", title=f"Failed: {label}", body=(error or "")[:500], link="/jobs"))
        if status == "succeeded":
            await ctx.emit("result", result)
        elif status == "failed":
            await ctx.emit("error", {"error": error})
        await ctx.emit("end", {"status": status})


@handler("system.sleep")
async def sleep_job(ctx: JobContext) -> dict[str, Any]:
    """Diagnostics job: sleeps in steps with progress (used by the parallel self-test and the test-suite)."""
    seconds = max(0.0, min(float(ctx.payload.get("seconds", 1.0)), 120.0))
    steps = max(1, int(seconds * 4))
    loop = asyncio.get_running_loop()
    started = loop.time()
    for step in range(steps):
        await asyncio.sleep(seconds / steps)
        await ctx.check_cancel()
        await ctx.progress(int((step + 1) * 100 / steps), f"step {step + 1}/{steps}")
    if ctx.payload.get("fail_times", 0) >= ctx.attempt:
        raise RuntimeError(f"planned failure on attempt {ctx.attempt}")
    return {"slept": seconds, "attempt": ctx.attempt, "started": started, "finished": loop.time(), "tag": ctx.payload.get("tag")}


async def job_snapshot(job_id: str) -> dict[str, Any] | None:
    async with session_scope() as db:
        job = await db.get(Job, job_id)
        if job is None:
            return None
        return serialize_job(job)


def serialize_job(job: Job) -> dict[str, Any]:
    return {
        "id": job.id,
        "kind": job.kind,
        "title": job.title,
        "status": job.status,
        "progress": job.progress,
        "progress_note": job.progress_note,
        "attempts": job.attempts,
        "error": job.error,
        "result": job.result,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


async def purge_old_jobs(days: int = 14) -> int:
    async with session_scope() as db:
        result = await db.execute(
            text("DELETE FROM jobs WHERE finished_at < now() - make_interval(days => :d) AND status IN ('succeeded','failed','cancelled')"),
            {"d": days},
        )
        return result.rowcount or 0
