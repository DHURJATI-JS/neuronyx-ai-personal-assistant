"""Pictures in live talk: shown with a spoken or typed turn (or alone), answered by a model that can see; an
utterance that is dropped (NYX's own echo, or the mic ignored while NYX talks) never uses up the pictures."""

from __future__ import annotations

import io
import json

import pytest
from PIL import Image

from tests.test_voice import collect, open_live, recv, reply_end, wav_bytes


def png(color: str) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (240, 160), color).save(out, "PNG")
    return out.getvalue()


async def picture(client, color: str = "red") -> dict:
    resp = await client.post("/api/chat/images", files=[("files", (f"{color}.png", png(color), "image/png"))])
    assert resp.status_code == 200, resp.text
    return resp.json()["results"][0]


def frames_of(frames, kind: str) -> list[dict]:
    return [f for f in frames if isinstance(f, dict) and f["t"] == kind]


def spoken(frames) -> str:
    return " ".join(f.get("text", "") for f in frames_of(frames, "sentence"))


@pytest.fixture(autouse=True)
async def _fresh(redis):
    from neuronyx.state import state

    async for name in redis.scan_iter(match="nyx:rl:chat*"):
        await redis.delete(name)
    state().router._vision.clear()
    yield


async def test_typed_question_with_a_picture(app_url, client, mock):
    item = await picture(client, "red")
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "what colour is this?", "images": [item["file_id"]]}))
    frames = await collect(ws, reply_end)
    used = frames_of(frames, "images_used")
    assert used and used[0]["ids"] == [item["file_id"]] and used[0]["pictures"][0]["name"] == item["name"]
    assert "mostly red" in spoken(frames)
    conversation = frames_of(frames, "conversation")[0]["id"]
    await ws.close()
    messages = (await client.get(f"/api/conversations/{conversation}/messages")).json()["messages"]
    assert messages[0]["meta"]["images"][0]["file_id"] == item["file_id"] and messages[1]["route"] == "vision"
    request = [r for r in await mock.requests() if r["images"]][-1]
    assert request["provider"] == "gemma" and "live voice conversation" in request["system"]


async def test_a_picture_alone(app_url, client, mock):
    item = await picture(client, "blue")
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "", "images": [item["file_id"]]}))
    frames = await collect(ws, reply_end)
    assert frames_of(frames, "images_used") and "mostly blue" in spoken(frames)
    await ws.close()


async def test_spoken_question_with_a_picture(app_url, client, mock):
    await mock.stt("what is in this picture")
    item = await picture(client, "green")
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": False, "uid": 1, "images": [item["file_id"]]}))
    await ws.send(wav_bytes(1.4))
    frames = await collect(ws, reply_end)
    transcript = frames_of(frames, "transcript")[0]
    assert transcript["text"] == "what is in this picture" and transcript["source"] == "voice"
    assert frames_of(frames, "images_used")[0]["uid"] == 1 and "mostly green" in spoken(frames)
    await ws.close()


async def test_echo_never_uses_up_the_pictures(app_url, client, mock):
    item = await picture(client, "red")
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "tell me something about the weather today"}))
    first = await collect(ws, reply_end)
    said = spoken(first)
    assert said
    await mock.stt(said)  # the mic hears NYX's own reply played back
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 7, "images": [item["file_id"]]}))
    await ws.send(wav_bytes(1.4))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript" and f.get("uid") == 7)
    assert frames[-1].get("ignored") and frames[-1].get("why") == "echo"
    await ws.send(json.dumps({"t": "ping"}))
    tail = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "pong", timeout=10)
    assert not frames_of(frames + tail, "images_used")
    await ws.close()


async def test_ignore_mode_drops_the_utterance_and_keeps_the_pictures(app_url, client, mock):
    item = await picture(client, "red")
    ws = await open_live(app_url, client, duplex="ignore")
    await recv(ws)
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 3, "duplex": "ignore", "images": [item["file_id"]]}))
    await ws.send(wav_bytes(1.2))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript" and f.get("uid") == 3)
    assert frames[-1]["ignored"] and frames[-1]["why"] == "nyx_speaking"
    assert not frames_of(frames, "images_used")
    await ws.close()


async def test_a_bad_picture_is_explained(app_url, client, mock):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "look", "images": [999999]}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "error" and f.get("code") == "image")
    assert "not found" in frames[-1]["message"]
    after = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "assistant_end")
    assert "couldn't open that picture" in spoken(after).lower()
    await ws.close()


async def test_camera_is_allowed_for_this_site_only(anon):
    policy = (await anon.get("/login")).headers["permissions-policy"]
    assert "camera=(self)" in policy and "display-capture=(self)" in policy and "geolocation=()" in policy and "usb=()" in policy
