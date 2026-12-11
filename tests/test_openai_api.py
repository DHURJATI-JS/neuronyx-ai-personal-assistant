"""API keys + the OpenAI-compatible endpoint."""

from __future__ import annotations

import json

import httpx
import pytest

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def api_key(client):
    created = (await client.post("/api/apikeys", json={"name": "pytest"})).json()
    assert created["key"].startswith("nyx_")
    yield created
    await client.delete(f"/api/apikeys/{created['record']['id']}")


async def test_keys_are_listed_without_secret(client, api_key):
    keys = (await client.get("/api/apikeys")).json()["keys"]
    entry = next(k for k in keys if k["id"] == api_key["record"]["id"])
    assert entry["prefix"] == api_key["key"][:12]
    assert api_key["key"] not in json.dumps(keys)


async def test_models_and_auth(app_url, api_key):
    async with httpx.AsyncClient(base_url=app_url) as raw:
        assert (await raw.get("/v1/models")).status_code == 401
        assert (await raw.get("/v1/models", headers={"Authorization": "Bearer nyx_wrongwrongwrongwrongwrong"})).status_code == 401
        resp = await raw.get("/v1/models", headers={"Authorization": f"Bearer {api_key['key']}"})
        ids = [m["id"] for m in resp.json()["data"]]
        assert "neuronyx-agent" in ids and "neuronyx-auto" in ids and "qwen-coder" in ids


async def test_completion_non_stream_routes_smartly(app_url, api_key):
    headers = {"Authorization": f"Bearer {api_key['key']}"}
    async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
        resp = await raw.post("/v1/chat/completions", headers=headers, json={
            "model": "neuronyx-auto", "messages": [{"role": "user", "content": "write a SQL query that counts users per country"}]})
        body = resp.json()
        assert resp.status_code == 200, body
        assert resp.headers["x-neuronyx-provider"] == "qwen"
        assert body["object"] == "chat.completion" and body["choices"][0]["message"]["content"]
        resp = await raw.post("/v1/chat/completions", headers=headers, json={
            "model": "neuronyx-auto", "messages": [{"role": "user", "content": [{"type": "text", "text": "hi there"}]}]})
        assert resp.headers["x-neuronyx-provider"] == "gemma"


async def test_completion_stream_format(app_url, api_key):
    headers = {"Authorization": f"Bearer {api_key['key']}"}
    chunks = []
    async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
        async with raw.stream("POST", "/v1/chat/completions", headers=headers, json={
                "model": "gemma", "stream": True, "messages": [{"role": "user", "content": "stream please"}]}) as resp:
            assert resp.status_code == 200
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    chunks.append(line[6:])
    assert chunks[-1] == "[DONE]"
    parsed = [json.loads(c) for c in chunks[:-1]]
    assert parsed[0]["choices"][0]["delta"]["role"] == "assistant"
    assert parsed[-1]["choices"][0]["finish_reason"] == "stop"
    text = "".join(p["choices"][0]["delta"].get("content", "") for p in parsed)
    assert "stream please" in text


async def test_agent_mode_is_logged_and_searchable(app_url, api_key, client):
    headers = {"Authorization": f"Bearer {api_key['key']}"}
    async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
        resp = await raw.post("/v1/chat/completions", headers=headers, json={
            "model": "neuronyx-agent", "messages": [{"role": "user", "content": "remember that quokkas are my spirit animal"}]})
        assert resp.status_code == 200
    convs = (await client.get("/api/conversations?mode=api")).json()["conversations"]
    assert any(c["title"] == "API · pytest" for c in convs)


async def test_revoked_key_and_unknown_model(app_url, client):
    created = (await client.post("/api/apikeys", json={"name": "temp"})).json()
    headers = {"Authorization": f"Bearer {created['key']}"}
    async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
        resp = await raw.post("/v1/chat/completions", headers=headers, json={"model": "gpt-zillion", "messages": [{"role": "user", "content": "x"}]})
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "model_not_found"
        assert (await client.delete(f"/api/apikeys/{created['record']['id']}")).status_code == 200
        resp = await raw.post("/v1/chat/completions", headers=headers, json={"model": "gemma", "messages": [{"role": "user", "content": "x"}]})
        assert resp.status_code == 401


async def test_provider_header_reflects_fallback(app_url, api_key, mock, redis):
    await mock.set("gemma", "down")
    headers = {"Authorization": f"Bearer {api_key['key']}"}
    async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
        for stream in (False, True):
            async with raw.stream("POST", "/v1/chat/completions", headers=headers, json={
                    "model": "neuronyx-auto", "stream": stream, "messages": [{"role": "user", "content": "hello after an outage"}]}) as resp:
                assert resp.status_code == 200
                assert resp.headers["x-neuronyx-provider"] == "claude", "header must name the backend that actually answered"
                body = (await resp.aread()).decode()
                if stream:
                    lines = [line[6:] for line in body.split("\n") if line.startswith("data: ") and line != "data: [DONE]"]
                    body = "".join(json.loads(line)["choices"][0]["delta"].get("content", "") for line in lines)
                else:
                    body = json.loads(body)["choices"][0]["message"]["content"]
                assert "hello after an outage" in body
    async for name in redis.scan_iter(match="nyx:cb*"):
        await redis.delete(name)


async def test_all_down_returns_503(app_url, api_key, mock, redis):
    for name in ("gemma", "anthropic", "openai", "gemini"):
        await mock.set(name, "down")
    async with httpx.AsyncClient(base_url=app_url, timeout=30) as raw:
        resp = await raw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {api_key['key']}"},
                              json={"model": "neuronyx-auto", "messages": [{"role": "user", "content": "hello?"}]})
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "all_backends_unavailable"
    async for name in redis.scan_iter(match="nyx:cb*"):
        await redis.delete(name)
