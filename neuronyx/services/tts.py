"""Text-to-speech: cloned character voices (Chatterbox TTS API) with Kokoro as the default/fallback.

Engines
  * Kokoro-FastAPI   ``POST {kokoro}/audio/speech`` (OpenAI-compatible; default soft female ``af_heart``)
  * Chatterbox API   voice library ``POST {clone}/voices`` (``voice_name``, ``voice_file``, ``language``),
                     ``DELETE {clone}/voices/{name}``, speech ``POST {clone}/v1/audio/speech`` with
                     ``{"input", "voice": <library name>}``. A voice the engine lost (restart, wiped volume)
                     is re-registered lazily from the stored WAV and the request is retried once.
                     The published images (travisvn/chatterbox-tts-api v1.0.x, ``:latest`` and ``:cpu``) have NO
                     voice library and answer an unknown voice name with their own default voice, so the library
                     is probed (``GET /voices``) and without one the reference WAV goes with every request
                     (``POST {clone}/v1/audio/speech/upload``) - a character never speaks in a stranger's voice.
  * "generic" clone flavour: ``POST {clone_tts_url}`` multipart (text + reference WAV) for other servers.

Results are cached in Redis by (engine, voice, speed, text) so repeated phrases play instantly.
When nothing can speak, :class:`TTSUnavailable` is raised and the browser falls back to speechSynthesis.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

from ..config import get_settings
from ..core.text import strip_markdown, truncate_chars
from ..models import Character
from ..redisx import get_json, get_redis, key, set_json
from ..state import state
from . import voiceclone

log = logging.getLogger("neuronyx.tts")

MAX_TTS_CHARS = 4000
CACHE_MAX_BYTES = 2 * 1024 * 1024
MIME_BY_FORMAT = {"mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/ogg"}


class TTSUnavailable(RuntimeError):
    pass


@dataclass(slots=True)
class Speech:
    audio: bytes
    mime: str
    engine: str  # kokoro | clone
    voice: str
    cached: bool = False


def clone_voice_name(character_id: int) -> str:
    return f"nyx-char-{character_id}"


def _timeout(read: float = 60.0) -> httpx.Timeout:
    return httpx.Timeout(read, connect=3.0)


def speakable(text: str) -> str:
    """Markdown-free, single-spaced text that TTS engines read naturally."""
    plain = strip_markdown(text or "")
    cleaned = " ".join(plain.replace("—", ", ").replace("–", ", ").split())
    return truncate_chars(cleaned, MAX_TTS_CHARS, marker="")


# ------------------------------------------------------------------ cache
def _cache_key(engine: str, voice: str, speed: float, text: str) -> str:
    digest = hashlib.sha1(f"{engine}|{voice}|{speed:.2f}|{text}".encode("utf-8", "replace")).hexdigest()
    return key("tts", digest)


async def _cache_get(name: str) -> Speech | None:
    raw = await get_redis().get(name)
    if not raw:
        return None
    header, sep, audio = raw.partition(b"\n\n")
    if not sep:
        return None
    mime, _, rest = header.decode("utf-8", "replace").partition("|")
    engine, _, voice = rest.partition("|")
    return Speech(audio=audio, mime=mime, engine=engine, voice=voice, cached=True)


async def _cache_put(name: str, speech: Speech) -> None:
    if len(speech.audio) > CACHE_MAX_BYTES:
        return
    header = f"{speech.mime}|{speech.engine}|{speech.voice}".encode()
    await get_redis().set(name, header + b"\n\n" + speech.audio, ex=get_settings().tts_cache_seconds)


# ----------------------------------------------------------------- Kokoro
async def kokoro_voices(force: bool = False) -> list[str]:
    """Voice ids offered by Kokoro-FastAPI (accepts both object and plain-string lists)."""
    cache = key("tts", "kokoro-voices")
    if not force:
        cached = await get_json(cache)
        if cached is not None:
            return cached
    url = get_settings().kokoro_base_url.rstrip("/") + "/audio/voices"
    try:
        resp = await state().http.get(url, timeout=_timeout(8.0))
    except httpx.HTTPError as exc:
        raise TTSUnavailable(f"kokoro unreachable ({type(exc).__name__})") from exc
    if resp.status_code != 200:
        raise TTSUnavailable(f"kokoro returned HTTP {resp.status_code}")
    voices: list[str] = []
    for item in resp.json().get("voices", []):
        name = item.get("id") or item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name:
            voices.append(name)
    await set_json(cache, voices, ttl=600)
    return voices


async def kokoro_speech(text: str, voice: str, speed: float = 1.0) -> Speech:
    settings = get_settings()
    fmt = settings.kokoro_format
    url = settings.kokoro_base_url.rstrip("/") + "/audio/speech"
    body = {"model": "kokoro", "input": text, "voice": voice, "response_format": fmt, "speed": round(max(0.5, min(speed, 2.0)), 2)}
    try:
        resp = await state().http.post(url, json=body, timeout=_timeout(90.0))
    except httpx.HTTPError as exc:
        raise TTSUnavailable(f"kokoro unreachable ({type(exc).__name__})") from exc
    if resp.status_code == 400 and voice != settings.kokoro_default_voice:
        log.warning("kokoro rejected voice %r, retrying with %s", voice, settings.kokoro_default_voice)
        return await kokoro_speech(text, settings.kokoro_default_voice, speed)
    if resp.status_code != 200 or not resp.content:
        raise TTSUnavailable(f"kokoro returned HTTP {resp.status_code}")
    mime = resp.headers.get("content-type", MIME_BY_FORMAT.get(fmt, "audio/mpeg")).split(";")[0].strip()
    return Speech(audio=resp.content, mime=mime, engine="kokoro", voice=voice)


# -------------------------------------------------------------- Chatterbox
def _clone_base() -> str:
    return get_settings().clone_tts_url.rstrip("/")


def _auth() -> dict[str, str]:
    return voiceclone.SERVER.headers()  # the key of NEURONYX's own voice-clone server; nothing for external engines


@contextlib.asynccontextmanager
async def _engine() -> AsyncIterator[None]:
    """Around every clone call: NEURONYX's own server is started if needed and kept up while the call runs."""
    if not voiceclone.SERVER.managed:
        yield
        return
    try:
        async with voiceclone.SERVER.use():
            yield
    except voiceclone.VoiceCloneUnavailable as exc:
        raise TTSUnavailable(f"voice-clone server: {exc}") from exc


async def clone_health() -> bool:
    if voiceclone.SERVER.managed:
        return voiceclone.SERVER.available()  # usable while it sleeps: it starts on demand
    try:
        resp = await state().http.get(_clone_base() + "/health", timeout=_timeout(4.0))
    except httpx.HTTPError:
        return False
    return resp.status_code == 200


async def prewarm_clone() -> None:
    """Live talk with a cloned voice is about to start: load the model now, not at the first sentence."""
    await voiceclone.prewarm()


_LIBRARY: dict[str, tuple[bool, float]] = {}  # clone engine URL -> (it has a voice library, when that was checked)
LIBRARY_TTL_S = 600.0


async def _voice_library() -> bool:
    """Does the Chatterbox engine keep a voice library (``/voices``)? Never assumed: an engine without one answers
    ``/v1/audio/speech`` for an unknown voice with its OWN default voice (HTTP 200), so trusting it would make a
    character speak in a stranger's voice. Checked once per 10 minutes."""
    base = _clone_base()
    known = _LIBRARY.get(base)
    if known is not None and time.monotonic() - known[1] < LIBRARY_TTL_S:
        return known[0]
    try:
        resp = await state().http.get(base + "/voices", headers=_auth(), timeout=_timeout(8.0))
    except httpx.HTTPError as exc:
        raise TTSUnavailable(f"voice-clone engine unreachable ({type(exc).__name__})") from exc
    if resp.status_code in (401, 403):
        raise TTSUnavailable("the voice-clone engine refused the key")
    if resp.status_code >= 500:
        raise TTSUnavailable(f"voice-clone engine returned HTTP {resp.status_code}")
    has_library = resp.status_code == 200
    _LIBRARY[base] = (has_library, time.monotonic())
    return has_library


async def _clone_upload(text: str, voice_name: str, load_wav) -> Speech:
    """An engine without a voice library: the character's reference clip goes with the request."""
    files = {"voice_file": ("reference.wav", await load_wav(), "audio/wav")}
    data = {"input": text, "exaggeration": "0.5", "cfg_weight": "0.5", "temperature": "0.8", "response_format": "wav"}
    try:
        resp = await state().http.post(_clone_base() + "/v1/audio/speech/upload", data=data, files=files, headers=_auth(),
                                       timeout=_timeout(180.0))
    except httpx.HTTPError as exc:
        raise TTSUnavailable(f"voice-clone engine unreachable ({type(exc).__name__})") from exc
    if resp.status_code != 200 or not resp.content:
        raise TTSUnavailable(f"voice-clone engine returned HTTP {resp.status_code}")
    mime = resp.headers.get("content-type", "audio/wav").split(";")[0].strip()
    return Speech(audio=resp.content, mime=mime, engine="clone", voice=voice_name)


async def clone_register(voice_name: str, wav: bytes) -> None:
    if get_settings().clone_tts_flavor != "chatterbox":
        return  # the generic flavour sends the reference clip with every request
    if voiceclone.SERVER.managed and not voiceclone.SERVER.running:
        try:  # straight into the library folder: adding a character never wakes the GPU
            voiceclone.SERVER.store_voice(voice_name, wav)
        except (OSError, voiceclone.VoiceCloneUnavailable) as exc:
            raise TTSUnavailable(f"could not store the voice sample ({exc})") from exc
        return
    async with _engine():
        if not await _voice_library():
            return  # nothing to register: the clip goes with every request (_clone_upload)
        files = {"voice_file": (f"{voice_name}.wav", wav, "audio/wav")}
        data = {"voice_name": voice_name, "language": "en"}
        try:
            resp = await state().http.post(_clone_base() + "/voices", data=data, files=files, headers=_auth(), timeout=_timeout(60.0))
            if resp.status_code in (400, 409, 422) and "exist" in resp.text.lower():
                await clone_unregister(voice_name)
                resp = await state().http.post(_clone_base() + "/voices", data=data, files=files, headers=_auth(), timeout=_timeout(60.0))
        except httpx.HTTPError as exc:
            raise TTSUnavailable(f"voice-clone engine unreachable ({type(exc).__name__})") from exc
    if resp.status_code not in (200, 201):
        raise TTSUnavailable(f"voice-clone engine refused the sample (HTTP {resp.status_code}: {resp.text[:160]})")


async def clone_unregister(voice_name: str) -> None:
    if get_settings().clone_tts_flavor != "chatterbox":
        return
    if voiceclone.SERVER.managed and not voiceclone.SERVER.running:
        voiceclone.SERVER.drop_voice(voice_name)
        return
    try:
        if not await _voice_library():
            return
        await state().http.delete(f"{_clone_base()}/voices/{voice_name}", headers=_auth(), timeout=_timeout(15.0))
    except (httpx.HTTPError, TTSUnavailable) as exc:
        log.info("could not unregister %s: %s", voice_name, exc)


async def clone_speech(text: str, voice_name: str, load_wav) -> Speech:
    """``load_wav`` is an async callable returning the reference WAV (read only when actually needed)."""
    settings = get_settings()
    if settings.clone_tts_flavor == "generic":
        files = {settings.clone_tts_audio_field: ("reference.wav", await load_wav(), "audio/wav")}
        try:
            resp = await state().http.post(_clone_base(), data={settings.clone_tts_text_field: text}, files=files, timeout=_timeout(180.0))
        except httpx.HTTPError as exc:
            raise TTSUnavailable(f"voice-clone engine unreachable ({type(exc).__name__})") from exc
        if resp.status_code != 200 or not resp.content:
            raise TTSUnavailable(f"voice-clone engine returned HTTP {resp.status_code}")
        return Speech(audio=resp.content, mime=resp.headers.get("content-type", "audio/wav").split(";")[0], engine="clone", voice="reference")

    async with _engine():
        if not await _voice_library():
            return await _clone_upload(text, voice_name, load_wav)
        body: dict[str, Any] = {"input": text, "voice": voice_name, "exaggeration": 0.5, "cfg_weight": 0.5, "temperature": 0.8}
        url = _clone_base() + "/v1/audio/speech"
        for attempt in range(2):
            try:
                resp = await state().http.post(url, json=body, headers=_auth(), timeout=_timeout(180.0))
            except httpx.HTTPError as exc:
                raise TTSUnavailable(f"voice-clone engine unreachable ({type(exc).__name__})") from exc
            if resp.status_code == 200 and resp.content:
                mime = resp.headers.get("content-type", "audio/wav").split(";")[0].strip()
                return Speech(audio=resp.content, mime=mime, engine="clone", voice=voice_name)
            if attempt == 0 and resp.status_code in (400, 404, 422):
                log.info("voice %s unknown to the clone engine (HTTP %s) - re-registering", voice_name, resp.status_code)
                await clone_register(voice_name, await load_wav())
                continue
            raise TTSUnavailable(f"voice-clone engine returned HTTP {resp.status_code}")
    raise TTSUnavailable("voice-clone engine failed")


# ----------------------------------------------------------------- facade
async def synthesize(text: str, character: Character | None, *, use_cache: bool = True) -> Speech:
    """Speak ``text`` with the character's cloned voice, else its Kokoro voice, else raise."""
    from . import characters as characters_service

    settings = get_settings()
    clean = speakable(text)
    if not clean:
        raise ValueError("nothing to say")
    speed = float(character.speech_rate) if character else 1.0
    errors: list[str] = []
    if character is not None and character.voice_engine == "clone" and character.voice_file:
        voice_name = character.clone_voice_id or clone_voice_name(character.id)
        cache_name = _cache_key("clone", voice_name, speed, clean)
        if use_cache and (hit := await _cache_get(cache_name)):
            return hit
        try:
            if not character.voice_file:
                raise FileNotFoundError("no voice sample")

            async def load_wav(c: Character = character) -> bytes:
                return await characters_service.voice_bytes(c)

            speech = await clone_speech(clean, voice_name, load_wav)
            if not character.clone_voice_id:
                await characters_service.mark_clone_ready(character.id, voice_name)
            await _cache_put(cache_name, speech)
            return speech
        except (TTSUnavailable, FileNotFoundError) as exc:
            errors.append(f"clone: {exc}")
            log.info("clone voice unavailable for %s, falling back to kokoro: %s", character.name, exc)
    voice = (character.kokoro_voice if character and character.kokoro_voice else settings.kokoro_default_voice)
    cache_name = _cache_key("kokoro", voice, speed, clean)
    if use_cache and (hit := await _cache_get(cache_name)):
        return hit
    try:
        speech = await kokoro_speech(clean, voice, speed)
    except TTSUnavailable as exc:
        errors.append(f"kokoro: {exc}")
        raise TTSUnavailable("; ".join(errors)) from exc
    await _cache_put(cache_name, speech)
    return speech


async def engines_status() -> dict[str, bool]:
    kokoro_ok = True
    try:
        await kokoro_voices(force=True)
    except TTSUnavailable:
        kokoro_ok = False
    return {"kokoro": kokoro_ok, "clone": await clone_health()}
