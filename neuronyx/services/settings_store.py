"""Small key/value app settings stored in PostgreSQL (``settings`` table) with a Redis read cache."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from ..db import session_scope
from ..models import Setting
from ..redisx import get_json, get_redis, key, set_json

LEGAL_VERSION = "2026-12-10"

# UI theme: "dark" (default), "light" or "system" (follows the OS via prefers-color-scheme).
# Stored in the settings table so every device of the single user agrees; each browser also keeps a
# copy in the nyx_theme cookie so pages render with the right <html data-theme> on the first paint.
THEMES = ("dark", "light", "system")
DEFAULT_THEME = "dark"
THEME_COOKIE = "nyx_theme"
_THEME = {"value": DEFAULT_THEME}


async def get_setting(name: str, default: Any = None) -> Any:
    cached = await get_json(key("setting", name))
    if cached is not None:
        return cached.get("v", default)
    async with session_scope() as db:
        value = (await db.execute(select(Setting.value).where(Setting.key == name))).scalar_one_or_none()
    result = (value or {}).get("v", default) if value is not None else default
    await set_json(key("setting", name), {"v": result}, ttl=300)
    return result


async def set_setting(name: str, value: Any) -> None:
    async with session_scope() as db:
        stmt = insert(Setting).values(key=name, value={"v": value})
        stmt = stmt.on_conflict_do_update(index_elements=[Setting.key], set_={"value": {"v": value}})
        await db.execute(stmt)
    await set_json(key("setting", name), {"v": value}, ttl=300)


def clean_theme(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if text in THEMES else None


def cached_theme() -> str:
    """Last theme read from or written to the database. No I/O: templates render synchronously."""
    return _THEME["value"]


async def get_theme() -> str:
    theme = clean_theme(await get_setting("ui_theme", DEFAULT_THEME)) or DEFAULT_THEME
    _THEME["value"] = theme
    return theme


async def set_theme(value: str) -> str:
    theme = clean_theme(value)
    if theme is None:
        raise ValueError(f"theme must be one of: {', '.join(THEMES)}")
    await set_setting("ui_theme", theme)
    _THEME["value"] = theme
    return theme


async def sync_legal_cache() -> bool:
    accepted = await get_setting("legal_accepted", None)
    redis = get_redis()
    from ..security.auth import LEGAL_CACHE_KEY

    if accepted and accepted.get("version") == LEGAL_VERSION:
        await redis.set(LEGAL_CACHE_KEY, b"1")
        return True
    await redis.delete(LEGAL_CACHE_KEY)
    return False
