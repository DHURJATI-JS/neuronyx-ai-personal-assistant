"""Conversation export (Markdown / text / JSON downloads behind the chat right-click menu) and job retry."""

from __future__ import annotations

import pytest

from tests.helpers import follow_job, queries, wait_job_status

pytestmark = pytest.mark.asyncio


async def chat(client, text, **extra):
    sent = (await client.post("/api/chat/send", json={"text": text, **extra})).json()
    out = await follow_job(client, sent["job_id"])
    assert out.status == "succeeded", out.error
    return sent


async def conversation(client, turns: int, first: str) -> int:
    cid = (await chat(client, first))["conversation_id"]
    for i in range(turns - 1):
        await chat(client, f"follow-up number {i + 2} about {first}", conversation_id=cid)
    return cid


def filename(resp) -> str:
    disposition = resp.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    return disposition.split('filename="', 1)[1].rstrip('"')


async def test_export_markdown_text_and_json(client):
    cid = await conversation(client, 2, "plan a 3 day trip to Kyoto in spring")
    await client.patch(f"/api/conversations/{cid}", json={"title": 'Kyoto / Nara: "spring" trip ✈'})

    md = await client.get(f"/api/conversations/{cid}/export?format=md")
    assert md.status_code == 200
    assert md.headers["content-type"].startswith("text/markdown")
    assert "no-store" in md.headers["cache-control"]
    name = filename(md)
    assert name == f"kyoto-nara-spring-trip-{cid}.md"  # ASCII-only, header-safe, no quotes or slashes
    text = md.text
    assert text.startswith('# Kyoto / Nara: "spring" trip ✈')
    assert text.count("\n### ") == 4
    assert "### You · " in text and "plan a 3 day trip to Kyoto in spring" in text
    assert "follow-up number 2" in text
    assert "gemma" in text  # provider / model of the replies
    assert "without liability" in text  # the disclaimer travels with the file

    txt = await client.get(f"/api/conversations/{cid}/export?format=txt")
    assert txt.status_code == 200 and txt.headers["content-type"].startswith("text/plain")
    assert filename(txt).endswith(f"-{cid}.txt")
    assert "] You:" in txt.text and "plan a 3 day trip to Kyoto" in txt.text

    js = await client.get(f"/api/conversations/{cid}/export?format=json")
    assert js.headers["content-type"].startswith("application/json")
    data = js.json()
    assert data["app"] == "NEURONYX" and data["conversation"]["id"] == cid
    assert [m["role"] for m in data["messages"]] == ["user", "assistant", "user", "assistant"]
    assert data["messages"][1]["provider"] == "gemma" and data["messages"][1]["content"]
    assert all(m["created_at"].endswith("+00:00") for m in data["messages"])
    assert "disclaimer" in data


async def test_export_queries_do_not_grow_with_the_conversation(client):
    small = await conversation(client, 1, "name ideas for a cat")
    big = await conversation(client, 3, "name ideas for a dog")
    a = await client.get(f"/api/conversations/{small}/export?format=md")
    b = await client.get(f"/api/conversations/{big}/export?format=md")
    assert a.status_code == b.status_code == 200
    assert queries(a) == queries(b) <= 2


async def test_export_errors_and_auth(client, anon):
    assert (await client.get("/api/conversations/987654321/export")).status_code == 404
    cid = await conversation(client, 1, "hello there")
    assert (await client.get(f"/api/conversations/{cid}/export?format=exe")).status_code == 422
    assert (await anon.get(f"/api/conversations/{cid}/export")).status_code in (401, 403)
    untitled = (await client.post("/api/conversations", json={"title": "★★★"})).json()["id"]
    empty = await client.get(f"/api/conversations/{untitled}/export")
    assert empty.status_code == 200 and filename(empty) == f"chat-{untitled}.md"
    assert "- messages: 0" in empty.text


async def test_retry_a_cancelled_job_and_refuse_the_rest(client, mock):
    job_id = (await client.post("/api/jobs/selftest", json={"count": 1, "seconds": 10})).json()["jobs"][0]
    await wait_job_status(client, job_id, statuses=("running",), timeout=20)
    assert (await client.post(f"/api/jobs/{job_id}/retry")).status_code == 409  # still running
    await client.post(f"/api/jobs/{job_id}/cancel")
    cancelled = await wait_job_status(client, job_id, statuses=("cancelled",), timeout=20)
    assert cancelled["status"] == "cancelled"
    assert (await client.get(f"/api/jobs/{job_id}")).json()["retryable"] is True
    listed = (await client.get("/api/jobs?limit=20")).json()["jobs"]
    assert next(j for j in listed if j["id"] == job_id)["retryable"] is True

    again = await client.post(f"/api/jobs/{job_id}/retry")
    assert again.status_code == 200
    new_id = again.json()["job_id"]
    assert new_id != job_id
    fresh = (await client.get(f"/api/jobs/{new_id}")).json()
    assert fresh["kind"] == "system.sleep" and fresh["title"].endswith("(retry)") and not fresh["title"].endswith("(retry) (retry)")
    await client.post(f"/api/jobs/{new_id}/cancel")
    await wait_job_status(client, new_id, statuses=("cancelled",), timeout=20)
    third = (await client.post(f"/api/jobs/{new_id}/retry")).json()["job_id"]
    assert (await client.get(f"/api/jobs/{third}")).json()["title"].count("(retry)") == 1
    await client.post(f"/api/jobs/{third}/cancel")

    # chat replies are tied to a message: they are regenerated from the chat, not re-run from the job list
    await mock.set("gemma", "ok", delay_ms=4000)
    sent = (await client.post("/api/chat/send", json={"text": "tell me a long story about the sea"})).json()
    await client.post(f"/api/chat/messages/{sent['assistant_message']['id']}/stop")
    await wait_job_status(client, sent["job_id"], statuses=("cancelled", "failed", "succeeded"), timeout=30)
    refused = await client.post(f"/api/jobs/{sent['job_id']}/retry")
    assert refused.status_code == 409
    assert (await client.post("/api/jobs/" + "0" * 32 + "/retry")).status_code == 404
