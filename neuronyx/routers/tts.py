"""Speech endpoints: text-to-speech, speech-to-text and engine status."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from ..config import get_settings
from ..security.auth import api_user
from ..security.ratelimit import hit
from ..services import characters as characters_service
from ..services import stt as stt_service
from ..services import tts as tts_service
from ..services.chat import load_character

router = APIRouter()


class TTSIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    character_id: int | None = None


@router.post("/api/tts")
async def text_to_speech(body: TTSIn, session=Depends(api_user)):
    limit = await hit("tts", limit=240, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "too many speech requests", headers={"Retry-After": str(limit.reset_in)})
    character = await load_character(body.character_id)
    if body.character_id is not None and character is None:
        raise HTTPException(404, "character not found")
    try:
        speech = await tts_service.synthesize(body.text, character)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except tts_service.TTSUnavailable as exc:
        return JSONResponse({"detail": f"no speech engine available: {exc}", "fallback": "browser"}, status_code=503)
    return Response(
        speech.audio,
        media_type=speech.mime,
        headers={
            "x-nyx-voice-engine": speech.engine,
            "x-nyx-voice": speech.voice,
            "x-nyx-tts-cache": "hit" if speech.cached else "miss",
            "cache-control": "private, max-age=600",
        },
    )


@router.get("/api/tts/voices")
async def voices(session=Depends(api_user)):
    settings = get_settings()
    try:
        kokoro = await tts_service.kokoro_voices()
        online = True
    except tts_service.TTSUnavailable:
        kokoro, online = [], False
    return {"default": settings.kokoro_default_voice, "kokoro": kokoro, "kokoro_online": online,
            "clone_online": await tts_service.clone_health()}


@router.post("/api/stt")
async def speech_to_text(request: Request, language: str | None = None, session=Depends(api_user)):
    limit = await hit("stt", limit=120, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "too many transcription requests", headers={"Retry-After": str(limit.reset_in)})
    audio = await request.body()
    mime = request.headers.get("content-type", "audio/wav").split(";")[0].strip() or "audio/wav"
    try:
        result = await stt_service.transcribe(audio, mime, language)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except stt_service.STTUnavailable as exc:
        return JSONResponse({"detail": str(exc), "fallback": "browser"}, status_code=503)
    return result


@router.get("/api/speech/status")
async def speech_status(session=Depends(api_user)):
    settings = get_settings()
    engines = await tts_service.engines_status()
    characters, active_id = await characters_service.list_characters()
    return {
        "tts": engines,
        "stt": await stt_service.health(),
        "stt_flavor": settings.stt_flavor,
        "default_voice": settings.kokoro_default_voice,
        "action_wait_s": settings.live_action_wait_s,
        "active_character_id": active_id,
        "characters": len(characters),
    }
