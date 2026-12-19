"""Password vault storage. Zero-knowledge by design: the browser derives an AES-GCM key from the master password
(PBKDF2-SHA256, never sent here) and only ever uploads ciphertext. This module can validate shapes and sizes,
nothing more - it cannot decrypt, and nothing else in NEURONYX (the AI, memory, search, exports, logs) reads
these tables (a policy test enforces that only this module and its router import the vault models). It cannot search
either, so the browser needs every entry: it gets them page by page and refuses to open an incomplete vault."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select, update as sql_update
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.paging import MAX_PAGE, Page, fetch_page
from ..db import session_scope
from ..models import VaultEntry, VaultMeta

B64 = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")
MIN_ITERATIONS = 300_000
MAX_ITERATIONS = 5_000_000
MAX_ENTRY_CT = 64 * 1024  # base64 characters of one encrypted entry
MAX_ENTRIES = 5000
REKEY_BATCH = 500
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


@asynccontextmanager
async def _session() -> AsyncIterator[AsyncSession]:
    """session_scope() for the vault: a database error, which ends up in the log, must not quote the values it was given."""
    try:
        async with session_scope() as db:
            yield db
    except StatementError as exc:
        exc.hide_parameters = True
        raise


async def _one_snapshot(db: AsyncSession) -> None:
    """The settings and the entries of one answer belong together, even while a re-key is being committed."""
    await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})


async def _page(db: AsyncSession, meta: VaultMeta, limit: int, cursor: str | None = None) -> Page:
    # the tag makes a cursor from before a re-key (or a reset) invalid: nobody loads a vault half old, half new
    return await fetch_page(db, select(VaultEntry), [VaultEntry.id.asc()], limit=limit, cursor=cursor, tag=meta.updated_at.isoformat())


async def snapshot(limit: int = MAX_PAGE) -> dict[str, Any]:
    """What the browser needs to unlock the vault (ciphertext only): its settings and the first page. Two queries."""
    async with _session() as db:
        await _one_snapshot(db)
        meta = await db.get(VaultMeta, 1)
        page = await _page(db, meta, limit) if meta else Page([], None)
    return {"configured": meta is not None, "meta": _meta_json(meta), "entries": [_entry_json(e) for e in page.items],
            "next_cursor": page.next_cursor}


async def entries(limit: int = MAX_PAGE, cursor: str | None = None) -> dict[str, Any]:
    """The next page of entries, by id. Two queries."""
    async with _session() as db:
        await _one_snapshot(db)
        page = await _page(db, await _require_vault(db), limit, cursor)
    return {"entries": [_entry_json(e) for e in page.items], "next_cursor": page.next_cursor}


def _meta_fields(data: dict[str, Any]) -> dict[str, Any]:
    iterations = data.get("iterations")
    if isinstance(iterations, bool) or not isinstance(iterations, int) or not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS:
        raise VaultError(f"iterations must be {MIN_ITERATIONS:,}-{MAX_ITERATIONS:,}")
    check = data.get("check") or {}
    return {"iterations": iterations, "salt": b64(data.get("salt"), name="salt", min_len=24, max_len=44),
            "check_iv": iv_of(check.get("iv")), "check_ct": b64(check.get("ct"), name="check", min_len=16, max_len=CHECK_CT_MAX)}


async def setup(data: dict[str, Any]) -> dict[str, Any]:
    fields = _meta_fields(data)
    async with _session() as db:
        if await db.get(VaultMeta, 1) is not None:
            raise VaultError("the vault already exists - unlock it, or reset it first", 409)
        db.add(VaultMeta(id=1, kdf="pbkdf2-sha256", **fields))
    return await snapshot()


async def _require_vault(db: AsyncSession) -> VaultMeta:
    meta = await db.get(VaultMeta, 1)
    if meta is None:
        raise VaultError("create the vault first", 409)
    return meta


async def _vault_of(db: AsyncSession, key_id: str, *, lock: bool = False) -> VaultMeta:
    """The vault, if ``key_id`` (the public salt) is the one in force. A tab or device that was still unlocked when the
    master password changed elsewhere would store ciphertext under the OLD key, which nobody could ever open again.
    The row stays locked until the write is committed, so a re-key cannot slip in between."""
    meta = await db.get(VaultMeta, 1, with_for_update=True if lock else {"read": True})
    if meta is None:
        raise VaultError("create the vault first", 409)
    if key_id != meta.salt:
        raise VaultError("the master password was changed in another tab or device - unlock the vault again", 412)
    return meta


async def add(items: list[dict[str, Any]], key_id: str) -> list[dict[str, Any]]:
    cleaned = [(iv_of(item.get("iv")), b64(item.get("ct"), name="ct", min_len=16)) for item in items]
    async with _session() as db:
        await _vault_of(db, key_id)
        count = (await db.execute(select(func.count(VaultEntry.id)))).scalar_one()
        if count + len(cleaned) > MAX_ENTRIES:
            raise VaultError(f"the vault holds at most {MAX_ENTRIES} entries", 413)
        rows = [VaultEntry(iv=iv, ct=ct) for iv, ct in cleaned]
        db.add_all(rows)
        await db.flush()
        return [_entry_json(row) for row in rows]


async def update(entry_id: int, item: dict[str, Any], key_id: str) -> dict[str, Any]:
    iv, ct = iv_of(item.get("iv")), b64(item.get("ct"), name="ct", min_len=16)
    async with _session() as db:
        await _vault_of(db, key_id)
        entry = await db.get(VaultEntry, entry_id)
        if entry is None:
            raise VaultError("entry not found", 404)
        entry.iv, entry.ct = iv, ct
        await db.flush()
        return _entry_json(entry)


async def remove(entry_id: int) -> None:
    async with _session() as db:
        result = await db.execute(delete(VaultEntry).where(VaultEntry.id == entry_id))
        if not result.rowcount:
            raise VaultError("entry not found", 404)


async def rekey(data: dict[str, Any], key_id: str) -> dict[str, Any]:
    """New master password: every entry re-encrypted in the browser, swapped in ONE transaction (all or nothing).
    Only the ids are read to check that none is missing; the new ciphertext is written in batches."""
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
    async with _session() as db:
        meta = await _vault_of(db, key_id, lock=True)  # one re-key at a time
        if set((await db.execute(select(VaultEntry.id))).scalars()) != set(cleaned):
            raise VaultError("re-encrypt every entry (the vault changed - reload and try again)", 409)
        now = datetime.now(UTC)
        rows = [{"id": entry_id, "iv": iv, "ct": ct, "updated_at": now} for entry_id, (iv, ct) in sorted(cleaned.items())]
        for start in range(0, len(rows), REKEY_BATCH):
            await db.execute(sql_update(VaultEntry), rows[start:start + REKEY_BATCH])
        for key, value in fields.items():
            setattr(meta, key, value)
        await db.flush()
        return {"configured": True, "meta": _meta_json(meta), "rekeyed": len(rows)}


async def reset() -> None:
    async with _session() as db:
        await db.execute(delete(VaultEntry))
        await db.execute(delete(VaultMeta))
