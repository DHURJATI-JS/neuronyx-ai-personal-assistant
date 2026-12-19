"""NEURONYX's own voice-clone server (scripts/voiceclone_server.py) and its manager (services/voiceclone.py).
Everything here runs the server with --fake (tones instead of a model): no torch, no GPU needed. The fake engine's
pitch is derived from the voice sample, so a test can hear WHICH voice spoke."""

from __future__ import annotations

import importlib.util
import io
import math
import os
import socket
import struct
import subprocess
import sys
import time
import wave
from pathlib import Path

import httpx
import numpy as np
import pytest

from neuronyx.services import voiceclone
from tests.helpers import wait_until
from tests.test_voice import make_character, wait_clone_ready

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "voiceclone_server.py"
spec = importlib.util.spec_from_file_location("voiceclone_server", SCRIPT)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tone_wav(seconds: float, freq: float = 180.0, rate: int = 16000) -> bytes:
    frames = int(seconds * rate)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(2 * math.pi * freq * i / rate))) for i in range(frames)))
    return buf.getvalue()


def frames_of(wav: bytes) -> int:
    with wave.open(io.BytesIO(wav), "rb") as w:
        return w.getnframes()


def pitch_of(wav: bytes) -> float:
    with wave.open(io.BytesIO(wav), "rb") as w:
        rate = w.getframerate()
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float64)
    spectrum = np.abs(np.fft.rfft(samples))
    return float(np.fft.rfftfreq(len(samples), 1 / rate)[int(np.argmax(spectrum))])


def start_fake(home: Path, port: int, key: str = "", parent: int = 0) -> subprocess.Popen:
    env = {**os.environ, "NYX_VOICECLONE_KEY": key}
    args = [sys.executable, str(SCRIPT), "--fake", "--port", str(port), "--home", str(home)]
    if parent:
        args += ["--parent-pid", str(parent)]
    proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                return proc
        except httpx.HTTPError:
            pass
        if proc.poll() is not None:
            break
        time.sleep(0.2)
    proc.kill()
    raise AssertionError("the fake voice-clone server did not start")


# ------------------------------------------------------------------ pure functions
def test_long_text_is_spoken_in_sentence_chunks():
    text = "One. Two! Three? " + "word " * 120 + "end."
    parts = srv.chunks(text)
    assert all(0 < len(p) <= srv.MAX_CHUNK_CHARS for p in parts)
    assert " ".join(parts).split() == text.split()  # nothing lost or doubled
    assert srv.chunks("Short.") == ["Short."]
    assert srv.chunks("A.\nB.") == ["A. B."]


def test_voice_names_are_safe_file_names():
    for ok in ("nyx-char-12", "leon", "a_b-c9"):
        assert srv.valid_name(ok) and voiceclone.valid_name(ok)
    for bad in ("", "../x", "a/b", "a\\b", "x.wav", "Leon", "-x", "_x", "con", "nul", "com1", "lpt9", "a" * 65, "é"):
        assert not srv.valid_name(bad) and not voiceclone.valid_name(bad), bad


def test_voice_samples_are_checked():
    assert 5.9 < srv.check_wav(tone_wav(6.0)) < 6.1
    streamed = bytearray(tone_wav(6.0))  # a streaming encoder's header: "length unknown" (0xFFFFFFFF)
    streamed[4:8] = b"\xff\xff\xff\xff"
    streamed[40:44] = b"\xff\xff\xff\xff"
    assert 5.9 < srv.check_wav(bytes(streamed)) < 6.1
    for bad in (b"MZ not a wav at all", tone_wav(1.0), tone_wav(61.0)):
        with pytest.raises(srv.VoiceError) as err:
            srv.check_wav(bad)
        assert err.value.status == 422


# ------------------------------------------------------------------ the server over HTTP
async def test_the_server_needs_its_key_and_never_falls_back_to_a_default_voice(tmp_path):
    port, key = free_port(), "test-key-0123456789"
    proc = start_fake(tmp_path, port, key)
    auth = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as http:
            health = (await http.get("/health")).json()
            assert health["server"] == "neuronyx-voiceclone" and health["status"] == "healthy"
            for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": key}):
                assert (await http.get("/voices", headers=headers)).status_code == 401
                assert (await http.post("/v1/audio/speech", json={"input": "hi", "voice": "x"}, headers=headers)).status_code == 401
            # an unknown voice (or none) is an error - never the model's own default voice
            assert (await http.post("/v1/audio/speech", json={"input": "Hello.", "voice": "leon"}, headers=auth)).status_code == 404
            assert (await http.post("/v1/audio/speech", json={"input": "Hello."}, headers=auth)).status_code == 422
            for name, seconds in (("leon", 6.0), ("aria", 6.01)):  # 96000 vs 96160 frames: two different fake pitches
                resp = await http.post("/voices", data={"voice_name": name, "language": "en"},
                                       files={"voice_file": (f"{name}.wav", tone_wav(seconds), "audio/wav")}, headers=auth)
                assert resp.status_code == 201, resp.text
            listed = (await http.get("/voices", headers=auth)).json()
            assert {v["name"] for v in listed["voices"]} == {"leon", "aria"} and listed["count"] == 2
            leon = await http.post("/v1/audio/speech", json={"input": "First. Second sentence!", "voice": "leon"}, headers=auth)
            aria = await http.post("/v1/audio/speech", json={"input": "First. Second sentence!", "voice": "aria"}, headers=auth)
            assert leon.status_code == 200 and leon.headers["content-type"] == "audio/wav" and leon.content[:4] == b"RIFF"
            assert abs(pitch_of(leon.content) - 200) < 3 and abs(pitch_of(aria.content) - 360) < 3  # each voice its own
            # names that are paths or devices, and files that are not WAV, are refused
            for bad in ("../evil", "con", "Leon"):
                resp = await http.post("/voices", data={"voice_name": bad}, files={"voice_file": ("x.wav", tone_wav(6.0), "audio/wav")}, headers=auth)
                assert resp.status_code == 422, bad
            assert not (tmp_path / "evil.wav").exists()
            junk = await http.post("/voices", data={"voice_name": "junk"}, files={"voice_file": ("x.wav", b"MZ\x90\x00 not a wav", "audio/wav")}, headers=auth)
            assert junk.status_code == 422
            assert (await http.post("/v1/audio/speech", json={"input": "x" * 4001, "voice": "leon"}, headers=auth)).status_code == 413
            # the one-off upload endpoint (no library) works and never lands in the library
            upload = await http.post("/v1/audio/speech/upload", data={"input": "One-off voice."},
                                     files={"voice_file": ("ref.wav", tone_wav(5.0), "audio/wav")}, headers=auth)
            assert upload.status_code == 200 and upload.content[:4] == b"RIFF"
            assert sorted(p.name for p in (tmp_path / "voices").iterdir()) == ["aria.wav", "leon.wav"]
            assert (await http.delete("/voices/leon", headers=auth)).status_code == 200
            assert (await http.post("/v1/audio/speech", json={"input": "Gone?", "voice": "leon"}, headers=auth)).status_code == 404
    finally:
        proc.kill()
        proc.wait(10)


def test_the_server_exits_when_the_process_that_started_it_dies(tmp_path):
    parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    proc = start_fake(tmp_path, free_port(), parent=parent.pid)
    try:
        assert proc.poll() is None
        parent.kill()
        parent.wait(10)
        proc.wait(timeout=20)  # gone by itself: a crashed NEURONYX never leaves the model on the GPU
    finally:
        for p in (proc, parent):
            if p.poll() is None:
                p.kill()


# ------------------------------------------------------------------ the manager
def test_the_child_gets_none_of_the_apps_secrets(monkeypatch):
    for name, value in (("NYX_SECRET_KEY", "s3cret"), ("NYX_DB_PASSWORD", "pw"), ("OPENAI_API_KEY", "sk-x"), ("HF_TOKEN", "hf_x"),
                        ("NYX_ADMIN_PASSWORD", "admin"), ("SOME_HARMLESS_SETTING", "1")):
        monkeypatch.setenv(name, value)
    env = voiceclone.child_env("the-key")
    assert env["NYX_VOICECLONE_KEY"] == "the-key"
    assert [n for n in env if n.upper().startswith("NYX_")] == ["NYX_VOICECLONE_KEY"]
    assert not {"OPENAI_API_KEY", "HF_TOKEN"} & set(env) and "s3cret" not in env.values()
    assert env["SOME_HARMLESS_SETTING"] == "1" and env["HF_HUB_DISABLE_TELEMETRY"] == "1"


def test_a_stale_pid_file_only_ever_stops_our_own_server(tmp_path, monkeypatch):
    from neuronyx.config import get_settings

    monkeypatch.setattr(get_settings(), "voiceclone_home", str(tmp_path))
    assert voiceclone.pid_file() == tmp_path / "server.pid"
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    ours = None
    try:
        (tmp_path / "server.pid").write_text(str(other.pid))
        voiceclone.kill_stale()
        time.sleep(0.5)
        assert other.poll() is None, "an unrelated process with a reused PID must survive"
        assert not (tmp_path / "server.pid").exists()
        ours = start_fake(tmp_path / "home", free_port())
        (tmp_path / "server.pid").write_text(str(ours.pid))
        voiceclone.kill_stale()
        ours.wait(timeout=15)
    finally:
        for p in (other, ours):
            if p is not None and p.poll() is None:
                p.kill()


@pytest.fixture
async def managed(monkeypatch, tmp_path):
    """NEURONYX runs its own (fake) voice-clone server for one test."""
    from neuronyx.config import get_settings
    from neuronyx.services import tts

    settings = get_settings()
    for name, value in (("voiceclone_python", sys.executable), ("voiceclone_fake", True), ("voiceclone_home", str(tmp_path)),
                        ("voiceclone_idle_s", 900), ("clone_tts_url", f"http://127.0.0.1:{free_port()}"),
                        ("clone_tts_flavor", "chatterbox")):
        monkeypatch.setattr(settings, name, value)
    tts._LIBRARY.clear()
    voiceclone.SERVER.last_error = ""
    yield voiceclone.SERVER, tmp_path, settings
    await voiceclone.SERVER.stop()
    voiceclone.SERVER.last_error = ""
    tts._LIBRARY.clear()


async def test_the_app_runs_its_own_voice_server_on_demand(client, managed):
    server, home, settings = managed
    assert (await client.get("/api/characters")).status_code == 200
    created = (await make_character(client, "Leon")).json()
    voice = f"nyx-char-{created['id']}"
    ready = await wait_clone_ready(client, created["id"])
    assert ready["clone_ready"]
    stored = home / "voices" / f"{voice}.wav"
    assert stored.is_file() and not server.running  # adding a character never wakes the GPU
    expected = 200.0 + frames_of(stored.read_bytes()) % 400  # the fake engine's pitch for exactly this sample

    resp = await client.post("/api/tts", json={"text": "Testing the managed voice server.", "character_id": created["id"]})
    assert resp.status_code == 200 and resp.headers["x-nyx-voice-engine"] == "clone", resp.text
    assert server.running and server.proc is not None
    assert abs(pitch_of(resp.content) - expected) < 3  # Leon's own sample spoke, not some default voice
    status = await client.get("/api/system/status", params={"fresh": "true"})
    assert status.status_code == 200 and status.json()["services"]["voice_clone"] is True

    settings.voiceclone_idle_s = 1  # clamped to 10 s
    await wait_until(lambda: _stopped(server), timeout=30)
    await wait_until(lambda: _gone(home / "server.pid"), timeout=10)  # removed a moment after the process ends
    status = await client.get("/api/system/status", params={"fresh": "true"})
    assert status.json()["services"]["voice_clone"] is True  # asleep, not missing: it starts on demand

    resp = await client.post("/api/tts", json={"text": "And back on demand.", "character_id": created["id"]})
    assert resp.status_code == 200 and resp.headers["x-nyx-voice-engine"] == "clone"
    assert server.running
    await client.delete(f"/api/characters/{created['id']}")
    await wait_until(lambda: _gone(stored), timeout=15)


async def _stopped(server) -> bool:
    return not server.running


async def _gone(path: Path) -> bool:
    return not path.exists()
