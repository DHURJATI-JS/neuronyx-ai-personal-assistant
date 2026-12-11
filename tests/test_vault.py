"""Password vault API: ciphertext only, validated shapes, one vault, all-or-nothing re-keying, typed reset, and a
policy check that nothing but the vault module itself can touch the vault tables (the AI never can)."""

from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest

from tests.helpers import queries

ROOT = Path(__file__).resolve().parent.parent


def b64(n: int) -> str:
    return base64.b64encode(os.urandom(n)).decode()


def sealed(size: int = 64) -> dict:
    return {"iv": b64(12), "ct": b64(size)}


def setup_body(**extra) -> dict:
    return {"iterations": 600_000, "salt": b64(16), "check": sealed(48), **extra}


@pytest.fixture(autouse=True)
async def _clean_vault(db, redis):
    await db.execute("DELETE FROM vault_entries")
    await db.execute("DELETE FROM vault_meta")
    async for name in redis.scan_iter(match="nyx:rl:vault*"):
        await redis.delete(name)
    yield


async def test_setup_once_with_validated_settings(client):
    assert (await client.get("/api/vault")).json() == {"configured": False, "meta": None, "entries": []}
    assert (await client.post("/api/vault/setup", json=setup_body(iterations=1000))).status_code == 400
    assert (await client.post("/api/vault/setup", json={**setup_body(), "salt": "not base64!"})).status_code == 400
    assert (await client.post("/api/vault/setup", json={**setup_body(), "check": {"iv": b64(16), "ct": b64(48)}})).status_code == 400  # iv must be 12 bytes
    ok = await client.post("/api/vault/setup", json=setup_body())
    assert ok.status_code == 200 and ok.json()["configured"] and ok.json()["meta"]["kdf"] == "pbkdf2-sha256"
    assert (await client.post("/api/vault/setup", json=setup_body())).status_code == 409


async def test_entries_are_opaque_ciphertext(client):
    assert (await client.post("/api/vault/entries", json=sealed())).status_code == 409  # no vault yet
    await client.post("/api/vault/setup", json=setup_body())
    one = (await client.post("/api/vault/entries", json=sealed())).json()
    many = (await client.post("/api/vault/entries/batch", json={"entries": [sealed() for _ in range(5)]})).json()["entries"]
    assert len(many) == 5
    replaced = sealed(80)
    assert (await client.put(f"/api/vault/entries/{one['id']}", json=replaced)).json()["ct"] == replaced["ct"]
    assert (await client.post("/api/vault/entries", json={"iv": b64(12), "ct": "plain text password"})).status_code == 400
    assert (await client.post("/api/vault/entries", json={"iv": "short", "ct": b64(40)})).status_code == 400
    assert (await client.delete(f"/api/vault/entries/{one['id']}")).status_code == 200
    assert (await client.delete(f"/api/vault/entries/{one['id']}")).status_code == 404
    listing = await client.get("/api/vault")
    assert len(listing.json()["entries"]) == 5 and queries(listing) <= 3


async def test_rekey_is_all_or_nothing(client, db):
    await client.post("/api/vault/setup", json=setup_body())
    rows = (await client.post("/api/vault/entries/batch", json={"entries": [sealed(), sealed()]})).json()["entries"]
    before = await db.fetch("SELECT id, ct FROM vault_entries ORDER BY id")
    partial = {**setup_body(), "entries": [{"id": rows[0]["id"], **sealed()}]}  # one entry missing
    assert (await client.post("/api/vault/rekey", json=partial)).status_code == 409
    assert await db.fetch("SELECT id, ct FROM vault_entries ORDER BY id") == before
    full = {**setup_body(), "entries": [{"id": r["id"], **sealed(70)} for r in rows]}
    resp = await client.post("/api/vault/rekey", json=full)
    assert resp.status_code == 200
    assert [e["ct"] for e in resp.json()["entries"]] == [e["ct"] for e in full["entries"]]
    assert resp.json()["meta"]["salt"] == full["salt"]


async def test_reset_needs_the_typed_phrase(client):
    await client.post("/api/vault/setup", json=setup_body())
    await client.post("/api/vault/entries", json=sealed())
    assert (await client.post("/api/vault/reset", json={"confirm": "yes"})).status_code == 400
    assert (await client.get("/api/vault")).json()["configured"]
    assert (await client.post("/api/vault/reset", json={"confirm": "DELETE ALL PASSWORDS"})).status_code == 200
    assert (await client.get("/api/vault")).json() == {"configured": False, "meta": None, "entries": []}


async def test_vault_needs_login_and_csrf(anon, client):
    assert (await anon.get("/api/vault")).status_code == 401
    token = client.headers.pop("X-CSRF-Token")
    try:
        assert (await client.post("/api/vault/setup", json=setup_body())).status_code == 403
    finally:
        client.headers["X-CSRF-Token"] = token


def test_only_the_vault_module_can_touch_the_vault():
    allowed = {"models.py", "vault.py"}
    offenders = []
    for path in (ROOT / "neuronyx").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if ("VaultEntry" in text or "VaultMeta" in text or "vault_entries" in text) and path.name not in allowed:
            offenders.append(str(path.relative_to(ROOT)))
        if path.name != "vault.py" and ("from ..services import vault" in text or "services.vault" in text) and "routers" not in path.parts:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, offenders
