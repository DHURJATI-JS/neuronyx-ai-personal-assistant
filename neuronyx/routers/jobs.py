"""Background jobs: list, inspect, cancel and follow over Server-Sent Events."""

from __future__ import annotations

import json
import uuid

import anyio
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from ..core import jobs as jobs_core
from ..db import session_scope
from ..models import Job
from ..redisx import get_redis
from ..security.auth import api_user, page_user
from ..templating import render

router = APIRouter()
TERMINAL = ("succeeded", "failed", "cancelled")
# kinds whose stored payload can simply be run again (no hidden coupling to a chat message, draft or proposal)
RETRYABLE = frozenset({
    "system.sleep", "mail.sync", "memory.extract", "image.generate", "voice.register",
    "office.generate", "office.analyze", "office.modify",
})


def _retryable(kind: str, status: str) -> bool:
    return kind in RETRYABLE and status in ("failed", "cancelled")


def job_json(job: Job) -> dict:
    data = jobs_core.serialize_job(job)
    data["retryable"] = _retryable(job.kind, job.status)
    return data


@router.get("/jobs")
async def jobs_page(request: Request, session=Depends(page_user)):
    return render(request, "jobs.html", page="jobs", title="jobs")


@router.get("/api/jobs")
async def list_jobs(status: str | None = None, limit: int = Query(60, ge=1, le=300), session=Depends(api_user)):
    stmt = select(Job).order_by(Job.created_at.desc()).limit(limit)
    if status == "active":
        stmt = stmt.where(Job.status.in_(("queued", "running")))
    elif status:
        stmt = stmt.where(Job.status == status)
    async with session_scope() as db:
        rows = (await db.execute(stmt)).scalars().all()
    return {"jobs": [job_json(job) for job in rows]}


@router.get("/api/jobs/{job_id}")
async def get_job(job_id: str, session=Depends(api_user)):
    snapshot = await jobs_core.job_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(404, "job not found")
    return {**snapshot, "retryable": _retryable(snapshot["kind"], snapshot["status"])}


@router.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str, session=Depends(api_user)):
    """Run a failed / cancelled task again as a new job with the same input."""
    async with session_scope() as db:
        job = await db.get(Job, job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        if job.status not in ("failed", "cancelled"):
            raise HTTPException(409, "only failed or cancelled tasks can be retried")
        if job.kind not in RETRYABLE:
            raise HTTPException(409, f"'{job.kind}' tasks cannot be re-run from here - start them again where they came from")
        kind, payload, title, notify = job.kind, dict(job.payload or {}), job.title or job.kind, job.notify
    base = title[: -len(" (retry)")] if title.endswith(" (retry)") else title
    new_id = await jobs_core.enqueue(kind, payload, title=f"{base[:190]} (retry)", notify=notify)
    return {"job_id": new_id}


class SelfTestIn(BaseModel):
    count: int = Field(default=6, ge=1, le=16)
    seconds: float = Field(default=2.0, ge=0.1, le=10.0)
    fail_times: int = Field(default=0, ge=0, le=2)


@router.post("/api/jobs/selftest")
async def selftest(body: SelfTestIn, session=Depends(api_user)):
    """Enqueue N sleeping jobs to watch the parallel workers (and the retry logic) in action."""
    ids = []
    for index in range(body.count):
        ids.append(
            await jobs_core.enqueue(
                "system.sleep",
                {"seconds": body.seconds, "fail_times": body.fail_times, "tag": index},
                title=f"self-test #{index + 1} ({body.seconds:g}s)",
                notify=False,
            )
        )
    return {"jobs": ids}


@router.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, session=Depends(api_user)):
    if not await jobs_core.cancel(job_id):
        raise HTTPException(404, "job not found")
    return {"ok": True}


def _sse(event_id: str | None, event: str, data) -> str:
    lines = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(data, separators=(",", ":"), default=str))
    return "\n".join(lines) + "\n\n"


@router.get("/api/jobs/{job_id}/events")
async def job_events(
    job_id: str,
    request: Request,
    last_event_id: str | None = Header(default=None),
    start: str = Query("0", alias="from", max_length=40),
    session=Depends(api_user),
):
    snapshot = await jobs_core.job_snapshot(job_id)
    if snapshot is None:
        raise HTTPException(404, "job not found")
    cursor = last_event_id or start or "0"
    if not all(ch.isdigit() or ch == "-" for ch in cursor):
        cursor = "0"
    redis = get_redis()
    conn_id = uuid.uuid4().hex

    async def stream():
        await jobs_core.watcher_beat(job_id, conn_id)
        position = cursor
        try:
            yield "retry: 1500\n\n"
            yield _sse(None, "snapshot", snapshot)
            quiet_rounds = 0
            while True:
                if await request.is_disconnected():
                    return
                await jobs_core.watcher_beat(job_id, conn_id)
                events = await jobs_core.read_events(job_id, position, block_ms=8000)
                if not events:
                    quiet_rounds += 1
                    current = await jobs_core.job_snapshot(job_id)
                    if current and current["status"] in TERMINAL and quiet_rounds >= 1 and not await redis.exists(jobs_core.events_key(job_id)):
                        yield _sse(None, "result" if current["status"] == "succeeded" else "error",
                                   current["result"] if current["status"] == "succeeded" else {"error": current["error"]})
                        yield _sse(None, "end", {"status": current["status"]})
                        return
                    yield ": keep-alive\n\n"
                    continue
                quiet_rounds = 0
                for event_id, event_type, data in events:
                    position = event_id
                    yield _sse(event_id, event_type, data)
                    if event_type == "end":
                        return
        finally:
            # Starlette cancels this generator on disconnect and anyio cancellation is level-triggered:
            # shield the cleanup or it would never run (and the job would think a tab is still open).
            with anyio.CancelScope(shield=True):
                await jobs_core.watcher_leave(job_id, conn_id)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"cache-control": "no-store", "x-accel-buffering": "no", "connection": "keep-alive"},
    )
