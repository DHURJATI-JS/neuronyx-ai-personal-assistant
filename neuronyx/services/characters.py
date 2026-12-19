"""Companion characters: photo, name, persona (system personality), voice sample and voice settings.

* Photos are decoded with Pillow, auto-rotated, downscaled and re-encoded to WebP: this strips EXIF/GPS
  metadata and neutralises polyglot/exploit payloads. Uploads are malware-scanned first.
* Voice samples must be 6-10 s WAV (the browser converts recordings/uploads to WAV); they are validated
  with :func:`core.audio.validate_voice_sample` and registered with the voice-clone engine in a background job.
* Replacing or deleting a photo/voice moves the old file to the recycle bin (manual permanent delete only).
* The built-in NYX character cannot be deleted.
"""

from __future__ import annotations

import asyncio
import io
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import defer

from ..config import get_settings
from ..core import recycle
from ..core.audio import AudioError, validate_voice_sample
from ..core.jobs import JobContext, enqueue, handler
from ..core.paging import DEFAULT_PAGE, fetch_page
from ..core.paths import characters_box
from ..core.scanner import scan_bytes
from ..core.sniff import sniff
from ..db import session_scope
from ..models import Character
from . import tts
from .settings_store import get_setting, set_setting

log = logging.getLogger("neuronyx.characters")

PHOTO_MAX_SIDE = 768
LIST_PERSONA_CHARS = 400  # a card shows four lines; the editor loads GET /api/characters/{id}
ALLOWED_PHOTO_FORMATS = {"PNG", "JPEG", "WEBP", "GIF", "BMP"}


class CharacterError(ValueError):
    pass


def character_json(c: Character, persona: str | None = None) -> dict[str, Any]:
    version = int((c.updated_at or c.created_at or datetime.now(UTC)).timestamp())
    return {
        "id": c.id,
        "name": c.name,
        "persona": c.persona if persona is None else persona,
        "greeting": c.greeting,
        "photo_url": f"/api/characters/{c.id}/photo?v={version}" if c.photo_file else None,
        "voice_url": f"/api/characters/{c.id}/voice?v={version}" if c.voice_file else None,
        "voice_engine": c.voice_engine,
        "kokoro_voice": c.kokoro_voice,
        "has_voice": bool(c.voice_file),
        "voice_seconds": round(c.voice_seconds, 2) if c.voice_seconds else None,
        "clone_ready": bool(c.clone_voice_id),
        "speech_rate": c.speech_rate,
        "accent": c.accent,
        "is_builtin": c.is_builtin,
        "consent_confirmed": c.consent_confirmed,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


async def active_character_id() -> int | None:
    """The chosen companion, or the built-in one when none is chosen (or the chosen one no longer exists)."""
    chosen = await get_setting("active_character_id")
    wanted = int(chosen) if chosen is not None else 0
    async with session_scope() as db:
        return await db.scalar(select(Character.id).where(or_(Character.id == wanted, Character.is_builtin.is_(True)))
                               .order_by((Character.id == wanted).desc(), Character.id).limit(1))


async def page_of_characters(limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    """The built-in one first, then in the order they were made."""
    stmt = select(Character, func.left(Character.persona, LIST_PERSONA_CHARS)).options(defer(Character.persona, raiseload=True))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [Character.is_builtin.desc(), Character.created_at.asc(), Character.id.asc()], limit=limit, cursor=cursor)
    return {"characters": [character_json(c, persona) for c, persona in page.items], "next_cursor": page.next_cursor,
            "active_id": await active_character_id()}


async def count_characters() -> int:
    async with session_scope() as db:
        return await db.scalar(select(func.count(Character.id))) or 0


async def get_character(character_id: int) -> Character | None:
    async with session_scope() as db:
        return await db.get(Character, character_id)


async def activate(character_id: int) -> None:
    if await get_character(character_id) is None:
        raise LookupError("character not found")
    await set_setting("active_character_id", character_id)


# ---------------------------------------------------------------- validation
def _clean_text(value: str | None, field: str, limit: int, required: bool = False) -> str:
    text = (value or "").strip()
    if required and not text:
        raise CharacterError(f"{field} is required")
    if len(text) > limit:
        raise CharacterError(f"{field} is too long (max {limit} characters)")
    return text


def _clean_accent(value: str | None) -> str:
    accent = (value or "#1793d1").strip()
    hexdigits = "0123456789abcdefABCDEF"
    if len(accent) == 7 and accent[0] == "#" and all(ch in hexdigits for ch in accent[1:]):
        return accent.lower()
    raise CharacterError("accent must be a colour like #1793d1")


def _clean_rate(value: float | None) -> float:
    rate = 1.0 if value is None else float(value)
    if not 0.6 <= rate <= 1.5:
        raise CharacterError("speech rate must be between 0.6 and 1.5")
    return round(rate, 2)


def _process_photo(data: bytes) -> bytes:
    from PIL import Image, ImageOps, UnidentifiedImageError

    Image.MAX_IMAGE_PIXELS = 40_000_000
    try:
        with Image.open(io.BytesIO(data)) as probe:
            fmt = probe.format
            probe.verify()
        if fmt not in ALLOWED_PHOTO_FORMATS:
            raise CharacterError(f"unsupported image format {fmt}")
        with Image.open(io.BytesIO(data)) as img:
            img.seek(0)
            img = ImageOps.exif_transpose(img)
            has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
            img = img.convert("RGBA" if has_alpha else "RGB")
            img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
            out = io.BytesIO()
            img.save(out, "WEBP", quality=88, method=4)
            return out.getvalue()
    except CharacterError:
        raise
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError) as exc:
        raise CharacterError(f"not a valid image: {type(exc).__name__}") from exc


async def prepare_photo(data: bytes, filename: str) -> bytes:
    settings = get_settings()
    if not data:
        raise CharacterError("the photo is empty")
    if len(data) > settings.max_image_mb * 1024 * 1024:
        raise CharacterError(f"photo is larger than {settings.max_image_mb} MB")
    if sniff(data).family != "image" or sniff(data).kind == "svg":
        raise CharacterError("the photo must be a PNG, JPEG, WebP, GIF or BMP image")
    report = await scan_bytes(data, filename or "photo")
    if report.verdict in ("infected", "suspicious"):
        raise CharacterError(f"photo rejected by the malware scanner: {report.summary()}")
    return await asyncio.to_thread(_process_photo, data)


async def prepare_voice(data: bytes, filename: str) -> tuple[bytes, float]:
    settings = get_settings()
    if not data:
        raise CharacterError("the voice sample is empty")
    if len(data) > settings.max_voice_mb * 1024 * 1024:
        raise CharacterError(f"voice sample is larger than {settings.max_voice_mb} MB")
    if sniff(data).kind != "wav":
        raise CharacterError("the voice sample must be a WAV file (the page converts recordings automatically)")
    try:
        info = await asyncio.to_thread(validate_voice_sample, data, settings.voice_min_seconds, settings.voice_max_seconds)
    except AudioError as exc:
        raise CharacterError(str(exc)) from exc
    report = await scan_bytes(data, filename or "voice.wav")
    if report.verdict == "infected":
        raise CharacterError(f"voice sample rejected by the malware scanner: {report.summary()}")
    return data, info.seconds


# --------------------------------------------------------------- storage io
def _asset_rel(character_id: int, kind: str) -> str:
    return f"{character_id}/{'photo.webp' if kind == 'photo' else 'voice.wav'}"


async def _write_asset(rel: str, data: bytes) -> None:
    await asyncio.to_thread(characters_box().write_bytes_atomic, rel, data)


async def _recycle_asset(db, rel: str | None, character: Character, label: str) -> None:
    if not rel:
        return
    path = characters_box().resolve(rel)
    if path.exists():
        await recycle.recycle(db, path, kind="character", original_path=rel,
                              meta={"character_id": character.id, "character": character.name, "asset": label})


async def voice_bytes(character: Character) -> bytes:
    if not character.voice_file:
        raise FileNotFoundError("character has no voice sample")
    return await asyncio.to_thread(characters_box().read_bytes, character.voice_file, 20 * 1024 * 1024)


async def asset_path(character: Character, kind: str):
    rel = character.photo_file if kind == "photo" else character.voice_file
    if not rel:
        return None
    path = characters_box().resolve(rel)
    return path if path.is_file() else None


async def mark_clone_ready(character_id: int, voice_name: str | None) -> None:
    async with session_scope() as db:
        await db.execute(update(Character).where(Character.id == character_id).values(clone_voice_id=voice_name))


# ---------------------------------------------------------------- mutations
async def create_character(
    *,
    name: str,
    persona: str = "",
    greeting: str = "",
    kokoro_voice: str | None = None,
    speech_rate: float | None = None,
    accent: str | None = None,
    consent: bool = False,
    photo: tuple[bytes, str] | None = None,
    voice: tuple[bytes, str] | None = None,
) -> dict[str, Any]:
    settings = get_settings()
    clean_name = _clean_text(name, "name", 80, required=True)
    clean_persona = _clean_text(persona, "persona", 6000)
    clean_greeting = _clean_text(greeting, "greeting", 1000)
    if (photo or voice) and not consent:
        raise CharacterError("confirm that you own this photo/voice or have explicit consent to use it")
    photo_bytes = await prepare_photo(*photo) if photo else None
    voice_data = await prepare_voice(*voice) if voice else None
    async with session_scope() as db:
        character = Character(
            name=clean_name,
            persona=clean_persona,
            greeting=clean_greeting,
            kokoro_voice=_clean_text(kokoro_voice, "kokoro voice", 120) or settings.kokoro_default_voice,
            speech_rate=_clean_rate(speech_rate),
            accent=_clean_accent(accent),
            voice_engine="clone" if voice_data else "kokoro",
            consent_confirmed=bool(consent),
        )
        db.add(character)
        await db.flush()
        try:
            if photo_bytes:
                character.photo_file = _asset_rel(character.id, "photo")
                await _write_asset(character.photo_file, photo_bytes)
            if voice_data:
                character.voice_file = _asset_rel(character.id, "voice")
                character.voice_seconds = voice_data[1]
                await _write_asset(character.voice_file, voice_data[0])
        except Exception:
            await asyncio.to_thread(_remove_dir_quietly, character.id)
            raise
        await db.flush()
        payload = character_json(character)
    if voice_data:
        await schedule_registration(payload["id"], payload["name"])
    return payload


def _remove_dir_quietly(character_id: int) -> None:
    import shutil

    folder = characters_box().root / str(character_id)
    shutil.rmtree(folder, ignore_errors=True)


async def update_character(
    character_id: int,
    *,
    name: str | None = None,
    persona: str | None = None,
    greeting: str | None = None,
    kokoro_voice: str | None = None,
    speech_rate: float | None = None,
    accent: str | None = None,
    consent: bool = False,
    photo: tuple[bytes, str] | None = None,
    voice: tuple[bytes, str] | None = None,
    remove_photo: bool = False,
    remove_voice: bool = False,
) -> dict[str, Any]:
    if (photo or voice) and not consent:
        raise CharacterError("confirm that you own this photo/voice or have explicit consent to use it")
    photo_bytes = await prepare_photo(*photo) if photo else None
    voice_data = await prepare_voice(*voice) if voice else None
    old_clone: str | None = None
    async with session_scope() as db:
        character = await db.get(Character, character_id, with_for_update=True)
        if character is None:
            raise LookupError("character not found")
        if name is not None:
            character.name = _clean_text(name, "name", 80, required=True)
        if persona is not None:
            character.persona = _clean_text(persona, "persona", 6000)
        if greeting is not None:
            character.greeting = _clean_text(greeting, "greeting", 1000)
        if kokoro_voice:
            character.kokoro_voice = _clean_text(kokoro_voice, "kokoro voice", 120)
        if speech_rate is not None:
            character.speech_rate = _clean_rate(speech_rate)
        if accent is not None:
            character.accent = _clean_accent(accent)
        if photo_bytes or remove_photo:
            await _recycle_asset(db, character.photo_file, character, "photo")
            character.photo_file = None
            if photo_bytes:
                character.photo_file = _asset_rel(character.id, "photo")
                await _write_asset(character.photo_file, photo_bytes)
        if voice_data or remove_voice:
            await _recycle_asset(db, character.voice_file, character, "voice")
            old_clone = character.clone_voice_id
            character.voice_file = None
            character.voice_seconds = None
            character.clone_voice_id = None
            character.voice_engine = "kokoro"
            if voice_data:
                character.voice_file = _asset_rel(character.id, "voice")
                character.voice_seconds = voice_data[1]
                character.voice_engine = "clone"
                await _write_asset(character.voice_file, voice_data[0])
        if photo or voice:
            character.consent_confirmed = True
        character.updated_at = datetime.now(UTC)
        await db.flush()
        payload = character_json(character)
    if old_clone:
        await tts.clone_unregister(old_clone)
    if voice_data:
        await schedule_registration(payload["id"], payload["name"])
    return payload


async def delete_character(character_id: int) -> dict[str, Any]:
    voice_name: str | None = None
    async with session_scope() as db:
        character = await db.get(Character, character_id, with_for_update=True)
        if character is None:
            raise LookupError("character not found")
        if character.is_builtin:
            raise CharacterError("the built-in NYX character cannot be deleted")
        await _recycle_asset(db, character.photo_file, character, "photo")
        await _recycle_asset(db, character.voice_file, character, "voice")
        voice_name = character.clone_voice_id
        await db.delete(character)
        builtin_id = (await db.execute(select(Character.id).where(Character.is_builtin.is_(True)))).scalar_one_or_none()
    await asyncio.to_thread(_remove_dir_quietly, character_id)
    active = await get_setting("active_character_id")
    if active is not None and int(active) == character_id and builtin_id is not None:
        await set_setting("active_character_id", builtin_id)
    if voice_name:
        await tts.clone_unregister(voice_name)
    return {"ok": True, "active_id": builtin_id if active is not None and int(active) == character_id else active}


# ------------------------------------------------------- clone registration
async def schedule_registration(character_id: int, name: str) -> str:
    return await enqueue("voice.register", {"character_id": character_id}, title=f"register voice: {name}", notify=False)


@handler("voice.register")
async def register_job(ctx: JobContext) -> dict[str, Any]:
    character = await get_character(int(ctx.payload["character_id"]))
    if character is None or not character.voice_file:
        return {"skipped": "no voice sample"}
    if not await tts.clone_health():
        return {"skipped": "voice-clone engine offline - will register on first use"}
    await ctx.progress(30, "uploading sample to the voice-clone engine")
    voice_name = tts.clone_voice_name(character.id)
    await tts.clone_register(voice_name, await voice_bytes(character))
    await mark_clone_ready(character.id, voice_name)
    return {"voice": voice_name, "character_id": character.id}
