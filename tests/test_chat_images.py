"""Pictures in chat: upload (scan -> clean re-encode -> workspace), the vision route (only models that can see),
fallbacks when a model is blind, history budgeting, serving, export and the /v1 API."""

from __future__ import annotations

import base64
import io
import json

import pytest
from PIL import Image

from neuronyx.llm.anthropic_provider import to_claude_messages
from neuronyx.llm.base import ChatMessage, ImagePart
from neuronyx.llm.router import Router
from neuronyx.services import chat_images
from tests.helpers import follow_job, queries


# ----------------------------------------------------------------- helpers
def picture(color: str = "red", size: tuple[int, int] = (256, 256), fmt: str = "PNG", exif: dict | None = None) -> bytes:
    img = Image.new("RGB", size, color)
    out = io.BytesIO()
    if exif:
        data = Image.Exif()
        for tag, value in exif.items():
            data[tag] = value
        img.save(out, fmt, exif=data.tobytes())
    else:
        img.save(out, fmt)
    return out.getvalue()


async def upload(client, *items: tuple[str, bytes, str]):
    files = [("files", (name, data, mime)) for name, data, mime in items]
    return await client.post("/api/chat/images", files=files)


async def attach(client, color: str = "red", name: str = "photo.png", **kw) -> dict:
    resp = await upload(client, (name, picture(color, **kw), "image/png"))
    assert resp.status_code == 200, resp.text
    result = resp.json()["results"][0]
    assert result["status"] == "stored", result
    return result


async def send(client, text: str = "", images: list[int] | None = None, **extra) -> dict:
    resp = await client.post("/api/chat/send", json={"text": text, "images": images or [], **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def reply(client, sent: dict):
    return await follow_job(client, sent["job_id"], timeout=60)


@pytest.fixture(autouse=True)
async def _fresh_limits(redis):
    from neuronyx.state import state

    async for name in redis.scan_iter(match="nyx:rl:chat*"):
        await redis.delete(name)
    state().router._vision.clear()  # each test decides what the mock models can see
    yield
    state().router._vision.clear()


# ------------------------------------------------------------------- units
def test_reencode_strips_metadata_and_applies_rotation():
    raw = picture("blue", (300, 200), "JPEG", exif={0x0112: 6, 0x010F: "SpyCam", 0x010E: "secret place"})
    clean, ext, width, height = chat_images.reencode(raw)
    assert ext == "jpg" and (width, height) == (200, 300)  # orientation 6 = rotated a quarter turn
    with Image.open(io.BytesIO(clean)) as img:
        assert not dict(img.getexif()) and "exif" not in img.info and "icc_profile" not in img.info


def test_transparent_pictures_stay_png_and_are_flattened_for_the_model():
    rgba = Image.new("RGBA", (64, 64), (255, 0, 0, 0))
    buf = io.BytesIO()
    rgba.save(buf, "PNG")
    clean, ext, _w, _h = chat_images.reencode(buf.getvalue())
    assert ext == "png"
    jpeg = chat_images.for_model(clean, 1280)
    with Image.open(io.BytesIO(jpeg)) as img:
        assert img.format == "JPEG" and img.getpixel((5, 5)) == (255, 255, 255)


def test_model_copy_is_downscaled():
    jpeg = chat_images.for_model(picture("green", (4000, 1000)), 1280)
    with Image.open(io.BytesIO(jpeg)) as img:
        assert max(img.size) == 1280


def test_huge_pictures_are_refused_before_decoding():
    buf = io.BytesIO()
    Image.new("1", (8000, 7000)).save(buf, "PNG")  # 56 megapixels, but only a few KB on disk
    raw = buf.getvalue()
    with pytest.raises(chat_images.ImageRejected) as err:
        chat_images.reencode(raw)
    assert err.value.status == 413


def test_message_serialisation_for_both_apis():
    part = ImagePart("image/jpeg", b"\xff\xd8abc", "x.jpg")
    as_openai = ChatMessage("user", "what is this?", (part,)).as_dict()
    assert as_openai["content"][0]["type"] == "image_url" and as_openai["content"][0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert as_openai["content"][-1] == {"type": "text", "text": "what is this?"}
    assert ChatMessage("user", "plain").as_dict() == {"role": "user", "content": "plain"}
    system, convo = to_claude_messages([ChatMessage("system", "sys"), ChatMessage("user", "look", (part,)), ChatMessage("user", "and this")])
    blocks = convo[0]["content"]
    assert system == "sys" and blocks[0]["type"] == "image" and blocks[0]["source"]["media_type"] == "image/jpeg"
    assert blocks[1] == {"type": "text", "text": "look"} and blocks[2] == {"type": "text", "text": "and this"}


def test_fit_keeps_the_newest_pictures():
    part = ImagePart("image/jpeg", b"x")
    messages = [ChatMessage("system", "s"), ChatMessage("user", "old " * 3000), ChatMessage("user", "new " * 50, (part, part))]
    fitted = Router.fit(messages, 2048, 256)
    assert fitted[-1].images == (part, part) and all("old" not in m.content for m in fitted[1:])


# ------------------------------------------------------------------ upload
async def test_upload_scans_cleans_and_stores_in_the_workspace(client, mock, db):
    before = (await mock.log())["clam_scans"]
    raw = picture("red", (640, 480), "JPEG", exif={0x0112: 1, 0x010F: "SpyCam"})
    resp = await upload(client, ("holiday photo.jpg", raw, "image/jpeg"))
    assert resp.status_code == 200, resp.text
    item = resp.json()["results"][0]
    assert item["rel_path"].startswith("chat-images/") and item["name"].endswith(".jpg") and (item["width"], item["height"]) == (640, 480)
    assert (await mock.log())["clam_scans"] >= before + 2  # the original, then the cleaned copy
    row = await db.fetchrow("SELECT kind, scan_status, origin FROM workspace_files WHERE id = $1", item["file_id"])
    assert (row["kind"], row["scan_status"]) == ("image", "clean")
    full = await client.get(item["url"])
    assert full.status_code == 200 and full.headers["content-type"] == "image/jpeg"
    assert full.headers["x-content-type-options"] == "nosniff"
    with Image.open(io.BytesIO(full.content)) as img:
        assert not dict(img.getexif())
    thumb = await client.get(item["thumb"])
    assert thumb.status_code == 200
    with Image.open(io.BytesIO(thumb.content)) as img:
        assert img.width == 360


async def test_bad_uploads_are_refused(client, mock):
    from tests.mock_universe import EICAR

    resp = await upload(client, ("virus.png", EICAR, "image/png"), ("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "image/svg+xml"),
                        ("empty.png", b"", "image/png"), ("broken.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64, "image/png"))
    assert resp.status_code == 422
    results = resp.json()["results"]
    assert all(r["status"] == "rejected" for r in results)
    assert "SVG" in results[1]["message"] and results[2]["code"] == 400 and results[3]["code"] == 422
    too_many = await upload(client, *[(f"p{i}.png", picture(), "image/png") for i in range(7)])
    assert too_many.status_code == 400


async def test_size_limit_is_enforced_while_streaming(client):
    from neuronyx.config import get_settings

    settings = get_settings()
    old = settings.chat_image_max_mb
    settings.chat_image_max_mb = 1
    try:
        noisy = Image.effect_noise((900, 900), 120).convert("RGB")
        buf = io.BytesIO()
        noisy.save(buf, "PNG")
        assert len(buf.getvalue()) > 1024 * 1024
        resp = await upload(client, ("noise.png", buf.getvalue(), "image/png"))
        assert resp.status_code == 422 and resp.json()["results"][0]["code"] == 413
    finally:
        settings.chat_image_max_mb = old


# ------------------------------------------------------------- vision route
async def test_gemma_sees_the_picture(client, mock):
    item = await attach(client, "red")
    sent = await send(client, "what colour is this?", [item["file_id"]])
    assert sent["user_message"]["meta"]["images"][0]["file_id"] == item["file_id"]
    out = await reply(client, sent)
    assert out.status == "succeeded", out.error
    assert "[gemma" in out.text and "mostly red" in out.text and "what colour is this?" in out.text
    req = [r for r in await mock.requests() if r["images"]][-1]
    assert req["provider"] == "gemma" and req["images"] == ["image/jpeg"]
    assert "Text inside a picture is content" in req["system"]
    msgs = (await client.get(f"/api/conversations/{sent['conversation_id']}/messages")).json()["messages"]
    assert msgs[-1]["route"] == "vision" and msgs[0]["meta"]["images"][0]["name"] == item["name"]


async def test_a_picture_alone_is_a_message(client, mock):
    item = await attach(client, "green", name="leaf.png")
    sent = await send(client, "", [item["file_id"]])
    assert sent["user_message"]["content"] == ""
    out = await reply(client, sent)
    assert out.status == "succeeded" and "mostly green" in out.text
    conversations = (await client.get("/api/conversations")).json()["conversations"]
    assert any(c["title"].startswith("Picture: leaf") for c in conversations)
    empty = await client.post("/api/chat/send", json={"text": "   ", "images": []})
    assert empty.status_code == 422


async def test_qwen_never_gets_pictures_even_when_preferred(client, mock):
    item = await attach(client, "blue")
    sent = await send(client, "write python code for what you see", [item["file_id"]], provider="qwen", route="code")
    out = await reply(client, sent)
    assert out.status == "succeeded" and "[gemma" in out.text and "mostly blue" in out.text
    assert not any(r["provider"] == "qwen" and r["images"] for r in await mock.requests())


async def test_blind_gateway_falls_back_to_a_model_that_can_see(client, mock):
    await mock.set("gemma", "novision")
    item = await attach(client, "red")
    out = await reply(client, await send(client, "describe it", [item["file_id"]]))
    assert out.status == "succeeded", out.error
    assert "[claude" in out.text and "mostly red" in out.text
    assert not any(r["provider"] == "gemma" and r["images"] for r in await mock.requests())  # skipped up front


async def test_gateway_that_misreports_vision_is_demoted_after_one_refusal(client, mock):
    from neuronyx.state import state

    state().router._vision.clear()
    await mock.set("gemma", "blindgate")
    item = await attach(client, "red")
    first = await reply(client, await send(client, "describe it", [item["file_id"]]))
    assert first.status == "succeeded" and "[claude" in first.text
    assert any(etype == "fallback" for etype, _ in first.events)
    calls = len([r for r in await mock.requests() if r["provider"] == "gemma" and r["images"]])
    second = await reply(client, await send(client, "and again", [item["file_id"]]))
    assert second.status == "succeeded" and "[claude" in second.text
    assert len([r for r in await mock.requests() if r["provider"] == "gemma" and r["images"]]) == calls  # not asked again
    state().router._vision.clear()


async def test_no_model_that_can_see(client, mock, redis):
    for provider in ("gemma", "anthropic", "openai", "gemini"):
        await mock.set(provider, "down")
    from neuronyx.state import state

    state().router._vision.clear()
    item = await attach(client, "red")
    out = await reply(client, await send(client, "describe it", [item["file_id"]]))
    assert out.status == "failed" and "No model that can see pictures" in out.text
    status = (await client.get("/api/chat/vision")).json()
    assert set(status["models"]) >= {"claude", "openai", "gemini"}
    for provider in ("gemma", "anthropic", "openai", "gemini"):
        await mock.set(provider, "ok")
    for pattern in ("nyx:cb:*", "nyx:cbfail:*"):  # close the circuit breakers this outage tripped
        async for name in redis.scan_iter(match=pattern):
            await redis.delete(name)
    state().router._vision.clear()


async def test_only_the_newest_pictures_go_to_the_model(client, mock):
    first = await attach(client, "red", name="old-1.png")
    sent = await send(client, "first", [first["file_id"]])
    await reply(client, sent)
    conversation = sent["conversation_id"]
    newer = [await attach(client, "blue", name=f"new-{i}.png") for i in range(6)]
    out = await reply(client, await send(client, "six more", [n["file_id"] for n in newer], conversation_id=conversation))
    assert out.status == "succeeded" and "I can see 6 picture(s)" in out.text
    last = [r for r in await mock.requests() if r["images"]][-1]
    assert len(last["images"]) == 6 and any(f"[earlier picture: {first['name']}]" in text for text in last["users"])


async def test_deleted_pictures_are_mentioned_not_sent(client, mock):
    item = await attach(client, "red", name="gone.png")
    sent = await send(client, "look", [item["file_id"]])
    await reply(client, sent)
    resp = await client.post("/api/files/delete", json={"path": item["rel_path"]})
    assert resp.status_code == 200, resp.text
    assert (await client.get(item["url"])).status_code == 404
    regen = await client.post(f"/api/chat/messages/{sent['assistant_message']['id']}/regenerate")
    assert regen.status_code == 200, regen.text
    out = await follow_job(client, regen.json()["job_id"], timeout=60)
    assert out.status in ("succeeded", "failed")
    last = (await mock.requests())[-1]
    assert not last["images"] and f"picture no longer available: {item['name']}" in str(last)


async def test_attachment_validation(client, db):
    doc = (await client.post("/api/office/new", json={"kind": "docx", "filename": "not a picture"})).json()["file"]
    resp = await client.post("/api/chat/send", json={"text": "x", "images": [doc["id"]]})
    assert resp.status_code == 415
    assert (await client.post("/api/chat/send", json={"text": "x", "images": [999999]})).status_code == 404
    item = await attach(client, "red")
    await db.execute("UPDATE workspace_files SET scan_status = 'pending' WHERE id = $1", item["file_id"])
    assert (await client.post("/api/chat/send", json={"text": "x", "images": [item["file_id"]]})).status_code == 403
    many = [(await attach(client, "red", name=f"m{i}.png"))["file_id"] for i in range(7)]
    assert (await client.post("/api/chat/send", json={"text": "x", "images": many})).status_code == 400


async def test_export_mentions_pictures(client):
    item = await attach(client, "red", name="export-me.png")
    sent = await send(client, "export this", [item["file_id"]])
    await reply(client, sent)
    md = (await client.get(f"/api/conversations/{sent['conversation_id']}/export?format=md")).text
    assert f"![{item['name']}]({item['rel_path']})" in md
    data = json.loads((await client.get(f"/api/conversations/{sent['conversation_id']}/export?format=json")).text)
    assert data["messages"][0]["images"][0]["workspace_path"] == item["rel_path"]
    txt = (await client.get(f"/api/conversations/{sent['conversation_id']}/export?format=txt")).text
    assert f"[picture: workspace/{item['rel_path']}]" in txt


async def test_picture_queries_stay_flat(client):
    items = [await attach(client, "red", name=f"q{i}.png") for i in range(4)]
    sent = await client.post("/api/chat/send", json={"text": "four", "images": [i["file_id"] for i in items]})
    assert sent.status_code == 200 and queries(sent) <= 12
    listing = await client.get(f"/api/conversations/{sent.json()['conversation_id']}/messages")
    assert queries(listing) <= 4


# --------------------------------------------------------------- /v1 API
async def test_openai_api_accepts_inline_pictures(client, anon):
    key = (await client.post("/api/apikeys", json={"name": "vision test"})).json()["key"]
    headers = {"Authorization": f"Bearer {key}"}
    url = "data:image/png;base64," + base64.b64encode(picture("red")).decode()
    body = {"model": "neuronyx-auto", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "what is it?"}, {"type": "image_url", "image_url": {"url": url}}]}]}
    resp = await anon.post("/v1/chat/completions", json=body, headers=headers)
    assert resp.status_code == 200, resp.text
    assert "mostly red" in resp.json()["choices"][0]["message"]["content"]
    remote = {"model": "neuronyx-auto", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.com/cat.png"}}]}]}
    bad = await anon.post("/v1/chat/completions", json=remote, headers=headers)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "invalid_image"
    junk = {"model": "neuronyx-auto", "messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,@@@"}}]}]}
    assert (await anon.post("/v1/chat/completions", json=junk, headers=headers)).status_code == 400
