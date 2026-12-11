"""/settings: page sections, configuration overview without secrets, sessions, sign-out everywhere."""

from __future__ import annotations

import json

import httpx
import pytest

from tests.helpers import PASSWORD, USERNAME, login, meta, queries

pytestmark = pytest.mark.asyncio

SECRETS = ("mock-anthropic", "mock-openai", "mock-gemini", "test-secret-key-not-for-production", PASSWORD)


async def relogin(client: httpx.AsyncClient) -> None:
    """Restore the shared session-scoped client after a test signed every session out."""
    client.cookies.clear()
    page = await client.get("/login")
    resp = await client.post("/api/auth/login", json={"username": USERNAME, "password": PASSWORD},
                             headers={"X-CSRF-Token": meta(page.text, "csrf-token")})
    resp.raise_for_status()
    page = await client.get("/legal")
    client.headers["X-CSRF-Token"] = meta(page.text, "csrf-token")


async def test_page_has_every_section(client):
    resp = await client.get("/settings")
    assert resp.status_code == 200
    html = resp.text
    for tab in ("system", "apikeys", "models", "memory", "security", "about"):
        assert f'data-tab="{tab}"' in html and f'id="panel-{tab}"' in html
    for text in ("run self-test", "create API key", "neuronyx-agent", "neuronyx-auto", "qwen-coder",
                 "sign out everywhere", "https://github.com/DHURJATI-JS", "Dhurjati", "MIT", "Icons8", "three.js",
                 "Kokoro", "EmbeddingGemma", "ClamAV", "NO WARRANTY", ".env"):
        assert text in html, text
    assert 'data-page="settings"' in html
    assert "<script>" not in html, "no inline scripts (CSP)"


async def test_settings_page_requires_login(anon):
    resp = await anon.get("/settings")
    assert resp.status_code == 303 and resp.headers["location"].startswith("/login")
    assert (await anon.get("/api/settings/overview")).status_code == 401


async def test_overview_describes_config_without_secrets(client):
    resp = await client.get("/api/settings/overview")
    assert resp.status_code == 200
    data = resp.json()
    blob = json.dumps(data)
    for secret in SECRETS:
        assert secret not in blob, f"secret leaked: {secret}"
    assert data["routing"]["general"][0] == "gemma"
    assert data["routing"]["code"][0] == "qwen"
    names = {p["name"] for p in data["providers"]}
    assert names == {"gemma", "qwen", "claude", "openai", "gemini"}
    gemma = next(p for p in data["providers"] if p["name"] == "gemma")
    assert gemma["endpoint"].endswith("/gemma/v1") and gemma["local"] is True
    assert data["embeddings"]["dim"] == 768
    assert data["author"]["github"] == "https://github.com/DHURJATI-JS"
    assert data["mail"]["smtp"] is True
    assert queries(resp) == 0


async def test_sessions_list_marks_current_and_hides_tokens(client):
    resp = await client.get("/api/settings/sessions")
    data = resp.json()
    assert data["count"] >= 1
    current = [s for s in data["sessions"] if s["current"]]
    assert len(current) == 1
    entry = current[0]
    assert len(entry["id"]) == 12 and entry["ip"] and entry["created_at"] and entry["last_seen"]
    blob = json.dumps(data)
    assert client.headers["X-CSRF-Token"] not in blob, "CSRF tokens must never be listed"
    assert client.cookies.get("nyx_sid") not in blob
    assert queries(resp) == 0


async def test_revoke_another_session(client, app_url):
    other = await login(app_url)
    try:
        assert (await other.get("/api/todos")).status_code == 200
        sessions = (await client.get("/api/settings/sessions")).json()["sessions"]
        before = {s["id"] for s in sessions}
        mine = next(s["id"] for s in sessions if s["current"])
        other_sessions = (await other.get("/api/settings/sessions")).json()["sessions"]
        other_id = next(s["id"] for s in other_sessions if s["current"])
        assert other_id in before and other_id != mine
        resp = await client.delete(f"/api/settings/sessions/{other_id}")
        assert resp.json() == {"ok": True, "signed_out_current": False}
        assert (await other.get("/api/todos")).status_code == 401
        assert (await client.get("/api/todos")).status_code == 200
        assert (await client.delete("/api/settings/sessions/zzzz")).status_code == 400
        assert (await client.delete("/api/settings/sessions/0123456789ab")).status_code == 404
    finally:
        await other.aclose()


async def test_revoke_requires_csrf(client, app_url):
    async with httpx.AsyncClient(base_url=app_url, cookies=client.cookies) as raw:
        assert (await raw.delete("/api/settings/sessions/0123456789ab")).status_code == 403


async def test_sign_out_everywhere(client, app_url):
    other = await login(app_url)
    try:
        resp = await client.post("/api/auth/logout-all")
        assert resp.status_code == 200 and resp.json()["sessions_closed"] >= 2
        assert (await other.get("/api/todos")).status_code == 401
        assert (await client.get("/api/todos")).status_code == 401
    finally:
        await other.aclose()
        await relogin(client)
    assert (await client.get("/api/settings/sessions")).status_code == 200


def _chromium_ready() -> bool:
    import os
    from pathlib import Path

    base = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    return base.exists() and any(child.name.startswith("chromium") for child in base.iterdir())


@pytest.mark.e2e
@pytest.mark.skipif(not _chromium_ready(), reason="playwright chromium not installed")
async def test_settings_in_a_real_browser(client, app_url):
    from tests.test_terminal import open_page

    pw, browser, page, problems = await open_page(client, app_url, "/settings")
    try:
        await page.locator("#sys-units").get_by_text("gemma.service").wait_for(timeout=15000)
        await page.locator("#selftest-form button[type=submit]").click()
        await page.locator("#selftest-summary").get_by_text("speed-up", exact=False).wait_for(timeout=20000)
        await page.locator("[data-tab=apikeys]").click()
        assert await page.locator("#panel-apikeys").is_visible()
        assert "/v1" in await page.locator("#api-base").inner_text()
        await page.locator("#api-snippets pre").first.wait_for()
        await page.locator("#key-form input[name=name]").fill("browser key")
        await page.locator("#key-form button[type=submit]").click()
        reveal = page.locator("#key-reveal code")
        await reveal.wait_for()
        assert (await reveal.inner_text()).startswith("nyx_")
        await page.locator("#key-rows").get_by_text("browser key").wait_for()
        await page.locator("[data-tab=models]").click()
        await page.locator("#model-rows").get_by_text("Gemma (LAN gateway)").wait_for()
        await page.locator("#model-extras").get_by_text("embeddings").wait_for()
        await page.locator("[data-tab=memory]").click()
        await page.locator("#mem-stats").get_by_text("messages", exact=False).wait_for()
        await page.locator("[data-tab=security]").click()
        await page.locator("#session-rows").get_by_text("this browser").wait_for()
        await page.locator("[data-tab=about]").click()
        assert await page.get_by_role("link", name="https://github.com/DHURJATI-JS").is_visible()
        assert page.url.endswith("#about")
        assert not problems, problems
    finally:
        await browser.close()
        await pw.stop()
