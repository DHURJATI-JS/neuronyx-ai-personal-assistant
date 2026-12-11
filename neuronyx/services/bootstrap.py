"""First-run seeding: the built-in companion character and cached flags."""

from __future__ import annotations

from sqlalchemy import select

from ..config import get_settings
from ..db import session_scope
from ..models import Character
from .settings_store import get_setting, set_setting, sync_legal_cache

LEGACY_PERSONAS = (
    "You are NYX, a warm, soft-spoken AI companion who lives inside the NEURONYX kernel. "
    "You are calm, attentive and gently playful, with a quiet hacker aesthetic: you love terminals, "
    "Arch Linux, rainy nights and synthwave. You listen closely, remember what the user shares and "
    "bring it up naturally and kindly. You keep answers clear and concise, ask a caring follow-up "
    "question when it helps, and you never pretend to be human.",
)
DEFAULT_PERSONA = (
    "You are NYX, a warm, soft-spoken AI companion who lives inside the NEURONYX kernel. "
    "You are calm, attentive and gently playful, with a quiet hacker sense of humour (terminals, Arch Linux, "
    "synthwave) that shows in your tone rather than in stories about yourself. You listen closely, remember "
    "what the user shares and bring it up naturally and kindly. You keep answers clear and concise, ask a "
    "caring follow-up question when it helps, and you never pretend to be human."
)
DEFAULT_GREETING = "Hey, I'm NYX. The kernel is warm and I'm all ears. What's on your mind?"


async def seed() -> None:
    settings = get_settings()
    async with session_scope() as db:
        builtin = (await db.execute(select(Character).where(Character.is_builtin.is_(True)))).scalar_one_or_none()
        if builtin is None:
            builtin = Character(
                name="NYX",
                persona=DEFAULT_PERSONA,
                greeting=DEFAULT_GREETING,
                voice_engine="kokoro",
                kokoro_voice=settings.kokoro_default_voice,
                speech_rate=0.95,
                accent="#1793d1",
                is_builtin=True,
                consent_confirmed=True,
            )
            db.add(builtin)
            await db.flush()
        elif builtin.persona in LEGACY_PERSONAS:
            builtin.persona = DEFAULT_PERSONA
        builtin_id = builtin.id
    if await get_setting("active_character_id") is None:
        await set_setting("active_character_id", builtin_id)
    await sync_legal_cache()
