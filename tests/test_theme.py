"""Light mode: the dark | light | system theme is stored server-side, rendered into <html data-theme> (no
flash, no inline script, CSP untouched) and switched live in the browser.

Refresh the README screenshots with:  NYX_CAPTURE_LIGHT=1 uv run pytest tests/test_theme.py -k capture
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import httpx
import pytest

from tests.helpers import follow_job

pytestmark = pytest.mark.asyncio
ROOT = Path(__file__).resolve().parent.parent
MEDIA = ROOT / "docs" / "media"
DARK_BG = "rgb(10, 14, 19)"
LIGHT_BG = "rgb(238, 241, 244)"


async def set_theme(client: httpx.AsyncClient, theme: str) -> httpx.Response:
    return await client.put("/api/settings/theme", json={"theme": theme})


@pytest.fixture
async def restore_dark(client):
    """The client is session-wide: never leave a light theme behind for other test files."""
    await set_theme(client, "dark")
    yield
    await set_theme(client, "dark")


def html_theme(html: str) -> str:
    start = html.find("<html")
    tag = html[start:html.find(">", start)]
    marker = 'data-theme="'
    at = tag.find(marker)
    if at < 0:
        return ""
    at += len(marker)
    return tag[at:tag.find('"', at)]


def tag_with_id(html: str, element_id: str) -> str:
    at = html.find(f'id="{element_id}"')
    start = html.rfind("<", 0, at)
    return html[start:html.find("</button>", at)]


# ----------------------------------------------------------------------- API + rendering
async def test_default_theme_is_dark(client, restore_dark):
    data = (await client.get("/api/settings/theme")).json()
    assert data == {"theme": "dark", "options": ["dark", "light", "system"]}
    page = await client.get("/settings")
    assert html_theme(page.text) == "dark"
    assert '<meta name="color-scheme" content="dark">' in page.text
    assert '<meta name="theme-color" content="#06080c">' in page.text
    assert 'aria-label="Theme: dark (switch)"' in page.text


async def test_light_theme_persists_and_paints_first_time(client, anon, restore_dark):
    resp = await set_theme(client, "light")
    assert resp.status_code == 200 and resp.json()["theme"] == "light"
    cookie = resp.headers.get("set-cookie", "")
    assert "nyx_theme=light" in cookie and "HttpOnly" in cookie and "samesite=lax" in cookie.lower() and "Path=/" in cookie
    assert (await client.get("/api/settings/theme")).json()["theme"] == "light"
    for path in ("/", "/settings", "/chat", "/files", "/office/word"):
        page = await client.get(path)
        assert page.status_code == 200, path
        assert html_theme(page.text) == "light", path
        assert '<meta name="color-scheme" content="light">' in page.text
        assert '<meta name="theme-color" content="#ffffff">' in page.text
    # a browser without the cookie (the login page on a new device) still gets the saved theme
    assert html_theme((await anon.get("/login")).text) == "light"
    # the settings radio is pre-selected by the server too
    settings = (await client.get("/settings")).text
    assert 'value="light" checked' in settings and 'value="dark" checked' not in settings


async def test_system_theme_lets_the_os_decide(client, restore_dark):
    assert (await set_theme(client, "system")).status_code == 200
    page = await client.get("/settings")
    assert html_theme(page.text) == "system"
    assert '<meta name="color-scheme" content="light dark">' in page.text
    assert page.text.count('name="theme-color"') == 2
    assert 'media="(prefers-color-scheme: light)" content="#ffffff"' in page.text
    assert 'media="(prefers-color-scheme: dark)" content="#06080c"' in page.text


async def test_immersive_page_stays_dark(client, restore_dark):
    await set_theme(client, "light")
    page = (await client.get("/immersive")).text
    assert html_theme(page) == "light"
    main = page[page.find('<main id="app-main"'):]
    main = main[:main.find(">")]
    assert 'data-page="immersive"' in main and 'data-theme="dark"' in main
    other = (await client.get("/live")).text
    other_main = other[other.find('<main id="app-main"'):]
    assert 'data-theme="dark"' not in other_main[:other_main.find(">")]


async def test_theme_is_stored_in_postgres(client, db, redis, restore_dark):
    from neuronyx.redisx import key
    from neuronyx.services import settings_store

    await set_theme(client, "light")
    raw = await db.fetchval("SELECT value FROM settings WHERE key = 'ui_theme'")
    value = raw if isinstance(raw, dict) else json.loads(raw)
    assert value == {"v": "light"}
    # forget both caches (Redis + in-process): the value has to come back from PostgreSQL
    await redis.delete(key("setting", "ui_theme"))
    settings_store._THEME["value"] = "dark"
    assert (await client.get("/api/settings/theme")).json()["theme"] == "light"
    assert settings_store.cached_theme() == "light"


async def test_invalid_theme_values_are_rejected(client, app_url, restore_dark):
    for bad in ({"theme": "neon"}, {"theme": ""}, {"theme": None}, {}, {"theme": "LIGHT"}, {"theme": ["light"]}):
        resp = await client.put("/api/settings/theme", json=bad)
        assert resp.status_code == 422, (bad, resp.status_code)
    assert (await client.get("/api/settings/theme")).json()["theme"] == "dark"
    # a tampered cookie is ignored and never reflected into the page
    evil = 'x"onmouseover=alert(1)'
    async with httpx.AsyncClient(base_url=app_url, cookies={"nyx_sid": client.cookies.get("nyx_sid"), "nyx_theme": evil}) as raw:
        page = await raw.get("/settings")
    assert page.status_code == 200
    assert html_theme(page.text) == "dark"
    assert "onmouseover" not in page.text


async def test_theme_api_requires_login_and_csrf(client, anon, app_url, restore_dark):
    assert (await anon.get("/api/settings/theme")).status_code == 401
    assert (await anon.put("/api/settings/theme", json={"theme": "light"})).status_code in (401, 403)
    async with httpx.AsyncClient(base_url=app_url, cookies={"nyx_sid": client.cookies.get("nyx_sid")}) as raw:
        assert (await raw.put("/api/settings/theme", json={"theme": "light"})).status_code == 403
    assert (await client.get("/api/settings/theme")).json()["theme"] == "dark"


async def test_csp_and_trusted_types_are_unchanged(client, restore_dark):
    for theme in ("dark", "light", "system"):
        await set_theme(client, theme)
        page = await client.get("/settings")
        csp = page.headers["content-security-policy"]
        assert "require-trusted-types-for 'script'" in csp
        assert "'unsafe-inline'" not in csp and "'unsafe-eval'" not in csp
        assert page.headers.get("x-content-type-options") == "nosniff"
        # applying the theme needs no inline script: every <script> is the nonce'd module bundle
        chunks = page.text.split("<script")[1:]
        assert chunks, "expected the app module"
        for chunk in chunks:
            head = chunk[:chunk.find(">")]
            assert "nonce=" in head and "src=" in head, head
        assert "style=" not in tag_with_id(page.text, "nyx-theme")


async def test_built_css_contains_the_light_palette():
    manifest = json.loads((ROOT / "neuronyx/static/dist/manifest.json").read_text(encoding="utf-8"))
    css = (ROOT / "neuronyx/static/dist" / manifest["build"] / "css/app.css").read_text(encoding="utf-8")
    assert ":root[data-theme=light]{color-scheme:light;--color-void:#fff;--color-base:#eef1f4" in css
    assert "@media (prefers-color-scheme:light){:root[data-theme=system]" in css
    assert "[data-theme=dark]:not(:root){color-scheme:dark" in css
    assert "&[data-theme" not in css  # the minifier flattened the nested variant rules


# ----------------------------------------------------------------------- browser
def _chromium_ready() -> bool:
    base = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
    return base.exists() and any(child.name.startswith("chromium") for child in base.iterdir())


async def _bg(page, selector="body"):
    return await page.evaluate("(sel) => getComputedStyle(document.querySelector(sel)).backgroundColor", selector)


@pytest.mark.e2e
@pytest.mark.skipif(not _chromium_ready(), reason="playwright chromium not installed")
async def test_theme_switches_live_in_the_browser(client, app_url, restore_dark):
    from tests.test_terminal import open_page

    pw, browser, page, problems = await open_page(client, app_url, "/settings#appearance")
    try:
        await page.locator("#panel-appearance").wait_for()
        assert await page.evaluate("document.documentElement.dataset.theme") == "dark"
        assert await _bg(page) == DARK_BG

        # top-bar switch: dark -> light, instantly, and saved
        async with page.expect_response(lambda r: r.url.endswith("/api/settings/theme") and r.request.method == "PUT") as saved:
            await page.locator("#nyx-theme").click()
        assert (await saved.value).status == 200
        await page.wait_for_function("document.documentElement.dataset.theme === 'light'")
        await page.wait_for_function(f"getComputedStyle(document.body).backgroundColor === '{LIGHT_BG}'")
        assert await page.locator('#theme-options input[value="light"]').is_checked()
        assert await page.evaluate("document.querySelector('meta[name=color-scheme]').content") == "light"
        icon_filter = await page.evaluate("getComputedStyle(document.querySelector('img[src*=\"/c9d1d9/\"], img[src*=\"/8b98a8/\"]')).filter")
        assert icon_filter.startswith("brightness"), icon_filter
        # charts and other drawings read the theme variables
        assert (await page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--color-arch').trim()")) == "#0f74ad"

        # reload: the server paints light straight away (no flash, nothing waits for JavaScript)
        resp = await page.reload()
        assert 'data-theme="light"' in (await resp.text())[:400]
        assert await _bg(page) == LIGHT_BG

        # settings card: system follows the OS setting
        await page.locator('[data-theme-option="system"]').click()
        await page.wait_for_function("document.documentElement.dataset.theme === 'system'")
        await page.emulate_media(color_scheme="dark")
        await page.wait_for_function(f"getComputedStyle(document.body).backgroundColor === '{DARK_BG}'")
        await page.emulate_media(color_scheme="light")
        await page.wait_for_function(f"getComputedStyle(document.body).backgroundColor === '{LIGHT_BG}'")
        assert (await client.get("/api/settings/theme")).json()["theme"] == "system"

        # keyboard: "t t" cycles system -> dark
        await page.locator("#nyx-window-title").click()
        await page.keyboard.press("t")
        await page.keyboard.press("t")
        await page.wait_for_function("document.documentElement.dataset.theme === 'dark'")
        assert await _bg(page) == DARK_BG

        # typing a "t t" into a text field must not switch the theme
        await page.locator("#nyx-theme").click()  # -> light
        await page.wait_for_function("document.documentElement.dataset.theme === 'light'")
        await page.locator("[data-tab=apikeys]").click()
        await page.locator("#key-form input[name=name]").fill("")
        await page.locator("#key-form input[name=name]").type("tt")
        assert await page.evaluate("document.documentElement.dataset.theme") == "light"

        # a [data-theme=dark] region (the VR page) stays dark on a light page
        dark_bg = await page.evaluate(
            "() => { const box = document.createElement('div'); box.dataset.theme = 'dark';"
            " const inner = document.createElement('div'); inner.className = 'bg-void'; box.append(inner);"
            " document.body.append(box); const bg = getComputedStyle(inner).backgroundColor; box.remove(); return bg; }")
        assert dark_bg == "rgb(6, 8, 12)"
        assert not problems, problems
    finally:
        await browser.close()
        await pw.stop()


# ----------------------------------------------------------------------- README media
@pytest.mark.e2e
@pytest.mark.skipif(not os.environ.get("NYX_CAPTURE_LIGHT"), reason="set NYX_CAPTURE_LIGHT=1 to refresh docs/media/light-*.png")
@pytest.mark.skipif(not _chromium_ready(), reason="playwright chromium not installed")
async def test_capture_light_screenshots(client, app_url, restore_dark):
    from playwright.async_api import async_playwright

    for title, priority in (("Book the Lisbon trip", 1), ("Send the Q1 budget to Sam", 2), ("Water the plants", 3)):
        await client.post("/api/todos", json={"title": title, "priority": priority})
    await client.post("/api/notes", json={"title": "Ideas", "body": "Light mode is live: paper terminal palette.", "pinned": True})
    first = (await client.post("/api/chat/send", json={"text": "Plan a relaxed 3-day trip to Lisbon on a budget"})).json()
    await follow_job(client, first["job_id"])
    sent = (await client.post("/api/chat/send", json={"text": "Now write a python function that checks if a string is a palindrome",
                                                       "conversation_id": first.get("conversation_id")})).json()
    await follow_job(client, sent["job_id"])
    chat_path = f"/chat/{first['conversation_id']}" if first.get("conversation_id") else "/chat"
    await client.post("/api/files/upload", params={"folder": ""},
                      files={"files": ("lisbon-notes.md", b"# Lisbon\n\n- Alfama walk\n- Pasteis de nata\n", "text/markdown")})
    await client.post("/api/files/upload", params={"folder": ""},
                      files={"files": ("budget.csv", b"item,cost\nflights,180\nhotel,240\nfood,120\n", "text/csv")})
    doc = (await client.post("/api/office/new", json={"kind": "docx", "filename": "Lisbon trip plan"})).json()
    file_id = doc["file"]["id"]
    await client.post(f"/api/office/files/{file_id}/markdown", json={"markdown": (
        "# Lisbon trip plan\n\nA relaxed three-day itinerary.\n\n## Day 1\n\n- Alfama and the castle\n- Sunset at a miradouro\n\n"
        "## Budget\n\n| item | cost |\n| --- | --- |\n| flights | 180 |\n| hotel | 240 |\n")})
    await set_theme(client, "light")

    MEDIA.mkdir(parents=True, exist_ok=True)
    pw = await async_playwright().start()
    browser = await pw.chromium.launch()
    try:
        context = await browser.new_context(base_url=app_url, viewport={"width": 1440, "height": 900}, device_scale_factor=1)
        await context.add_cookies([{"name": "nyx_sid", "value": client.cookies.get("nyx_sid"), "url": app_url}])
        page = await context.new_page()
        shots = [("dashboard", "/"), ("chat", chat_path), ("files", "/files"), ("settings", "/settings#appearance"),
                 ("word", f"/office/word/{file_id}"), ("tasks", "/tasks"), ("terminal", "/terminal"), ("live", "/live")]
        for name, path in shots:
            await page.goto(path)
            await page.wait_for_load_state("networkidle")
            await page.wait_for_timeout(1200)
            assert await page.evaluate("document.documentElement.dataset.theme") == "light"
            await page.screenshot(path=str(MEDIA / f"light-{name}.png"))
    finally:
        await browser.close()
        await pw.stop()
