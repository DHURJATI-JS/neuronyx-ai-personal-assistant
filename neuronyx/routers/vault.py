"""Password vault API: ciphertext in, ciphertext out (see services/vault.py). CSRF + login like every API."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from ..core.paging import MAX_PAGE, PageCursor, PageLimit
from ..security.auth import api_user
from ..security.ratelimit import hit
from ..services import vault

router = APIRouter()
RESET_PHRASE = "DELETE ALL PASSWORDS"


async def _writes() -> None:
    limit = await hit("vault-write", limit=120, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "too many vault changes at once", headers={"Retry-After": str(limit.reset_in)})


def _http(exc: vault.VaultError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


# which key a write was encrypted with: the salt of the vault as it was when this browser unlocked it
VaultKey = Annotated[str, Header(alias="X-Vault-Key", max_length=64)]


class Sealed(BaseModel):
    iv: str = Field(max_length=32)
    ct: str = Field(max_length=vault.MAX_ENTRY_CT)


class SealedWithId(Sealed):
    id: int


class Check(BaseModel):
    iv: str = Field(max_length=32)
    ct: str = Field(max_length=vault.CHECK_CT_MAX)


class SetupIn(BaseModel):
    iterations: int
    salt: str = Field(max_length=64)
    check: Check


class BatchIn(BaseModel):
    entries: list[Sealed] = Field(min_length=1, max_length=2000)


class RekeyIn(SetupIn):
    entries: list[SealedWithId] = Field(max_length=vault.MAX_ENTRIES)


class ResetIn(BaseModel):
    confirm: str = Field(max_length=40)


@router.get("/api/vault")
async def get_vault(limit: PageLimit = MAX_PAGE, session=Depends(api_user)):
    """The settings and the first page of entries; the other pages come from /api/vault/entries."""
    return await vault.snapshot(limit)


@router.get("/api/vault/entries")
async def get_entries(limit: PageLimit = MAX_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    try:
        return await vault.entries(limit, cursor)
    except vault.VaultError as exc:
        raise _http(exc) from exc


@router.post("/api/vault/setup")
async def setup(body: SetupIn, session=Depends(api_user)):
    await _writes()
    try:
        return await vault.setup(body.model_dump())
    except vault.VaultError as exc:
        raise _http(exc) from exc


@router.post("/api/vault/entries")
async def add(body: Sealed, key_id: VaultKey, session=Depends(api_user)):
    await _writes()
    try:
        return (await vault.add([body.model_dump()], key_id))[0]
    except vault.VaultError as exc:
        raise _http(exc) from exc


@router.post("/api/vault/entries/batch")
async def add_many(body: BatchIn, key_id: VaultKey, session=Depends(api_user)):
    await _writes()
    try:
        return {"entries": await vault.add([item.model_dump() for item in body.entries], key_id)}
    except vault.VaultError as exc:
        raise _http(exc) from exc


@router.put("/api/vault/entries/{entry_id}")
async def update(entry_id: int, body: Sealed, key_id: VaultKey, session=Depends(api_user)):
    await _writes()
    try:
        return await vault.update(entry_id, body.model_dump(), key_id)
    except vault.VaultError as exc:
        raise _http(exc) from exc


@router.delete("/api/vault/entries/{entry_id}")
async def remove(entry_id: int, session=Depends(api_user)):
    await _writes()
    try:
        await vault.remove(entry_id)
    except vault.VaultError as exc:
        raise _http(exc) from exc
    return {"ok": True}


@router.post("/api/vault/rekey")
async def rekey(body: RekeyIn, key_id: VaultKey, session=Depends(api_user)):
    await _writes()
    try:
        return await vault.rekey(body.model_dump(), key_id)
    except vault.VaultError as exc:
        raise _http(exc) from exc


@router.post("/api/vault/reset")
async def reset(body: ResetIn, session=Depends(api_user)) -> dict[str, Any]:
    if body.confirm != RESET_PHRASE:
        raise HTTPException(400, f'type "{RESET_PHRASE}" to confirm - this cannot be undone')
    await vault.reset()
    return {"ok": True}
