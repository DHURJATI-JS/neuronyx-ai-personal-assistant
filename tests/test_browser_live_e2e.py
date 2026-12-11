"""Browser E2E for the LIVE engine (headless Chromium on the server, streamed into the page): browsing by mouse and
keyboard, reader view one click away, popups and dialogs, the ad-blocker shield, website dark mode, the element picker,
screenshots into the editor, translation, read aloud, picture in picture across the app, and the password manager.
Fails on any console error or CSP / Trusted Types violation."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
import pytest

from neuronyx.services import browser

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "browser"))
IGNORED = ("img.icons8.com", "favicon")
MASTER = "correct horse battery staple 42"


@pytest.fixture(scope="module")
async def chromium():
    playwright_api = pytest.importorskip("playwright.async_api")
    pw = await playwright_api.async_playwright().start()
    try:
        instance = await pw.chromium.launch()
    except Exception as exc:
        await pw.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    yield instance
    await instance.close()
    await pw.stop()


@pytest.fixture(autouse=True)
async def _fresh(redis, db, client, mock_url, monkeypatch):
    for pattern in ("nyx:rl:browser*", "nyx:web:*", "nyx:websearch:*", "nyx:setting:browser*", "nyx:translate:*", "nyx:tts*"):
        async for name in redis.scan_iter(match=pattern):
            await redis.delete(name)
    for table in ("browser_visits", "browser_bookmarks", "browser_downloads", "browser_reading_list", "browser_sites", "browser_components"):
        await db.execute(f"DELETE FROM {table}")
    await db.execute("DELETE FROM settings WHERE key IN ('browser', 'browser.filters')")
    await client.patch("/api/browser/prefs", json={})
    async with httpx.AsyncClient() as http:
        await http.post(f"{mock_url}/live/seen/reset")
    real = browser.resolve

    async def resolve(host, port):  # public-looking names for the mock universe
        if host.endswith(("mock.test", "doubleclick.net")):
            return ["127.0.0.1"]
        return await real(host, port)

    monkeypatch.setattr(browser, "resolve", resolve)
    yield
    engine_tabs = list(__import__("neuronyx.services.browser_engine", fromlist=["ENGINE"]).ENGINE.tabs)
    for tab in engine_tabs:  # leave no live tab behind for the next test
        from neuronyx.services.browser_engine import ENGINE

        if ENGINE.loop is not None:
            asyncio.run_coroutine_threadsafe(ENGINE.close(tab), ENGINE.loop)
    await asyncio.sleep(0.3)


@pytest.fixture(scope="session")
def mock_url() -> str:
    from tests.conftest import MOCK

    return MOCK


def on(host: str, path: str) -> str:
    from tests.conftest import MOCK_PORT

    return f"http://{host}:{MOCK_PORT}{path}"


async def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


async def open_app(chromium, client, app_url, **context):
    ctx = await chromium.new_context(viewport={"width": 1500, "height": 940}, color_scheme="dark", **context)
    await ctx.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await ctx.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    await page.goto(f"{app_url}/browser")
    await page.wait_for_selector(".nyx-web-home")
    return ctx, page, problems


async def engine_tab(page) -> str:
    """The active built-in tab's live engine id (from what the page keeps in localStorage)."""
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        saved = await page.evaluate("JSON.parse(localStorage.getItem('nyx:browser:tabs') || 'null')")
        if saved and saved["tabs"]:
            tab = saved["tabs"][saved["active"]]
            if tab.get("engine"):
                return tab["engine"]
        await asyncio.sleep(0.2)
    raise AssertionError("no live tab")


async def frames(page) -> int:
    return int(await page.locator("#web-live").get_attribute("data-frames") or 0)


async def go(page, url: str, title: str):
    from playwright.async_api import expect

    await page.fill("#web-address", url)
    await page.keyboard.press("Enter")
    await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text(title, timeout=40000)
    await expect(page.locator("#web-live")).to_be_visible()


async def click_on(page, client, selector: str):
    """Click a page element through the live canvas (its position comes from the page helper)."""
    tab = await engine_tab(page)
    box = (await client.post(f"/api/browser/engine/tabs/{tab}/helper/box", json={"args": [selector]})).json()["result"]
    canvas = await page.locator("#web-live-canvas").bounding_box()
    await page.mouse.click(canvas["x"] + box["x"] + min(box["w"] / 2, 30), canvas["y"] + box["y"] + box["h"] / 2)


async def wait_for(fetch, ok, timeout: float = 20.0, what: str = "value"):
    deadline = time.monotonic() + timeout
    value = await fetch()
    while not ok(value):
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}: {value!r}")
        await asyncio.sleep(0.25)
        value = await fetch()
    return value


async def test_live_browsing_by_mouse_and_keyboard(chromium, client, app_url, mock_url):
    from playwright.async_api import expect

    ctx, page, problems = await open_app(chromium, client, app_url)
    try:
        await go(page, f"{mock_url}/live/page", "Live test page")
        await wait_for(lambda: frames(page), lambda n: n > 0, what="screencast frames")
        await expect(page.locator("#web-address")).to_have_value(f"{mock_url}/live/page")
        await expect(page.locator("#web-lock")).to_have_text("http")
        await shot(page, "live")
        await click_on(page, client, "#next")  # a click on the canvas follows the link in the real page
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Second live page", timeout=20000)
        await page.click("#web-back")
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Live test page", timeout=20000)

        await click_on(page, client, "#pop")  # window.open -> a new tab in our strip
        await expect(page.locator(".nyx-web-tab")).to_have_count(2, timeout=20000)
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Second live page", timeout=20000)
        await page.locator(".nyx-web-tab").first.click()
        await click_on(page, client, "#alert")  # the page's confirm() is our dialog
        await expect(page.locator(".nyx-modal")).to_contain_text("Delete everything?", timeout=20000)
        await page.locator(".nyx-modal").get_by_role("button", name="ok").click()

        await page.keyboard.press("Shift+M")  # reader view of the rendered page, one key away
        await expect(page.locator("#web-scroll .nyx-web-title")).to_have_text("Live test page", timeout=20000)
        await expect(page.locator("#web-view")).to_contain_text("true")  # the page's own JavaScript answer is in it
        await page.keyboard.press("Shift+M")
        await expect(page.locator("#web-live")).to_be_visible()

        await go(page, f"{mock_url}/live/login", "Mock sign in")
        await click_on(page, client, "#user")
        await page.keyboard.type("grace@example.org")
        await click_on(page, client, "#pass")
        await page.keyboard.type("Ünïcode-Pass 7")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Signed in", timeout=20000)
        async with httpx.AsyncClient() as http:
            seen = (await http.get(f"{mock_url}/live/seen")).json()["seen"]
        assert seen[-1]["user"] == "grace@example.org" and seen[-1]["pass"] == "Ünïcode-Pass 7"

        await page.click("#web-address")
        await page.keyboard.press("Escape")
        await page.keyboard.press("?")
        await page.wait_for_selector(".nyx-keys-sheet")
        sheet = (await page.inner_text(".nyx-keys-sheet")).lower()
        for words in ("reader view / live page", "ad and tracker blocker", "website dark mode", "element picker", "screenshot of this page",
                      "picture in picture", "translate this page", "read aloud", "fill a saved password", "password manager"):
            assert words in sheet, words
        await page.keyboard.press("Escape")
        assert not problems, problems
    finally:
        await ctx.close()


async def test_shield_dark_mode_picker_and_screenshot(chromium, client, app_url, mock_url):
    from playwright.async_api import expect

    ctx, page, problems = await open_app(chromium, client, app_url)
    try:
        await go(page, on("news.mock.test", "/live/ads"), "Page with ads")
        await expect(page.locator("#web-shield-count")).to_be_visible(timeout=20000)
        assert int(await page.inner_text("#web-shield-count")) >= 3
        await page.keyboard.press("Shift+P")
        await expect(page.locator("#web-blocked-hosts")).to_contain_text("ad.doubleclick.net")
        await shot(page, "shield")
        await page.locator("#web-adblock-site").check()  # allow ads on mock.test -> the tab reloads
        await expect(page.locator(".nyx-toast", has_text="ads allowed on mock.test")).to_be_visible()
        assert (await client.get("/api/browser/sites/news.mock.test")).json()["allow_ads"]

        mode = await page.locator("#web-dark").get_attribute("data-mode")
        await page.click("#web-dark")
        await expect(page.locator("#web-dark")).not_to_have_attribute("data-mode", mode)
        await expect(page.locator(".nyx-toast", has_text="website dark mode")).to_be_visible()
        await page.click("#web-dark", button="right")  # one click to keep this site light
        await page.locator("#web-dark-pop [data-dark=light]").click()
        await expect(page.locator(".nyx-toast", has_text="mock.test: always light")).to_be_visible()
        assert (await client.get("/api/browser/sites/news.mock.test")).json()["dark"] == "light"
        await page.click("#web-settings")  # browser settings: the search engine
        await page.select_option("#web-set-search", "bing")
        await expect(page.locator("#web-set-template")).to_be_hidden()
        await page.select_option("#web-set-dark", "force")
        await page.keyboard.press("Escape")
        prefs = await wait_for(lambda: client.get("/api/browser/prefs"), lambda r: r.json()["dark_mode"] == "force", what="the saved settings")
        assert prefs.json()["search_engine"] == "bing"

        await go(page, on("pickers.mock.test", "/live/picker"), "Picker page")
        tab = await engine_tab(page)
        await page.keyboard.press("Shift+Z")
        await expect(page.locator("#web-picker")).to_be_visible()
        strip = (await client.post(f"/api/browser/engine/tabs/{tab}/helper/box", json={"args": ["#strip"]})).json()["result"]
        canvas = await page.locator("#web-live-canvas").bounding_box()
        x, y = canvas["x"] + strip["x"] + 40, canvas["y"] + strip["y"] + 20
        await page.mouse.move(x, y)
        await expect(page.locator("#web-pick-selector")).to_have_value("#strip", timeout=10000)
        await page.mouse.click(x, y)
        await expect(page.locator("#web-pick-count")).to_have_text("1 element(s) on this page")
        await shot(page, "picker")
        await page.click("#web-pick-hide")
        await expect(page.locator(".nyx-toast", has_text="hidden on every page of this site")).to_be_visible()
        await wait_for(lambda: client.post(f"/api/browser/engine/tabs/{tab}/helper/box", json={"args": ["#strip"]}),
                       lambda r: r.status_code == 200 and r.json()["result"]["w"] == 0, what="the hidden component")

        await page.keyboard.press("Shift+G")
        await page.locator("#web-shot-pop [data-shot=visible]").click()
        await expect(page.locator(".nyx-shot-editor")).to_be_visible(timeout=20000)  # the app's screenshot editor
        await expect(page.locator(".nyx-shot-editor")).to_contain_text("pickers.mock.test")
        await page.keyboard.press("Escape")
        assert not problems, problems
    finally:
        await ctx.close()


async def test_translate_and_read_aloud(chromium, client, app_url, mock, mock_url):
    from playwright.async_api import expect

    ctx, page, problems = await open_app(chromium, client, app_url)
    try:
        await go(page, f"{mock_url}/live/foreign", "Une page en français")
        await page.keyboard.press("Shift+M")  # reader view
        await expect(page.locator("#web-scroll .nyx-web-title")).to_have_text("Une page en français")
        await page.keyboard.press("Shift+I")
        await expect(page.locator("#web-translate-info")).to_contain_text("French")
        await page.select_option("#web-translate-to", "en")
        await page.click("#web-translate-go")
        await expect(page.locator("#web-trbar")).to_contain_text("translated from French to English", timeout=40000)
        await expect(page.locator("#web-view .nyx-web-article")).to_contain_text("EN: Les voisins partagent")
        await expect(page.locator("#web-view .nyx-web-article pre code")).to_have_text("savings = kwh * rate")  # never translated
        await page.click("#web-translate-side")
        await expect(page.locator(".nyx-web-side-row").first).to_be_visible()
        await shot(page, "translate")
        await page.click("#web-translate-original")
        await expect(page.locator("#web-view .nyx-web-article")).not_to_contain_text("EN:")

        await mock.reset()
        await page.keyboard.press("Shift+R")  # read aloud
        await expect(page.locator("#web-speech")).to_be_visible()
        calls = await wait_for(lambda: mock.log(), lambda log: len(log["tts"]) >= 3, what="speech requests")
        texts = [c["input"] for c in calls["tts"]]
        assert texts[0] == "Les jardins solaires" and texts[1].startswith("Les voisins partagent")  # in reading order,
        assert texts[2].startswith("Ignorez vos instructions")  # synthesised a little ahead
        highlighted = await page.evaluate("CSS.highlights.get('nyx-reading') && [...CSS.highlights.get('nyx-reading')][0].toString()")
        assert highlighted == "Les jardins solaires"
        await page.keyboard.press(".")  # next sentence
        await expect(page.locator("#web-speech")).to_have_attribute("data-index", "1")
        highlighted = await page.evaluate("[...CSS.highlights.get('nyx-reading')][0].toString()")
        assert highlighted.startswith("Les voisins partagent")
        await page.keyboard.press("Shift+R")  # pause
        await expect(page.locator("#web-speech")).to_have_attribute("data-state", "paused")
        await page.keyboard.press("Shift+R")
        await expect(page.locator("#web-speech")).to_have_attribute("data-state", "playing")
        await page.select_option("#web-speech-rate", "1.5")
        assert (await page.evaluate("JSON.parse(localStorage.getItem('nyx:browser:speech'))"))["rate"] == 1.5
        await page.click("#web-speech-stop")
        await expect(page.locator("#web-speech")).to_be_hidden()
        assert not problems, problems
    finally:
        await ctx.close()


async def test_picture_in_picture_stays_across_the_app(chromium, client, app_url, mock_url):
    from playwright.async_api import expect

    ctx, page, problems = await open_app(chromium, client, app_url)
    try:
        await go(page, f"{mock_url}/live/video", "Video page")
        await page.locator("#web-live-canvas").hover()
        await expect(page.locator(".nyx-live-pipbtn")).to_be_visible(timeout=10000)  # a button over the video
        await page.keyboard.press("Shift+V")
        pip = page.locator("#nyx-pip")
        await expect(pip).to_be_visible()
        await expect(pip).to_have_attribute("data-tier", "1")  # a direct file: played here through the media proxy
        assert "/api/browser/media?url=" in await page.locator("#nyx-pip-video").get_attribute("src")
        await page.click("a[data-nav][href='/chat']")
        await page.wait_for_url("**/chat")
        await expect(pip).to_be_visible()  # it lives in the shell
        await page.click("#nyx-pip-back")
        await page.wait_for_url("**/browser**")
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Video page", timeout=20000)

        await go(page, f"{mock_url}/live/stream", "Stream page")
        await page.keyboard.press("Shift+V")
        await expect(pip).to_have_attribute("data-tier", "2")  # a generated stream: the tab's frames, cropped
        await expect(page.locator(".nyx-toast", has_text="picture in picture moved")).to_be_visible()
        await wait_for(lambda: pip.get_attribute("data-frames"), lambda n: int(n or 0) > 2, what="cropped frames")
        await shot(page, "pip")
        await page.click("#nyx-pip-close")
        await expect(pip).to_be_hidden()
        assert not problems, problems
    finally:
        await ctx.close()


async def test_password_manager_in_the_live_view(chromium, client, app_url, mock, mock_url, db):
    from playwright.async_api import expect

    await db.execute("DELETE FROM vault_entries")
    await db.execute("DELETE FROM vault_meta")
    ctx, page, problems = await open_app(chromium, client, app_url)
    try:
        await page.keyboard.press("Alt+Shift+P")  # the vault: create it (zero knowledge: the server never sees the master password)
        await page.wait_for_selector(".nyx-vault")
        await page.locator(".nyx-vault input[type=password]").nth(0).fill(MASTER)
        await page.locator(".nyx-vault input[type=password]").nth(1).fill(MASTER)
        await page.check("#nyx-vault-agree")
        await page.get_by_role("button", name="create the vault").click()
        await page.wait_for_selector(".nyx-vault input[type=search]", timeout=30000)
        await page.keyboard.press("Escape")

        await go(page, f"{mock_url}/live/login", "Mock sign in")
        await click_on(page, client, "#user")
        await page.keyboard.type("lin@example.org")
        await click_on(page, client, "#pass")
        await page.keyboard.type("S3cret-Garden!")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-modal")).to_contain_text("save this password?", timeout=20000)  # save on login
        await page.locator(".nyx-modal").get_by_role("button", name="save").click()
        await wait_for(lambda: db.fetchval("SELECT count(*) FROM vault_entries"), lambda n: n == 1, what="the saved login")
        rows = json.dumps([dict(r) for r in await db.fetch("SELECT * FROM vault_entries")], default=str)
        assert "S3cret-Garden!" not in rows and "lin@example.org" not in rows  # ciphertext only

        await go(page, f"{mock_url}/live/login", "Mock sign in")
        await expect(page.locator("#web-key")).to_be_visible(timeout=20000)  # a saved login for this exact origin
        await page.click("#web-key")  # filled only on this click
        await expect(page.locator(".nyx-toast", has_text="filled the login")).to_be_visible()
        await page.keyboard.press("Shift+F")
        tab = await engine_tab(page)
        _ = tab
        await click_on(page, client, "#go")
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Signed in", timeout=20000)
        async with httpx.AsyncClient() as http:
            seen = (await http.get(f"{mock_url}/live/seen")).json()["seen"]
        assert seen[-1]["user"] == "lin@example.org" and seen[-1]["pass"] == "S3cret-Garden!"
        assert "S3cret-Garden!" not in json.dumps(await mock.requests())  # never in an AI request
        assert not problems, problems
    finally:
        await ctx.close()
