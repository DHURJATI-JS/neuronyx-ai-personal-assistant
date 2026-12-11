"""Password vault storage. Zero-knowledge by design: the browser derives an AES-GCM key from the master password
(PBKDF2-SHA256, never sent here) and only ever uploads ciphertext. This module can validate shapes and sizes,
nothing more - it cannot decrypt, and nothing else in NEURONYX (the AI, memory, search, exports, logs) reads
these tables (a policy test enforces that only this module and its router import the vault models)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import delete, func, select

from ..db import session_scope
from ..models import VaultEntry, VaultMeta

B64 = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
MIN_ITERATIONS = 300_000
MAX_ITERATIONS = 5_000_000
MAX_ENTRY_CT = 64 * 1024  # base64 characters of one encrypted entry
MAX_ENTRIES = 5000
CHECK_CT_MAX = 256


class VaultError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def b64(value: Any, *, name: str, min_len: int = 4, max_len: int = MAX_ENTRY_CT) -> str:
    text = str(value or "")
    if not min_len <= len(text) <= max_len or len(text) % 4 or any(ch not in B64 for ch in text):
        raise VaultError(f"{name} must be base64 ({min_len}-{max_len} characters)")
    return text


def iv_of(value: Any) -> str:
    text = b64(value, name="iv", min_len=16, max_len=16)  # 12 random bytes for AES-GCM
    return text


def _meta_json(meta: VaultMeta | None) -> dict[str, Any] | None:
    if meta is None:
        return None
    return {"kdf": meta.kdf, "iterations": meta.iterations, "salt": meta.salt, "check": {"iv": meta.check_iv, "ct": meta.check_ct},
            "updated_at": meta.updated_at.isoformat() if meta.updated_at else None}


def _entry_json(entry: VaultEntry) -> dict[str, Any]:
    return {"id": entry.id, "iv": entry.iv, "ct": entry.ct, "updated_at": entry.updated_at.isoformat() if entry.updated_at else None}


async def snapshot() -> dict[str, Any]:
    """Everything the browser needs to unlock and list the vault (ciphertext only). Two queries."""
    async with session_scope() as db:
        meta = await db.get(VaultMeta, 1)
        entries = (await db.execute(select(VaultEntry).order_by(VaultEntry.id))).scalars().all() if meta else []
    return {"configured": meta is not None, "meta": _meta_json(meta), "entries": [_entry_json(e) for e in entries]}


def _meta_fields(data: dict[str, Any]) -> dict[str, Any]:
    iterations = data.get("iterations")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
        raise VaultError(f"iterations must be {MIN_ITERATIONS:,}-{MAX_ITERATIONS:,}")
    check = data.get("check") or {}
    return {"iterations": iterations, "salt": b64(data.get("salt"), name="salt", min_len=24, max_len=44),
            "check_iv": iv_of(check.get("iv")), "check_ct": b64(check.get("ct"), name="check", min_len=16, max_len=CHECK_CT_MAX)}


async def setup(data: dict[str, Any]) -> dict[str, Any]:
    fields = _meta_fields(data)
    async with session_scope() as db:
        if await db.get(VaultMeta, 1) is not None:
            raise VaultError("the vault already exists - unlock it, or reset it first", 409)
        db.add(VaultMeta(id=1, kdf="pbkdf2-sha256", **fields))
    return await snapshot()


async def _require_vault(db) -> VaultMeta:
    meta = await db.get(VaultMeta, 1)
    if meta is None:
        raise VaultError("create the vault first", 409)
    return meta


async def add(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned = [(iv_of(item.get("iv")), b64(item.get("ct"), name="ct", min_len=16)) for item in entries]
    async with session_scope() as db:
        await _require_vault(db)
        count = (await db.execute(select(func.count(VaultEntry.id)))).scalar_one()
        if count + len(cleaned) > MAX_ENTRIES:
            raise VaultError(f"the vault holds at most {MAX_ENTRIES} entries", 413)
        rows = [VaultEntry(iv=iv, ct=ct) for iv, ct in cleaned]
        db.add_all(rows)
        await db.flush()
        return [_entry_json(row) for row in rows]


async def update(entry_id: int, item: dict[str, Any]) -> dict[str, Any]:
    iv, ct = iv_of(item.get("iv")), b64(item.get("ct"), name="ct", min_len=16)
    async with session_scope() as db:
        entry = await db.get(VaultEntry, entry_id)
        if entry is None:
            raise VaultError("entry not found", 404)
        entry.iv, entry.ct = iv, ct
        await db.flush()
        return _entry_json(entry)


async def remove(entry_id: int) -> None:
    async with session_scope() as db:
        result = await db.execute(delete(VaultEntry).where(VaultEntry.id == entry_id))
        if not result.rowcount:
            raise VaultError("entry not found", 404)


async def rekey(data: dict[str, Any]) -> dict[str, Any]:
    """New master password: every entry re-encrypted in the browser, swapped in ONE transaction (all or nothing)."""
    fields = _meta_fields(data)
    items = data.get("entries")
    if not isinstance(items, list):
        raise VaultError("entries must be a list")
    cleaned = {}
    for item in items:
        entry_id = item.get("id") if isinstance(item, dict) else None
        if isinstance(entry_id, bool) or not isinstance(entry_id, int):
            raise VaultError("every entry needs its id")
        cleaned[entry_id] = (iv_of(item.get("iv")), b64(item.get("ct"), name="ct", min_len=16))
    async with session_scope() as db:
        meta = await _require_vault(db)
        rows = (await db.execute(select(VaultEntry))).scalars().all()
        if {row.id for row in rows} != set(cleaned):
            raise VaultError("re-encrypt every entry (the vault changed - reload and try again)", 409)
        for row in rows:
            row.iv, row.ct = cleaned[row.id]
        for key, value in fields.items():
            setattr(meta, key, value)
    return await snapshot()


async def reset() -> None:
    async with session_scope() as db:
        await db.execute(delete(VaultEntry))
        await db.execute(delete(VaultMeta))
