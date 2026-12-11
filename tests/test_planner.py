"""Planner: streamed plan jobs, routing, failsafe, history, actions, Word export."""

from __future__ import annotations

import importlib.util

import pytest

from tests.helpers import follow_job, queries, wait_job_status, wait_until

pytestmark = pytest.mark.asyncio


async def create(client, kind, **request):
    resp = await client.post("/api/plans", json={"kind": kind, "request": request})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_trip_plan_streams_and_is_stored(client):
    plan = await create(client, "trip", destination="Kyoto", days=3, interests=["food", "temples"], budget="1500", currency="USD")
    assert plan["title"] == "3-day trip to Kyoto" and plan["status"] == "queued"
    out = await follow_job(client, plan["job_id"])
    assert out.status == "succeeded" and out.provider == "gemma"
    assert "### Day 3" in out.text and "## Budget estimate" in out.text
    stored = (await client.get(f"/api/plans/{plan['id']}")).json()
    assert stored["status"] == "done" and stored["output"] == out.text.strip()
    assert stored["request"]["interests"] == ["food", "temples"]


async def test_validation(client):
    assert (await client.post("/api/plans", json={"kind": "trip", "request": {"days": 2}})).status_code == 422
    assert (await client.post("/api/plans", json={"kind": "vacation", "request": {}})).status_code == 422
    assert (await client.get("/api/plans/999999")).status_code == 404


async def test_code_plan_routes_to_qwen(client, mock):
    plan = await create(client, "code", project="habit tracker", description="track daily habits with reminders")
    out = await follow_job(client, plan["job_id"])
    assert out.provider == "qwen"
    assert "```text" in out.text
    log = await mock.requests()
    assert log[-1]["provider"] == "qwen" and log[-1]["task"] == "plan_code"


async def test_business_study_event(client):
    for kind, request, marker in [
        ("business", {"problem": "online orders dropped 30%"}, "Root cause - 5 whys"),
        ("study", {"subject": "linear algebra", "hours_per_day": 2}, "Weekly schedule"),
        ("event", {"event_type": "30th birthday", "guests": 25}, "Day-of schedule"),
    ]:
        plan = await create(client, kind, **request)
        out = await follow_job(client, plan["job_id"])
        assert out.status == "succeeded" and marker in out.text, kind


async def test_plan_survives_closed_tab(client, mock):
    await mock.set("gemma", "ok", delay_ms=25)
    plan = await create(client, "trip", destination="Lisbon", days=4)
    partial = await follow_job(client, plan["job_id"], stop_after=4)
    assert partial.status is None
    snap = await wait_job_status(client, plan["job_id"], timeout=60)
    assert snap["status"] == "succeeded"
    stored = (await client.get(f"/api/plans/{plan['id']}")).json()
    assert stored["status"] == "done" and "### Day 4" in stored["output"]
    notes = (await client.get("/api/notifications?limit=50")).json()["items"]
    assert any("Lisbon" in n["title"] for n in notes), "an unwatched plan leaves a notification"


async def test_history_constant_queries_and_delete(client):
    first = await client.get("/api/plans")
    made = [await create(client, "study", subject=f"topic {n}") for n in range(5)]
    for plan in made:
        await wait_job_status(client, plan["job_id"])
    second = await client.get("/api/plans")
    assert queries(second) == queries(first)
    assert len((await client.get("/api/plans?kind=study")).json()["plans"]) >= 5
    assert (await client.delete(f"/api/plans/{made[0]['id']}")).status_code == 200
    assert (await client.get(f"/api/plans/{made[0]['id']}")).status_code == 404


async def _proposed(client, text, kind):
    created = (await client.post("/api/actions/propose", json={"text": text})).json()["actions"]
    assert created and created[0]["kind"] == kind, created
    action_id = created[0]["id"]

    async def ready():
        action = (await client.get(f"/api/actions/{action_id}")).json()
        return action if action["status"] == "proposed" else None

    return await wait_until(ready, timeout=30)


async def test_trip_action_accept(client):
    action = await _proposed(client, "plan a 2-day trip to Porto", "plan.trip")
    preview = action["preview"]
    assert "Porto" in preview["title"] and "### Day 2" in preview["markdown"]
    accepted = (await client.post(f"/api/actions/{action['id']}/accept", json={})).json()
    assert accepted["result"]["link"] == f"/planner?plan={preview['plan_id']}"
    assert (await client.get(f"/api/plans/{preview['plan_id']}")).json()["status"] == "done"


async def test_business_action_decline_discards_plan(client):
    action = await _proposed(client, "solve my business problem: sales are down this quarter", "plan.business")
    plan_id = action["preview"]["plan_id"]
    assert (await client.get(f"/api/plans/{plan_id}")).status_code == 200
    assert (await client.post(f"/api/actions/{action['id']}/decline")).json()["status"] == "declined"
    assert (await client.get(f"/api/plans/{plan_id}")).status_code == 404


@pytest.mark.skipif(importlib.util.find_spec("neuronyx.services.office.word") is None, reason="office module not available")
async def test_export_to_word(client, db, data_dir):
    plan = await create(client, "trip", destination="Oslo", days=2)
    await wait_job_status(client, plan["job_id"])
    resp = await client.post(f"/api/plans/{plan['id']}/export")
    assert resp.status_code == 200, resp.text
    exported = resp.json()
    assert exported["rel_path"].startswith("plans/") and exported["rel_path"].endswith(".docx")
    assert (data_dir / "workspace" / exported["rel_path"]).read_bytes()[:2] == b"PK"
    versions = await db.fetchval("SELECT count(*) FROM file_versions WHERE file_id = $1", exported["file_id"])
    assert versions == 1
    again = (await client.post(f"/api/plans/{plan['id']}/export")).json()
    assert again["version"] == 2, "re-exporting creates a new version in PostgreSQL"


async def test_planner_page_renders(client):
    resp = await client.get("/planner?kind=code")
    assert resp.status_code == 200 and 'data-page="planner"' in resp.text and 'data-form="code"' in resp.text
