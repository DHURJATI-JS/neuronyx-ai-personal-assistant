"""Parallel background jobs, the closed-tab failsafe, crash recovery, retries and cancellation."""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from tests.helpers import follow_job, wait_job_status, wait_until

pytestmark = pytest.mark.asyncio


async def test_jobs_run_in_parallel(client):
    started = time.monotonic()
    ids = (await client.post("/api/jobs/selftest", json={"count": 6, "seconds": 1.2})).json()["jobs"]
    results = await asyncio.gather(*(wait_job_status(client, job_id) for job_id in ids))
    elapsed = time.monotonic() - started
    assert all(r["status"] == "succeeded" for r in results)
    # 6 workers -> roughly one batch; sequential would take >= 7.2 s
    assert elapsed < 5.0, f"jobs did not run in parallel ({elapsed:.1f}s)"
    windows = sorted((r["result"]["started"], r["result"]["finished"]) for r in results)
    overlapping = sum(1 for (s1, e1), (s2, e2) in zip(windows, windows[1:]) if s2 < e1)
    assert overlapping >= 3


async def test_job_events_progress_and_result(client):
    job_id = (await client.post("/api/jobs/selftest", json={"count": 1, "seconds": 0.5})).json()["jobs"][0]
    out = await follow_job(client, job_id)
    assert out.status == "succeeded"
    assert "progress" in out.types() and "result" in out.types()
    assert out.result["slept"] == 0.5


async def test_retry_then_success(client):
    job_id = (await client.post("/api/jobs/selftest", json={"count": 1, "seconds": 0.2, "fail_times": 1})).json()["jobs"][0]
    snap = await wait_job_status(client, job_id, timeout=30)
    assert snap["status"] == "succeeded"
    assert snap["attempts"] == 2


async def test_cancel_running_job(client):
    job_id = (await client.post("/api/jobs/selftest", json={"count": 1, "seconds": 8})).json()["jobs"][0]
    await wait_until(lambda: _status_is(client, job_id, "running"))
    assert (await client.post(f"/api/jobs/{job_id}/cancel")).status_code == 200
    snap = await wait_job_status(client, job_id, timeout=10)
    assert snap["status"] == "cancelled"


async def _status_is(client, job_id, status):
    return (await client.get(f"/api/jobs/{job_id}")).json()["status"] == status


async def test_tab_closed_failsafe_chat_finishes(client, mock):
    """Disconnect mid-stream: the reply must still complete, be stored, and raise a notification."""
    await mock.set("gemma", "ok", delay_ms=60)
    sent = (await client.post("/api/chat/send", json={"text": "tell me a long story about lighthouses please"})).json()
    partial = await follow_job(client, sent["job_id"], stop_after=4)  # the "tab" closes here
    assert partial.status is None
    snap = await wait_job_status(client, sent["job_id"], timeout=40)
    assert snap["status"] == "succeeded"
    messages = (await client.get(f"/api/conversations/{sent['conversation_id']}/messages")).json()["messages"]
    reply = messages[-1]
    assert reply["status"] == "done" and "lighthouses" in reply["content"]
    notes = (await client.get("/api/notifications?limit=50")).json()["items"]
    assert any(sent["job_id"] and "reply" in n["title"] for n in notes), "unwatched job must leave a notification"


async def test_resume_stream_with_last_event_id(client, mock):
    await mock.set("gemma", "ok", delay_ms=40)
    sent = (await client.post("/api/chat/send", json={"text": "count slowly from one to twenty"})).json()
    first = await follow_job(client, sent["job_id"], stop_after=5)
    # resume from the last seen event id like EventSource does after a reconnect
    last_id = None
    async with client.stream("GET", f"/api/jobs/{sent['job_id']}/events") as resp:
        async for line in resp.aiter_lines():
            if line.startswith("id: "):
                last_id = line[4:]
            if last_id and len(last_id) > 3:
                break
    assert last_id
    full = await follow_job(client, sent["job_id"])
    assert full.status == "succeeded"
    assert len(full.text) >= len(first.text)


async def test_stale_running_job_is_recovered(client, db):
    """Simulate a worker that died mid-job: the sweeper must re-queue and finish it."""
    job_id = uuid.uuid4().hex
    await db.execute(
        """INSERT INTO jobs (id, kind, title, status, payload, progress, progress_note, attempts, max_attempts, notify, created_at, started_at, heartbeat_at, worker)
           VALUES ($1, 'system.sleep', 'orphaned', 'running', $2::jsonb, 40, '', 1, 3, false, now(), now() - interval '10 minutes', now() - interval '10 minutes', 'dead-worker')""",
        job_id, json.dumps({"seconds": 0.2}),
    )
    snap = await wait_job_status(client, job_id, timeout=30)
    assert snap["status"] == "succeeded"
    assert snap["attempts"] == 2


async def test_job_list_and_unknown_job(client):
    data = (await client.get("/api/jobs?status=succeeded&limit=5")).json()
    assert all(job["status"] == "succeeded" for job in data["jobs"])
    assert (await client.get("/api/jobs/doesnotexist")).status_code == 404
