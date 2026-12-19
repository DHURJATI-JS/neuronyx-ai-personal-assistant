"""Characters page + CRUD API (multipart: photo + 6-10 s WAV voice sample)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from ..config import get_settings
from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
from ..security.auth import api_user, page_user
from ..services import characters as characters_service
from ..services.characters import CharacterError
from ..templating import render

router = APIRouter()


@router.get("/characters")
async def characters_page(request: Request, session=Depends(page_user)):
    settings = get_settings()
    return render(request, "characters.html", page="characters", title="characters",
                  voice_min=settings.voice_min_seconds, voice_max=settings.voice_max_seconds,
                  default_voice=settings.kokoro_default_voice)


@router.get("/api/characters")
async def list_characters(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    return await characters_service.page_of_characters(limit, cursor)


@router.get("/api/characters/{character_id}")
async def one_character(character_id: int, session=Depends(api_user)):
    """Everything about one character: the list shortens the persona."""
    character = await characters_service.get_character(character_id)
    if character is None:
        raise HTTPException(404, "character not found")
    return characters_service.character_json(character)


async def _read(upload: UploadFile | None, limit_mb: int) -> tuple[bytes, str] | None:
    if upload is None or not upload.filename:
        return None
    data = await upload.read(limit_mb * 1024 * 1024 + 1)
    if len(data) > limit_mb * 1024 * 1024:
        raise HTTPException(413, f"file is larger than {limit_mb} MB")
    return (data, upload.filename) if data else None


def _bool(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "on", "yes")


@router.post("/api/characters")
async def create_character(
    name: str = Form(..., max_length=80),
    persona: str = Form("", max_length=6000),
    greeting: str = Form("", max_length=1000),
    kokoro_voice: str = Form("", max_length=120),
    speech_rate: float = Form(1.0),
    accent: str = Form("#1793d1", max_length=7),
    consent: str = Form(""),
    photo: UploadFile | None = File(None),
    voice: UploadFile | None = File(None),
    session=Depends(api_user),
):
    settings = get_settings()
    try:
        return await characters_service.create_character(
            name=name, persona=persona, greeting=greeting, kokoro_voice=kokoro_voice or None,
            speech_rate=speech_rate, accent=accent, consent=_bool(consent),
            photo=await _read(photo, settings.max_image_mb), voice=await _read(voice, settings.max_voice_mb),
        )
    except CharacterError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.patch("/api/characters/{character_id}")
async def update_character(
    character_id: int,
    name: str | None = Form(None, max_length=80),
    persona: str | None = Form(None, max_length=6000),
    greeting: str | None = Form(None, max_length=1000),
    kokoro_voice: str | None = Form(None, max_length=120),
    speech_rate: float | None = Form(None),
    accent: str | None = Form(None, max_length=7),
    consent: str = Form(""),
    remove_photo: str = Form(""),
    remove_voice: str = Form(""),
    photo: UploadFile | None = File(None),
    voice: UploadFile | None = File(None),
    session=Depends(api_user),
):
    settings = get_settings()
    try:
        return await characters_service.update_character(
            character_id, name=name, persona=persona, greeting=greeting, kokoro_voice=kokoro_voice,
            speech_rate=speech_rate, accent=accent, consent=_bool(consent),
            photo=await _read(photo, settings.max_image_mb), voice=await _read(voice, settings.max_voice_mb),
            remove_photo=_bool(remove_photo), remove_voice=_bool(remove_voice),
        )
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except CharacterError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.delete("/api/characters/{character_id}")
async def delete_character(character_id: int, session=Depends(api_user)):
    try:
        return await characters_service.delete_character(character_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except CharacterError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/characters/{character_id}/activate")
async def activate(character_id: int, session=Depends(api_user)):
    try:
        await characters_service.activate(character_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"ok": True, "active_id": character_id}


@router.post("/api/characters/{character_id}/voice/register")
async def register_voice(character_id: int, session=Depends(api_user)):
    character = await characters_service.get_character(character_id)
    if character is None:
        raise HTTPException(404, "character not found")
    if not character.voice_file:
        raise HTTPException(409, "this character has no voice sample")
    job_id = await characters_service.schedule_registration(character.id, character.name)
    return {"job_id": job_id}


async def _asset(character_id: int, kind: str, mime: str):
    character = await characters_service.get_character(character_id)
    if character is None:
        raise HTTPException(404, "character not found")
    path = await characters_service.asset_path(character, kind)
    if path is None:
        raise HTTPException(404, f"no {kind}")
    return FileResponse(path, media_type=mime, headers={"cache-control": "private, max-age=86400", "x-content-type-options": "nosniff"})


@router.get("/api/characters/{character_id}/photo")
async def photo(character_id: int, session=Depends(api_user)):
    return await _asset(character_id, "photo", "image/webp")


@router.get("/api/characters/{character_id}/voice")
async def voice(character_id: int, session=Depends(api_user)):
    return await _asset(character_id, "voice", "audio/wav")
