"""Voice workstream: characters, TTS (Kokoro + voice cloning), STT and the live-talk WebSocket."""

from __future__ import annotations

import asyncio
import io
import json
import struct
import time
import wave

import pytest
from PIL import Image
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from neuronyx.core.audio import synth_tone
from tests.helpers import queries, wait_job_status, wait_until

pytestmark = pytest.mark.asyncio


# ------------------------------------------------------------------ fixtures
def image_bytes(fmt: str = "PNG", size=(900, 600), color=(23, 147, 209), exif: bool = False) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    if exif:
        meta = Image.Exif()
        meta[0x010F] = "SpyCam"  # Make
        meta[0x0110] = "GPS-Leaker 3000"  # Model
        img.save(buf, fmt, exif=meta.tobytes())
    else:
        img.save(buf, fmt)
    return buf.getvalue()


def wav_bytes(seconds: float, freq: float = 220.0, silent: bool = False, rate: int = 16000) -> bytes:
    if not silent:
        return synth_tone(seconds, freq, rate=rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(struct.pack("<h", 0) * int(seconds * rate))
    return buf.getvalue()


async def make_character(client, name="Aria", seconds: float | None = 7.0, photo: bool = True, consent: bool = True, **fields):
    data = {"name": name, "persona": fields.pop("persona", f"You are {name}, upbeat and kind."), "greeting": f"Hi, I'm {name}!",
            "consent": "true" if consent else "", **fields}
    files = {}
    if photo:
        files["photo"] = ("me.jpg", image_bytes("JPEG", exif=True), "image/jpeg")
    if seconds is not None:
        files["voice"] = ("voice.wav", wav_bytes(seconds), "audio/wav")
    return await client.post("/api/characters", data=data, files=files or None)


async def wait_clone_ready(client, character_id: int) -> dict:
    async def ready():
        chars = (await client.get("/api/characters")).json()["characters"]
        found = next((c for c in chars if c["id"] == character_id), None)
        return found if found and found["clone_ready"] else None

    return await wait_until(ready, timeout=20)


async def clone_voices(mock) -> list[str]:
    return [v["name"] for v in (await mock.http.get("/clone/voices")).json()["voices"]]


# ----------------------------------------------------------------- characters
async def test_builtin_character_listed(client):
    data = (await client.get("/api/characters")).json()
    builtin = next(c for c in data["characters"] if c["is_builtin"])
    assert builtin["name"] == "NYX"
    assert builtin["kokoro_voice"] == "af_heart"
    assert data["active_id"] == builtin["id"]


async def test_create_character_with_photo_and_voice(client, mock):
    resp = await make_character(client, "Aria")
    assert resp.status_code == 200, resp.text
    c = resp.json()
    assert c["has_voice"] and c["voice_engine"] == "clone"
    assert abs(c["voice_seconds"] - 7.0) < 0.3
    photo = await client.get(c["photo_url"])
    assert photo.status_code == 200 and photo.headers["content-type"] == "image/webp"
    with Image.open(io.BytesIO(photo.content)) as img:
        assert img.format == "WEBP"
        assert max(img.size) <= 768
        assert not img.getexif(), "EXIF metadata must be stripped"
    voice = await client.get(c["voice_url"])
    assert voice.headers["content-type"] == "audio/wav" and voice.content[:4] == b"RIFF"
    ready = await wait_clone_ready(client, c["id"])
    assert ready["clone_ready"]
    assert f"nyx-char-{c['id']}" in await clone_voices(mock)


@pytest.mark.parametrize("seconds,silent,message", [
    (2.0, False, "at least"), (12.5, False, "under"), (7.0, True, "silent"),
])
async def test_voice_sample_validation(client, seconds, silent, message):
    files = {"voice": ("v.wav", wav_bytes(seconds, silent=silent), "audio/wav")}
    resp = await client.post("/api/characters", data={"name": "Bad", "consent": "true"}, files=files)
    assert resp.status_code == 422
    assert message in resp.json()["detail"]


async def test_voice_must_be_wav(client):
    files = {"voice": ("v.mp3", b"ID3\x04\x00\x00" + b"\x00" * 2000, "audio/mpeg")}
    resp = await client.post("/api/characters", data={"name": "Mp3", "consent": "true"}, files=files)
    assert resp.status_code == 422 and "WAV" in resp.json()["detail"]


async def test_consent_required_for_photo_or_voice(client):
    resp = await make_character(client, "NoConsent", seconds=None, consent=False)
    assert resp.status_code == 422 and "consent" in resp.json()["detail"]


@pytest.mark.parametrize("payload,name", [
    (b"definitely not an image", "x.png"),
    (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "x.svg"),
    (b"MZ" + b"\x00" * 200, "photo.jpg"),
])
async def test_bad_photos_rejected(client, payload, name):
    resp = await client.post("/api/characters", data={"name": "Pic", "consent": "true"}, files={"photo": (name, payload, "image/png")})
    assert resp.status_code == 422


async def test_name_required(client):
    resp = await client.post("/api/characters", data={"name": "   "})
    assert resp.status_code == 422


async def test_activate_delete_and_recycle(client, db, mock):
    c = (await make_character(client, "Temp")).json()
    await wait_clone_ready(client, c["id"])
    assert (await client.post(f"/api/characters/{c['id']}/activate")).status_code == 200
    assert (await client.get("/api/characters")).json()["active_id"] == c["id"]
    assert (await client.delete(f"/api/characters/{c['id']}")).status_code == 200
    data = (await client.get("/api/characters")).json()
    assert all(item["id"] != c["id"] for item in data["characters"])
    builtin = next(item for item in data["characters"] if item["is_builtin"])
    assert data["active_id"] == builtin["id"], "deleting the active character falls back to NYX"
    rows = await db.fetch("SELECT kind, original_path FROM recycle_bin WHERE meta->>'character_id' = $1", str(c["id"]))
    assert sorted(r["original_path"] for r in rows) == [f"{c['id']}/photo.webp", f"{c['id']}/voice.wav"]
    assert all(r["kind"] == "character" for r in rows)
    assert f"nyx-char-{c['id']}" not in await clone_voices(mock)
    assert (await client.delete(f"/api/characters/{builtin['id']}")).status_code == 409
    assert (await client.delete("/api/characters/999999")).status_code == 404


async def test_update_replaces_voice_and_recycles_old(client, db):
    c = (await make_character(client, "Remix", photo=False)).json()
    resp = await client.patch(f"/api/characters/{c['id']}", data={"consent": "true", "persona": "new persona"},
                              files={"voice": ("v.wav", wav_bytes(8.0, freq=330), "audio/wav")})
    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert abs(updated["voice_seconds"] - 8.0) < 0.3 and updated["persona"] == "new persona"
    rows = await db.fetch("SELECT original_path FROM recycle_bin WHERE meta->>'character_id' = $1", str(c["id"]))
    assert [r["original_path"] for r in rows] == [f"{c['id']}/voice.wav"]
    resp = await client.patch(f"/api/characters/{c['id']}", data={"remove_voice": "true"})
    assert resp.json()["has_voice"] is False and resp.json()["voice_engine"] == "kokoro"
    bad = await client.patch(f"/api/characters/{c['id']}", data={"accent": "red"})
    assert bad.status_code == 422


async def test_characters_list_constant_queries(client):
    await client.get("/api/characters")  # warm the settings cache
    first = await client.get("/api/characters")
    for index in range(4):
        assert (await make_character(client, f"Bulk{index}", seconds=None, photo=False)).status_code == 200
    second = await client.get("/api/characters")
    assert queries(second) == queries(first)


# ------------------------------------------------------------------------ TTS
async def test_tts_default_voice_is_soft_female(client, mock):
    resp = await client.post("/api/tts", json={"text": "Hello there from the default voice."})
    assert resp.status_code == 200
    assert resp.headers["x-nyx-voice-engine"] == "kokoro"
    assert resp.headers["x-nyx-voice"] == "af_heart"
    assert resp.content[:4] == b"RIFF"
    calls = (await mock.log())["tts"]
    assert calls[-1]["voice"] == "af_heart"


async def test_tts_strips_markdown_and_caches(client, mock):
    text = "**Bold** move with `code` and a [link](https://example.com)."
    first = await client.post("/api/tts", json={"text": text})
    second = await client.post("/api/tts", json={"text": text})
    assert first.headers["x-nyx-tts-cache"] == "miss" and second.headers["x-nyx-tts-cache"] == "hit"
    calls = [c for c in (await mock.log())["tts"] if c["engine"] == "kokoro"]
    assert len(calls) == 1
    assert calls[0]["input"] == "Bold move with code and a link."


async def test_tts_cloned_voice_with_lazy_reregistration(client, mock):
    c = (await make_character(client, "Echo")).json()
    await wait_clone_ready(client, c["id"])
    resp = await client.post("/api/tts", json={"text": "Testing my cloned voice.", "character_id": c["id"]})
    assert resp.headers["x-nyx-voice-engine"] == "clone"
    await mock.http.delete(f"/clone/voices/nyx-char-{c['id']}")  # the engine forgot it (restart)
    resp = await client.post("/api/tts", json={"text": "Still me after a restart?", "character_id": c["id"]})
    assert resp.status_code == 200 and resp.headers["x-nyx-voice-engine"] == "clone"
    assert f"nyx-char-{c['id']}" in await clone_voices(mock)


async def test_cloned_voice_on_the_published_engine_without_a_voice_library(client, mock):
    """The published Chatterbox images (v1.0.x) have no /voices and answer an unknown voice name with their own
    default voice. The character's clip must go with every request, and that default voice must never be used."""
    await mock.set("clone", "legacy")
    c = (await make_character(client, "Leon")).json()
    ready = await wait_clone_ready(client, c["id"])  # nothing to register on this engine - ready anyway
    assert ready["clone_ready"]
    for text in ("Testing the published engine.", "And a second sentence."):
        resp = await client.post("/api/tts", json={"text": text, "character_id": c["id"]})
        assert resp.status_code == 200 and resp.headers["x-nyx-voice-engine"] == "clone", resp.text
    calls = [t for t in (await mock.log())["tts"] if t["engine"].startswith("clone")]
    assert calls and all(t["engine"] == "clone-upload" for t in calls), calls  # never the engine's default voice
    assert {t["input"] for t in calls} >= {"Testing the published engine.", "And a second sentence."}
    assert all(t["sample_is_wav"] and t["sample_bytes"] > 50_000 for t in calls)  # the 7 s reference clip each time
    await client.delete(f"/api/characters/{c['id']}")  # no voice library to clean up: must not fail


async def test_tts_fallback_chain(client, mock):
    c = (await make_character(client, "Fallback", kokoro_voice="af_bella")).json()
    await mock.set("clone", "down")
    resp = await client.post("/api/tts", json={"text": "Clone engine is down.", "character_id": c["id"]})
    assert resp.headers["x-nyx-voice-engine"] == "kokoro" and resp.headers["x-nyx-voice"] == "af_bella"
    await mock.set("kokoro", "down")
    resp = await client.post("/api/tts", json={"text": "Everything is down now.", "character_id": c["id"]})
    assert resp.status_code == 503 and resp.json()["fallback"] == "browser"


async def test_tts_validation(client):
    assert (await client.post("/api/tts", json={"text": ""})).status_code == 422
    assert (await client.post("/api/tts", json={"text": "hi", "character_id": 987654})).status_code == 404
    assert (await client.post("/api/tts", json={"text": "** **"})).status_code == 422


async def test_voices_and_status(client):
    voices = (await client.get("/api/tts/voices")).json()
    assert voices["default"] == "af_heart" and "af_heart" in voices["kokoro"] and voices["clone_online"]
    status = (await client.get("/api/speech/status")).json()
    assert status["tts"] == {"kokoro": True, "clone": True}
    assert status["stt"] is True and status["action_wait_s"] == 1.0


# ------------------------------------------------------------------------ STT
async def test_stt_endpoint(client, mock):
    await mock.stt("hello world")
    resp = await client.post("/api/stt", content=wav_bytes(1.0), headers={"content-type": "audio/wav"})
    assert resp.json() == {"text": "hello world", "engine": "raw", "language": "en"}
    await mock.set("stt", "down")
    resp = await client.post("/api/stt", content=wav_bytes(1.0), headers={"content-type": "audio/wav"})
    assert resp.status_code == 503
    assert (await client.post("/api/stt", content=b"", headers={"content-type": "audio/wav"})).status_code == 422


# ------------------------------------------------------------------- WebSocket
def ws_url(app_url: str) -> str:
    return app_url.replace("http://", "ws://") + "/ws/live"


async def open_live(app_url, client, csrf: str | None = None, origin: str | None = None, **hello):
    cookie = "; ".join(f"{name}={value}" for name, value in client.cookies.items())
    ws = await connect(ws_url(app_url), origin=origin or app_url, additional_headers={"Cookie": cookie}, max_size=16 * 1024 * 1024)
    await ws.send(json.dumps({"t": "hello", "csrf": csrf if csrf is not None else client.headers["X-CSRF-Token"], "tz": 330, **hello}))
    return ws


async def recv(ws, timeout: float = 20.0):
    raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
    return raw if isinstance(raw, bytes) else json.loads(raw)


async def collect(ws, until, timeout: float = 25.0) -> list:
    """Collect frames until ``until(frame)`` is true (inclusive)."""
    frames = []
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"condition not met; got {[f if isinstance(f, dict) else 'bytes' for f in frames][-12:]}")
        frame = await recv(ws, left)
        frames.append(frame)
        if until(frame):
            return frames


def kinds(frames) -> list[str]:
    return [f["t"] if isinstance(f, dict) else "<bin>" for f in frames]


def reply_end(frame) -> bool:
    return isinstance(frame, dict) and frame["t"] == "assistant_end" and not frame.get("canned")


async def test_ws_rejects_bad_auth(app_url, client, anon):
    with pytest.raises(InvalidStatus):
        await connect(ws_url(app_url), origin=app_url)
    cookie = "; ".join(f"{n}={v}" for n, v in client.cookies.items())
    with pytest.raises(InvalidStatus):
        await connect(ws_url(app_url), origin="https://evil.example", additional_headers={"Cookie": cookie})
    ws = await open_live(app_url, client, csrf="forged-token")
    with pytest.raises(ConnectionClosed) as info:
        await recv(ws, 5)
    assert info.value.rcvd.code == 4403


async def test_ws_text_conversation_streams_audio(app_url, client, mock):
    ws = await open_live(app_url, client)
    ready = await recv(ws)
    assert ready["t"] == "ready" and ready["stt"] == "server" and ready["character"]["name"] == "NYX"
    await ws.send(json.dumps({"t": "text", "text": "hello nyx, how are you doing today?"}))
    frames = await collect(ws, reply_end)
    names = kinds(frames)
    for expected in ("transcript", "conversation", "assistant_start", "delta", "sentence", "audio", "<bin>", "assistant_end"):
        assert expected in names, names
    audio_index = names.index("audio")
    assert names[audio_index + 1] == "<bin>" and frames[audio_index + 1][:4] == b"RIFF"
    assert frames[-1]["status"] == "done"
    conversation_id = next(f["id"] for f in frames if isinstance(f, dict) and f["t"] == "conversation")
    await ws.close()
    data = (await client.get(f"/api/conversations/{conversation_id}/messages")).json()
    assert data["conversation"]["mode"] == "live"
    assert [m["role"] for m in data["messages"]] == ["user", "assistant"]
    assert data["messages"][1]["status"] == "done"
    system = (await mock.requests())[-1]["system"]
    assert "live voice conversation" in system


async def test_ws_voice_utterance_is_transcribed(app_url, client, mock):
    await mock.stt("what is the capital of france")
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(wav_bytes(1.4))
    frames = await collect(ws, reply_end)
    transcript = next(f for f in frames if isinstance(f, dict) and f["t"] == "transcript")
    assert transcript["text"] == "what is the capital of france" and transcript["source"] == "voice"
    await ws.close()


async def test_ws_phantom_and_bad_audio(app_url, client, mock):
    await mock.stt("you")
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(wav_bytes(0.8))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript")
    assert frames[-1].get("empty") is True
    await ws.send(b"not a wav at all")
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "error")
    assert frames[-1]["code"] == "bad_audio"
    await ws.close()


async def test_ws_action_waits_for_silence_then_proposes(app_url, client):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "remind me to stretch my back in 10 minutes"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_pending")
    pending_at = time.monotonic()
    assert frames[-1]["seconds"] == 1.0 and frames[-1]["kinds"] == ["reminder.add"]
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action")
    waited = time.monotonic() - pending_at
    assert waited >= 0.85, f"the task fired after {waited:.2f}s - it must wait for silence"
    action = frames[-1]["action"]
    assert action["kind"] == "reminder.add" and "stretch my back" in action["params"]["text"]
    assert "<bin>" in kinds(frames), "the acknowledgement is spoken"
    await wait_until(lambda: _status(client, action["id"], "proposed"))
    await ws.close()


async def _status(client, action_id, status):
    return (await client.get(f"/api/actions/{action_id}")).json()["status"] == status


async def test_ws_speech_within_window_is_merged(app_url, client):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "add buy bread to my todo list"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_pending")
    await asyncio.sleep(0.4)
    await ws.send(json.dumps({"t": "text", "text": "and eggs"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_pending")
    assert frames[-1]["merged"] is True and "eggs" in frames[-1]["text"]
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action")
    action = frames[-1]["action"]
    assert action["kind"] == "todo.add"
    assert "bread" in action["params"]["title"] and "eggs" in action["params"]["title"]
    with pytest.raises(asyncio.TimeoutError):  # exactly one proposal
        await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action", timeout=1.6)
    await ws.close()


async def test_ws_cancel_word_cancels_pending_task(app_url, client):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "remind me to water the cactus in 5 minutes"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_pending")
    await ws.send(json.dumps({"t": "text", "text": "never mind"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_cancelled")
    assert "cancel" in frames[-1]["reason"]
    with pytest.raises(asyncio.TimeoutError):
        await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action", timeout=2.0)
    pending = (await client.get("/api/actions/pending")).json()["actions"]
    assert not any("cactus" in a["title"] for a in pending)
    await ws.close()


async def test_ws_cancel_button(app_url, client):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "remind me to feed the fish in 5 minutes"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_pending")
    await ws.send(json.dumps({"t": "cancel_action"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_cancelled")
    await ws.close()


async def test_ws_interrupt_cancels_reply(app_url, client, mock):
    await mock.set("gemma", "ok", delay_ms=150)
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "tell me a very long story about the moon and the sea and the stars"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "delta")
    job_id = next(f["job_id"] for f in frames if isinstance(f, dict) and f["t"] == "assistant_start")
    await ws.send(json.dumps({"t": "interrupt"}))
    seen: dict = {}

    def both(frame) -> bool:
        if isinstance(frame, dict) and frame["t"] in ("interrupted", "assistant_end") and not frame.get("canned"):
            seen[frame["t"]] = frame
        return len(seen) == 2

    await collect(ws, both)
    assert seen["assistant_end"]["status"] == "interrupted"
    snap = await wait_job_status(client, job_id, timeout=20)
    assert snap["status"] == "cancelled"
    await ws.close()


async def test_ws_disconnect_during_wait_still_proposes(app_url, client):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "remind me to call the dentist in 20 minutes"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "action_pending")
    await ws.close()  # the tab closes during the silence window

    async def proposed():
        actions = (await client.get("/api/actions/pending")).json()["actions"]
        return [a for a in actions if "dentist" in a["title"]]

    found = await wait_until(proposed, timeout=10)
    assert found[0]["source"] == "live"


async def test_ws_disconnect_mid_reply_still_stored(app_url, client, mock):
    await mock.set("gemma", "ok", delay_ms=80)
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "describe a lighthouse at night in detail please"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "delta")
    start = next(f for f in frames if isinstance(f, dict) and f["t"] == "assistant_start")
    conversation_id = next(f["id"] for f in frames if isinstance(f, dict) and f["t"] == "conversation")
    await ws.close()
    snap = await wait_job_status(client, start["job_id"], timeout=30)
    assert snap["status"] == "succeeded"
    messages = (await client.get(f"/api/conversations/{conversation_id}/messages")).json()["messages"]
    assert messages[-1]["status"] == "done" and "lighthouse" in messages[-1]["content"]


async def test_ws_browser_voice_fallback_markers(app_url, client, mock):
    await mock.set("kokoro", "down")
    await mock.set("clone", "down")
    ws = await open_live(app_url, client)
    ready = await recv(ws)
    assert ready["tts"] == {"kokoro": False, "clone": False}
    await ws.send(json.dumps({"t": "text", "text": "say something nice please"}))
    frames = await collect(ws, reply_end)
    names = kinds(frames)
    assert "<bin>" not in names
    sentences = [f["seq"] for f in frames if isinstance(f, dict) and f["t"] == "sentence"]
    markers = [f["seq"] for f in frames if isinstance(f, dict) and f["t"] == "tts_unavailable"]
    assert sentences and sentences == markers
    await ws.close()


async def test_ws_switch_character_and_unknown_messages(app_url, client):
    c = (await make_character(client, "Switchy", seconds=None, photo=False)).json()
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "character", "id": c["id"]}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "character")
    assert frames[-1]["character"]["name"] == "Switchy"
    await ws.send(json.dumps({"t": "ping"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "pong")
    await ws.send("{not json")
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "error")
    assert frames[-1]["code"] == "bad_json"
    await ws.close()


async def test_live_pages_render(client):
    for path in ("/live", "/immersive", "/characters"):
        resp = await client.get(path)
        assert resp.status_code == 200, path
        assert 'id="page-data"' in resp.text


async def _quiet_for(ws, seconds: float) -> list:
    """Frames received during ``seconds`` (used to prove that nothing - e.g. no reply - happened)."""
    frames = []
    deadline = time.monotonic() + seconds
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return frames
        try:
            frames.append(await recv(ws, left))
        except TimeoutError:
            return frames


async def test_ws_echo_of_nyx_voice_does_not_loop(app_url, client, mock):
    """Regression: NYX's spoken reply picked up by the mic must not become a new user turn (the echo loop)."""
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "tell me about the northern lights in norway"}))
    first = await collect(ws, reply_end)
    spoken = " ".join(f["text"] for f in first if isinstance(f, dict) and f["t"] == "sentence")
    assert "northern lights" in spoken
    # the loudspeaker output comes back through the microphone and Whisper transcribes it
    await mock.stt(spoken.replace("[gemma]", "").strip())
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True}))
    await ws.send(wav_bytes(2.0))
    echo = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript")
    assert echo[-1]["echo"] is True and echo[-1]["ignored"] is True
    after = await _quiet_for(ws, 2.5)
    assert "assistant_start" not in kinds(after), "NYX must not answer its own voice"
    # the same words via browser speech recognition are filtered too ...
    await ws.send(json.dumps({"t": "text", "text": spoken, "source": "browser", "overlap": False}))
    browser = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript")
    assert browser[-1]["echo"] is True
    # ... but a genuine new question is answered normally
    await mock.stt("what time is sunset in tromso tonight")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": False}))
    await ws.send(wav_bytes(1.6))
    frames = await collect(ws, reply_end)
    transcript = next(f for f in frames if isinstance(f, dict) and f["t"] == "transcript")
    assert transcript["text"] == "what time is sunset in tromso tonight" and not transcript.get("echo")
    # and typed text is never filtered, even if it repeats NYX word for word
    await ws.send(json.dumps({"t": "text", "text": spoken}))
    typed = await collect(ws, reply_end)
    assert not next(f for f in typed if isinstance(f, dict) and f["t"] == "transcript").get("echo")
    await ws.close()


# ------------------------------------------- mic while NYX speaks / soft barge-in
async def test_ws_ignore_mode_drops_speech_recorded_while_nyx_speaks(app_url, client, mock):
    """'ignore every voice': whatever the mic caught while NYX was audible is dropped without even being transcribed."""
    ws = await open_live(app_url, client, duplex="ignore")
    ready = await recv(ws)
    assert ready["duplex"] == "ignore"
    await mock.stt("tell me about the moons of mars")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 41}))  # mode comes from the session
    await ws.send(wav_bytes(1.4))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript")
    assert frames[-1]["ignored"] is True and frames[-1]["why"] == "nyx_speaking" and frames[-1]["uid"] == 41
    assert not any(isinstance(f, dict) and f["t"] == "status" and f.get("state") == "transcribing" for f in frames), "must not transcribe"
    # browser speech recognition is dropped the same way; harmless control frames cause no errors
    await ws.send(json.dumps({"t": "text", "text": "stop it", "source": "browser", "overlap": True, "uid": 42}))
    await ws.send(json.dumps({"t": "playing", "id": 5, "seq": 1}))
    await ws.send(json.dumps({"t": "duplex", "mode": "nonsense"}))
    browser = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript")
    assert browser[-1]["ignored"] is True and browser[-1]["uid"] == 42
    quiet = await _quiet_for(ws, 1.2)
    assert "assistant_start" not in kinds(quiet) and "error" not in kinds(quiet)
    # once NYX has finished (no overlap) speech counts again
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": False, "uid": 43}))
    await ws.send(wav_bytes(1.4))
    accepted = await collect(ws, reply_end)
    transcript = next(f for f in accepted if isinstance(f, dict) and f["t"] == "transcript")
    assert transcript["text"] == "tell me about the moons of mars" and transcript["uid"] == 43 and not transcript.get("ignored")
    # switching back to talk-over mode at runtime
    await ws.send(json.dumps({"t": "duplex", "mode": "smart"}))
    await mock.stt("and what about jupiter")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 44}))
    await ws.send(wav_bytes(1.2))
    again = await collect(ws, reply_end)
    assert next(f for f in again if isinstance(f, dict) and f["t"] == "transcript")["text"] == "and what about jupiter"
    await ws.close()


async def test_ws_soft_barge_in_accepted_interrupts_the_reply(app_url, client, mock):
    """Talking over NYX (smart mode): once the transcript proves it was the user, NYX's reply is interrupted."""
    await mock.set("gemma", "ok", delay_ms=120)
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "tell me a very long story about the moon and the sea and the stars and the wind"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "delta")
    first_id = next(f["id"] for f in frames if isinstance(f, dict) and f["t"] == "assistant_start")
    await mock.stt("wait, tell me about volcanoes instead")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "duplex": "smart", "uid": 7, "barge": True}))
    await ws.send(wav_bytes(1.4))
    order: list[str] = []

    def done(frame) -> bool:
        if isinstance(frame, dict):
            if frame["t"] == "interrupted" and frame.get("id") == first_id:
                order.append("interrupted")
            elif frame["t"] == "transcript" and frame.get("uid") == 7:
                order.append("transcript")
                assert frame["text"] == "wait, tell me about volcanoes instead" and not frame.get("ignored")
            elif frame["t"] == "assistant_start" and frame.get("id") not in (None, first_id):
                order.append("new reply")
        return "new reply" in order

    await collect(ws, done, timeout=30)
    assert order == ["interrupted", "transcript", "new reply"], order
    await ws.close()


async def test_ws_saying_stop_over_nyx_only_stops_it(app_url, client, mock):
    """'stop' said over NYX stops the reply and does not start a new answer to the word 'stop'."""
    await mock.set("gemma", "ok", delay_ms=120)
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "tell me a very long story about the moon and the sea and the stars and the wind"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "delta")
    first_id = next(f["id"] for f in frames if isinstance(f, dict) and f["t"] == "assistant_start")
    await mock.stt("stop")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 31, "barge": True}))
    await ws.send(wav_bytes(0.9))
    got = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript" and f.get("uid") == 31)
    assert "interrupted" in kinds(got) and got[-1]["text"] == "stop"
    after = await _quiet_for(ws, 2.0)
    assert not any(isinstance(f, dict) and f["t"] == "assistant_start" and f.get("id") != first_id for f in after), "no reply to 'stop'"
    # the same after NYX already finished generating but was still playing (client says overlap)
    await mock.set("gemma", "ok")
    await ws.send(json.dumps({"t": "text", "text": "say something short"}))
    await collect(ws, reply_end)
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 32, "barge": True}))
    await ws.send(wav_bytes(0.9))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "transcript" and f.get("uid") == 32)
    assert "assistant_start" not in kinds(await _quiet_for(ws, 2.0))
    await ws.close()


async def test_ws_soft_barge_in_on_nyx_echo_lets_the_reply_continue(app_url, client, mock):
    """A suspected barge-in that was really NYX's own voice is dropped and the reply keeps playing to the end."""
    await mock.set("gemma", "ok", delay_ms=110)
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "First. The aurora is green tonight over tromso. Then tell me more about the fjords and the long winter nights please"}))
    frames = await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "sentence")
    sentence = next(f["text"] for f in frames if isinstance(f, dict) and f["t"] == "sentence")
    await mock.stt(sentence.replace("[gemma]", "").strip())
    await ws.send(json.dumps({"t": "playing", "id": next(f["id"] for f in frames if isinstance(f, dict) and f["t"] == "assistant_start"), "seq": 1}))
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "duplex": "smart", "uid": 9, "barge": True}))
    await ws.send(wav_bytes(1.4))
    rest = await collect(ws, reply_end, timeout=40)
    verdict = next(f for f in rest if isinstance(f, dict) and f["t"] == "transcript")
    assert verdict["uid"] == 9 and verdict["ignored"] is True and verdict["why"] == "echo" and verdict["echo"] is True
    assert "interrupted" not in kinds(rest)
    assert rest[-1]["status"] == "done"
    await ws.close()


async def test_ws_echo_plus_user_words_keeps_only_the_user(app_url, client, mock):
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "the aurora borealis is best seen between september and march"}))
    first = await collect(ws, reply_end)
    spoken = " ".join(f["text"] for f in first if isinstance(f, dict) and f["t"] == "sentence").replace("[gemma]", "").strip()
    await mock.stt(f"{spoken} can you also tell me about iceland")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 12}))
    await ws.send(wav_bytes(2.0))
    frames = await collect(ws, reply_end)
    transcript = next(f for f in frames if isinstance(f, dict) and f["t"] == "transcript")
    assert transcript["text"] == "can you also tell me about iceland"
    assert transcript["echo_stripped"] is True and transcript["uid"] == 12 and "aurora" in transcript["heard"]
    await ws.close()


async def test_ws_backchannel_over_nyx_does_not_interrupt(app_url, client, mock):
    await mock.set("gemma", "ok", delay_ms=100)
    ws = await open_live(app_url, client)
    await recv(ws)
    await ws.send(json.dumps({"t": "text", "text": "tell me a long story about a lighthouse keeper and the sea and a storm"}))
    await collect(ws, lambda f: isinstance(f, dict) and f["t"] == "delta")
    await mock.stt("mm-hmm")
    await ws.send(json.dumps({"t": "utterance_meta", "overlap": True, "uid": 21, "barge": True}))
    await ws.send(wav_bytes(0.8))
    rest = await collect(ws, reply_end, timeout=40)
    verdict = next(f for f in rest if isinstance(f, dict) and f["t"] == "transcript")
    assert verdict["ignored"] is True and verdict["why"] == "backchannel" and verdict["uid"] == 21
    assert "interrupted" not in kinds(rest) and rest[-1]["status"] == "done"
    await ws.close()


# ------------------------------------------------- double-talk detector (browser code, simulated)
DTD_HARNESS = r"""
// Drives the real LiveClient.onFrame with simulated mic / speaker levels (no audio hardware) and a fake
// server that answers each utterance after ~800 ms: "you" if the user was talking, "echo" otherwise.
const sim = { t: 0 };
Object.defineProperty(globalThis, "performance", { value: { now: () => sim.t }, configurable: true, writable: true });
const store = new Map();
globalThis.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) };
globalThis.window = globalThis; globalThis.WebSocket = { OPEN: 1 };
globalThis.setTimeout = () => 0; globalThis.clearTimeout = () => {};
const { LiveClient } = await import("./live-core.js");
function rng(seed) { let s = seed >>> 0; return () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 4294967296; }; }
function speech(seed, frames, lo, hi) { const r = rng(seed); const out = []; let left = 0; let level = 0;
  while (out.length < frames) { if (left <= 0) { const gap = r() < 0.25; level = gap ? 0.0015 : lo + (hi - lo) * r(); left = gap ? 3 + Math.floor(r() * 6) : 5 + Math.floor(r() * 9); }
    out.push(level * (0.75 + 0.5 * r())); left -= 1; } return out; }
function session({ seed, duplex = "smart", coupling, jitter = 0, lag = 6, userFrom = null, userLevel = [0.05, 0.14], frames = 600 }) {
  store.delete("nyx:live:coupling"); store.set("nyx:live:duplex", JSON.stringify(duplex)); sim.t = 0;
  const events = []; const sent = []; const pending = []; const phrase = 60 + (seed % 61);
  const c = new LiveClient({ onEvent: (type, data) => events.push([type, data]) });
  c.stopped = false; c.mode = "vad"; c.sttMode = "server"; c.ctx = { currentTime: 0, outputLatency: 0.02, baseLatency: 0.01 };
  c.duck = { gain: { value: 1, cancelScheduledValues() {}, setValueAtTime() {}, linearRampToValueAtTime(v) { this.value = v; } } };
  let idx = 0; let stopped = null;
  c.out = { busy: true, current: {}, stop() { if (stopped === null) stopped = idx; this.busy = false; this.current = null; c.onPlayback("playback", { playing: false }); } };
  c.ws = { readyState: 1, send() {} };
  const talking = (i) => userFrom !== null && i >= userFrom && i < userFrom + phrase + 60;
  c.sendJson = (p) => { p.at = idx; sent.push(p);
    if (p.t === "utterance_meta") pending.push([idx + 40, talking(idx) ? { t: "transcript", text: "wait a second", uid: p.uid } : { t: "transcript", text: "nyx", echo: true, ignored: true, why: "echo", uid: p.uid }]);
    return true; };
  const far = speech(seed, frames, 0.03, 0.12); const user = userFrom === null ? null : speech(seed * 7 + 3, frames, userLevel[0], userLevel[1]); const r = rng(seed * 13 + 1);
  c.farLevel = () => (c.out.busy ? far[idx] * c.duck.gain.value : 0);
  c.onPlayback("playback", { playing: true, seq: 1 });
  const pcm = new Float32Array(320); const ducks = []; let was = false;
  for (idx = 0; idx < frames; idx += 1) {
    sim.t = idx * 20;
    while (pending.length && pending[0][0] <= idx) c.onMessage(pending.shift()[1]);
    const farLag = idx - lag >= 0 && c.out.busy ? far[idx - lag] * c.duck.gain.value : 0;
    const echo = coupling * farLag * (1 + jitter * (r() * 2 - 1));
    const u = user && idx >= userFrom && idx < userFrom + phrase ? user[idx] : 0;
    const n = 0.003 * (0.8 + 0.4 * r());
    c.onFrame(Math.sqrt(echo * echo + u * u + n * n), pcm);
    const ducked = c.duck.gain.value < 1; if (ducked && !was) ducks.push(idx); was = ducked;
  }
  return { stopped, ducks, interrupts: sent.filter((p) => p.t === "interrupt").map((p) => p.at),
           whileAudible: sent.filter((p) => p.t === "utterance_meta" && p.overlap).length,
           falseAlarms: events.filter(([t, d]) => t === "barge_cancelled" && (d.reason === "echo" || d.reason === "blip")).length };
}
const scenarios = JSON.parse(process.argv[2]);
const out = {};
for (const [name, opts] of Object.entries(scenarios)) {
  out[name] = [];
  for (let k = 1; k <= 12; k += 1) out[name].push(session({ seed: k * 101, ...opts }));
}
console.log(JSON.stringify(out));
"""


def _node() -> str | None:
    import shutil
    from pathlib import Path

    found = shutil.which("node")
    if found:
        return found
    try:
        import playwright
    except ImportError:
        return None
    for name in ("node.exe", "node"):
        candidate = Path(playwright.__file__).resolve().parent / "driver" / name
        if candidate.is_file():
            return str(candidate)
    return None


async def test_double_talk_detector_simulation(tmp_path):
    """The browser's echo-vs-you decision, run on simulated levels: NYX's own echo (even louder than the
    speaker signal, the reported bug) never cuts NYX off; a user talking over NYX is detected (soft: NYX
    gets quieter first); ignore mode never reacts; headphones mode interrupts at once."""
    import shutil
    import subprocess
    from pathlib import Path

    node = _node()
    if node is None:
        pytest.skip("node is not available")
    src = Path(__file__).resolve().parent.parent / "neuronyx" / "static" / "src" / "js"
    for name in ("core.js", "live-core.js"):
        shutil.copy(src / name, tmp_path / name)
    (tmp_path / "package.json").write_text('{"type":"module"}', encoding="utf-8")
    (tmp_path / "harness.mjs").write_text(DTD_HARNESS, encoding="utf-8")
    scenarios = {
        "echo_good_aec": {"coupling": 0.3},
        "echo_louder_than_speaker": {"coupling": 2.0},
        "echo_very_loud_late": {"coupling": 3.5, "lag": 14},
        "echo_nonlinear": {"coupling": 2.0, "jitter": 0.6},
        "user_over_echo": {"coupling": 1.0, "userFrom": 200},
        "loud_user_over_loud_echo": {"coupling": 2.0, "userFrom": 200, "userLevel": [0.12, 0.3]},
        "ignore_mode": {"duplex": "ignore", "coupling": 2.0, "userFrom": 200},
        "headphones": {"duplex": "headphones", "coupling": 0.0, "userFrom": 200},
    }
    result = await asyncio.to_thread(subprocess.run, [node, "harness.mjs", json.dumps(scenarios)], cwd=tmp_path,
                                     capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    for name in ("echo_good_aec", "echo_louder_than_speaker", "echo_very_loud_late", "echo_nonlinear"):
        runs = out[name]
        assert all(run["stopped"] is None and not run["interrupts"] for run in runs), f"{name}: NYX was cut off by its own echo"
        assert sum(run["falseAlarms"] for run in runs) / len(runs) <= 0.5, f"{name}: too many false alarms"
    for name in ("user_over_echo", "loud_user_over_loud_echo"):
        runs = out[name]
        latencies = sorted(next((d - 200) * 20 for d in run["ducks"] if d >= 200) for run in runs if any(d >= 200 for d in run["ducks"]))
        assert len(latencies) >= 0.75 * len(runs), f"{name}: the user was detected only {len(latencies)}/{len(runs)} times"
        assert latencies[len(latencies) // 2] <= 1200, f"{name}: median reaction {latencies[len(latencies) // 2]} ms"
        assert not any(run["interrupts"] for run in runs), "smart mode lowers NYX first, it never hard-interrupts"
        assert sum(1 for run in runs if run["stopped"] is not None) >= 0.6 * len(runs), "accepted speech must stop NYX"
    for run in out["ignore_mode"]:
        assert not run["ducks"] and not run["interrupts"] and run["stopped"] is None and run["whileAudible"] == 0
    for run in out["headphones"]:
        assert run["interrupts"] and (run["interrupts"][0] - 200) * 20 <= 300
