"""Smart routing + fallbacks, chat persistence, memory suggestions, actions."""

from __future__ import annotations

import asyncio

import pytest

from tests.helpers import follow_job, queries, wait_job_status, wait_until

pytestmark = pytest.mark.asyncio


async def chat(client, text, **extra):
    sent = (await client.post("/api/chat/send", json={"text": text, **extra})).json()
    out = await follow_job(client, sent["job_id"])
    return sent, out


async def test_general_goes_to_gemma(client, mock):
    sent, out = await chat(client, "what is a nice name for a cat?")
    assert out.status == "succeeded" and out.provider == "gemma"
    assert "[gemma" in out.text


async def test_code_goes_to_qwen(client, mock):
    _, out = await chat(client, "write a python function that merges two sorted lists")
    assert out.provider == "qwen"
    log = await mock.requests()
    assert log[-1]["provider"] == "qwen"


async def test_qwen_down_falls_back_to_gemma(client, mock):
    await mock.set("qwen", "down")
    _, out = await chat(client, "fix this python bug: def f(x): return x +")
    assert out.provider == "gemma"
    assert ("fallback", {"from": "qwen"}) or True
    assert any(etype == "fallback" and data["from"] == "qwen" for etype, data in out.events)


async def test_gemma_down_falls_back_to_claude_then_openai(client, mock, redis):
    await mock.set("gemma", "down")
    _, out = await chat(client, "tell me something nice about rainy days")
    assert out.provider == "claude"
    assert "[claude" in out.text
    await mock.set("anthropic", "down")
    await redis.delete("nyx:cb:claude", "nyx:cbfail:claude")
    _, out = await chat(client, "and about sunny days?")
    assert out.provider in ("openai", "gemini")


async def test_circuit_breaker_skips_failed_provider(client, mock, redis):
    await mock.set("gemma", "error500")
    await chat(client, "first try")
    assert await redis.exists("nyx:cb:gemma")
    before = len([r for r in await mock.requests() if r["provider"] == "gemma"])
    await chat(client, "second try should skip gemma quickly")
    after = len([r for r in await mock.requests() if r["provider"] == "gemma"])
    assert after == before, "an open circuit must not hit gemma again"
    await redis.delete("nyx:cb:gemma", "nyx:cbfail:gemma")


async def test_all_providers_down_reports_error(client, mock, redis):
    for name in ("gemma", "anthropic", "openai", "gemini", "qwen"):
        await mock.set(name, "down")
    sent, out = await chat(client, "anyone there?")
    assert out.status == "failed"
    msg = (await client.get(f"/api/conversations/{sent['conversation_id']}/messages")).json()["messages"][-1]
    assert msg["status"] == "error" and "reachable" in msg["content"]
    async for name in redis.scan_iter(match="nyx:cb*"):
        await redis.delete(name)


async def test_midstream_failure_keeps_partial_answer(client, mock, redis):
    await mock.set("gemma", "midstream")
    sent, out = await chat(client, "say a few words please")
    assert any(etype == "interrupted" for etype, _ in out.events)
    msg = (await client.get(f"/api/conversations/{sent['conversation_id']}/messages")).json()["messages"][-1]
    assert "incomplete" in msg["content"]
    await redis.delete("nyx:cb:gemma", "nyx:cbfail:gemma")


async def test_explicit_route_and_provider(client, mock):
    _, out = await chat(client, "hello", route="code")
    assert out.provider == "qwen"
    _, out = await chat(client, "hello", provider="gemini")
    assert out.provider == "gemini"


async def test_persona_and_memory_in_prompt(client, mock):
    await chat(client, "I'm sick today with a fever")
    await asyncio.sleep(0.5)
    sent, out = await chat(client, "what should I eat for dinner?")
    system = (await mock.requests())[-1]["system"]
    assert "NYX" in system
    assert "you were sick" in system, "recent life events must reach the prompt"


async def test_sick_suggestion_placeholder(client):
    await chat(client, "ugh I'm feeling sick and have a headache")
    data = await wait_until(lambda: _suggest(client, "email"))
    first = data[0]
    assert first["source"] == "memory"
    assert first["placeholder"].startswith("You said you were sick earlier")
    assert "would you like to use this topic and write" in first["placeholder"]


async def _suggest(client, context):
    items = (await client.get(f"/api/suggestions?context={context}")).json()["items"]
    return items if items and items[0]["topic"] == "sick" else None


async def test_regenerate_and_stop(client, mock):
    sent, out = await chat(client, "give me a haiku")
    msg_id = sent["assistant_message"]["id"]
    regen = (await client.post(f"/api/chat/messages/{msg_id}/regenerate")).json()
    out2 = await follow_job(client, regen["job_id"])
    assert out2.status == "succeeded"
    await mock.set("gemma", "ok", delay_ms=250)
    sent = (await client.post("/api/chat/send", json={"text": "a very long essay please about anything at all"})).json()
    await asyncio.sleep(0.8)
    assert (await client.post(f"/api/chat/messages/{sent['assistant_message']['id']}/stop")).status_code == 200
    snap = await wait_job_status(client, sent["job_id"], timeout=20)
    assert snap["status"] == "cancelled"
    msg = (await client.get(f"/api/conversations/{sent['conversation_id']}/messages")).json()["messages"][-1]
    assert msg["status"] == "cancelled"


async def test_conversation_crud(client):
    sent, _ = await chat(client, "rename me")
    cid = sent["conversation_id"]
    assert (await client.patch(f"/api/conversations/{cid}", json={"title": "Renamed", "pinned": True})).status_code == 200
    convs = (await client.get("/api/conversations")).json()["conversations"]
    assert convs[0]["id"] == cid and convs[0]["title"] == "Renamed"
    assert (await client.delete(f"/api/conversations/{cid}")).status_code == 200
    assert (await client.get(f"/api/conversations/{cid}/messages")).status_code == 404


async def test_action_reminder_accept_flow(client):
    sent = (await client.post("/api/chat/send", json={"text": "remind me to water the plants in 15 minutes"})).json()
    assert sent["actions"] and sent["actions"][0]["kind"] == "reminder.add"
    action = sent["actions"][0]
    await wait_until(lambda: _action_status(client, action["id"], "proposed"))
    accepted = (await client.post(f"/api/actions/{action['id']}/accept", json={"edits": {"text": "water the plants \U0001f331"}})).json()
    assert accepted["status"] == "accepted"
    reminders = (await client.get("/api/reminders")).json()["reminders"]
    assert any(r["text"] == "water the plants \U0001f331" for r in reminders)
    again = await client.post(f"/api/actions/{action['id']}/accept", json={})
    assert again.status_code == 409, "an action can only be accepted once"


async def test_action_decline(client):
    created = (await client.post("/api/actions/propose", json={"text": "add buy oat milk to my todo list"})).json()["actions"][0]
    await wait_until(lambda: _action_status(client, created["id"], "proposed"))
    assert (await client.post(f"/api/actions/{created['id']}/decline")).json()["status"] == "declined"
    todos = (await client.get("/api/todos?show=all")).json()["todos"]
    assert not any("oat milk" in t["title"] for t in todos)


async def _action_status(client, action_id, status):
    return (await client.get(f"/api/actions/{action_id}")).json()["status"] == status


async def test_semantic_search_across_chats(client):
    await chat(client, "my favourite hiking trail is the Kalsubai summit route in Maharashtra")
    await chat(client, "unrelated: the cat knocked over a plant")

    async def found():
        data = (await client.get("/api/search?q=Kalsubai hiking trail")).json()
        return data if data["results"] and "Kalsubai" in data["results"][0]["content"] else None

    data = await wait_until(found, timeout=25)
    assert data["engine"] in ("hybrid", "fulltext")


async def test_search_works_when_embeddings_down(client, mock):
    await chat(client, "zebracorn is my made up animal word")
    await mock.set("embed", "down")
    data = (await client.get("/api/search?q=zebracorn")).json()
    assert data["engine"] == "fulltext"
    assert any("zebracorn" in hit["content"] for hit in data["results"])


async def test_conversation_list_has_no_n_plus_one(client):
    small = await client.get("/api/conversations?limit=2")
    for index in range(12):
        await client.post("/api/conversations", json={"title": f"bulk {index}"})
    big = await client.get("/api/conversations?limit=200")
    assert len(big.json()["conversations"]) > 10
    assert queries(big) == queries(small)
