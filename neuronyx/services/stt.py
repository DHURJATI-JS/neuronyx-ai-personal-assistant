"""Speech-to-text for live talk and VR.

Flavours (``NYX_STT_FLAVOR``)
  * ``raw``    - POST the audio bytes to ``{stt_url}/transcribe?language=xx`` and read ``{"text": ...}``
                 (the bundled ``docker/stt`` faster-whisper server, or any server with that contract)
  * ``openai`` - multipart ``POST {stt_url}/v1/audio/transcriptions`` (speaches, LocalAI, OpenAI, Groq...)
When the server is unavailable the browser's own SpeechRecognition is used instead (client side).
"""

from __future__ import annotations

import httpx

from ..config import get_settings
from ..state import state

MAX_AUDIO_BYTES = 8 * 1024 * 1024


class STTUnavailable(RuntimeError):
    pass


def _base() -> str:
    return get_settings().stt_url.rstrip("/")


async def health() -> bool:
    settings = get_settings()
    if not settings.stt_url:
        return False
    url = _base() + ("/health" if settings.stt_flavor == "raw" else "/v1/models")
    try:
        resp = await state().http.get(url, timeout=httpx.Timeout(4.0, connect=2.0))
    except httpx.HTTPError:
        return False
    if resp.status_code != 200:
        return False
    if settings.stt_flavor == "raw":
        try:
            return bool(resp.json().get("ready", True))
        except ValueError:
            return True
    return True


async def transcribe(audio: bytes, mime: str = "audio/wav", language: str | None = None) -> dict:
    settings = get_settings()
    if not settings.stt_url:
        raise STTUnavailable("no speech-to-text server configured")
    if not audio:
        raise ValueError("empty audio")
    if len(audio) > MAX_AUDIO_BYTES:
        raise ValueError("audio clip is too long")
    lang = (language or "").strip().lower()[:8]
    lang = lang if lang.isalpha() else ""
    timeout = httpx.Timeout(90.0, connect=3.0)
    try:
        if settings.stt_flavor == "openai":
            headers = {}
            if settings.stt_api_key.get_secret_value():
                headers["Authorization"] = f"Bearer {settings.stt_api_key.get_secret_value()}"
            data = {"model": settings.stt_model, "response_format": "json"}
            if lang:
                data["language"] = lang
            ext = "wav" if "wav" in mime else "webm" if "webm" in mime else "ogg" if "ogg" in mime else "bin"
            resp = await state().http.post(
                _base() + "/v1/audio/transcriptions",
                data=data,
                files={"file": (f"speech.{ext}", audio, mime)},
                headers=headers,
                timeout=timeout,
            )
        else:
            params = {"language": lang} if lang else None
            resp = await state().http.post(
                _base() + "/transcribe", content=audio, params=params, headers={"content-type": mime}, timeout=timeout
            )
    except httpx.HTTPError as exc:
        raise STTUnavailable(f"speech-to-text unreachable ({type(exc).__name__})") from exc
    if resp.status_code != 200:
        raise STTUnavailable(f"speech-to-text returned HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise STTUnavailable("speech-to-text returned invalid JSON") from exc
    text = " ".join(str(payload.get("text", "")).split())
    return {"text": text, "engine": settings.stt_flavor, "language": payload.get("language") or lang or None}
