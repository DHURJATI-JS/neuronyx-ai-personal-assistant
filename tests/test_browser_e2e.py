"""Browser E2E for the built-in browser: tabs (own history, persistence, reopen), a summary that stays with its tab,
bookmarks (star, bar, B key), history + address-bar suggestions, private tabs, downloads into the workspace,
right-click menus and shortcuts. Fails on any console error or CSP / Trusted Types violation."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "browser"))
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture(scope="module")
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    pw = await playwright_api.async_playwright().start()
    try:
        chromium = await pw.chromium.launch()
    except Exception as exc:
        await pw.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    yield chromium
    await chromium.close()
    await pw.stop()


@pytest.fixture(autouse=True)
def _reader_mode():
    """These tests cover reader mode - what the browser falls back to when Chromium is not available."""
    from neuronyx.config import get_settings

    settings = get_settings()
    old = settings.browser_engine
    settings.browser_engine = "reader"
    yield
    settings.browser_engine = old


@pytest.fixture(autouse=True)
async def _fresh(redis, db):
    for pattern in ("nyx:rl:browser*", "nyx:web:*", "nyx:websearch:*"):
        async for name in redis.scan_iter(match=pattern):
            await redis.delete(name)
    for table in ("browser_visits", "browser_bookmarks", "browser_downloads", "browser_reading_list"):
        await db.execute(f"DELETE FROM {table}")
    yield


async def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


async def test_built_in_browser(browser, client, app_url, db):
    from playwright.async_api import expect

    from tests.conftest import MOCK

    context = await browser.new_context(viewport={"width": 1500, "height": 940}, color_scheme="dark")
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    tabs = page.locator(".nyx-web-tab")
    try:
        await page.goto(f"{app_url}/browser")
        await page.wait_for_selector(".nyx-web-home")
        await expect(tabs).to_have_count(1)

        # ------------------------------------------------ open, follow a link, back / forward
        await page.fill("#web-address", f"{MOCK}/web/article")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")
        assert "COOKIE" not in await page.inner_text("#web-view")
        await page.click("#web-view a:has-text('follow-up story')")
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")
        await page.click("#web-back")
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")
        await page.keyboard.press("Control+]")
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")
        await page.keyboard.press("Control+[")
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")

        # ------------------------------------------------ new tabs: ctrl+click, middle-click, menu
        await page.click("#web-view a:has-text('follow-up story')", modifiers=["Control"])
        await expect(tabs).to_have_count(2)
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Community Solar Gardens")
        await page.click("#web-view a:has-text('follow-up story')", button="middle")  # never the real internet
        await expect(tabs).to_have_count(3)
        await page.locator("#web-view a:has-text('follow-up story')").click(button="right")
        await page.get_by_role("menuitem", name="open in a new tab").click()
        await expect(tabs).to_have_count(4)
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")  # that one is active
        await page.keyboard.press("x")
        await expect(tabs).to_have_count(3)
        await page.keyboard.press("Shift+T")  # reopen the closed tab
        await expect(tabs).to_have_count(4)
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")
        await page.locator(".nyx-web-tab").nth(1).click(button="right")
        await page.get_by_role("menuitem", name="close tabs to the right").click()
        await expect(tabs).to_have_count(2)

        # per-tab history: the second tab has never been anywhere else; the first one went back once
        await page.locator(".nyx-web-tab").nth(1).click()
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")
        await expect(page.locator("#web-back")).to_be_disabled()
        await expect(page.locator("#web-forward")).to_be_disabled()
        await page.keyboard.press("[")
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")
        await expect(page.locator("#web-back")).to_be_disabled()
        await expect(page.locator("#web-forward")).to_be_enabled()

        # ------------------------------------------------ a summary belongs to its tab
        await page.keyboard.press("s")
        await expect(page.locator("#web-summary")).to_contain_text("TL;DR", timeout=30000)
        await shot(page, "reader-summary")
        await page.keyboard.press("]")
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")
        await expect(page.locator("#web-summary")).to_be_hidden()
        await page.keyboard.press("[")
        await expect(page.locator("#web-summary")).to_contain_text("TL;DR")

        # ------------------------------------------------ bookmarks: B, the star, the bar
        await page.keyboard.press("b")
        await expect(page.locator("#web-star")).to_have_text("★")
        await expect(page.locator("#web-bar a.nyx-web-mark")).to_have_text("Community Solar Gardens")
        mark = await db.fetchrow("SELECT title, summary FROM browser_bookmarks")
        assert mark["title"] == "Community Solar Gardens" and mark["summary"].startswith("**TL;DR")  # kept with the bookmark
        await page.keyboard.press("Shift+B")
        await expect(page.locator(".nyx-web-title")).to_have_text("Bookmarks")
        await expect(page.locator(".nyx-web-brow")).to_have_count(1)
        await page.click("#web-back")

        # ------------------------------------------------ persistence across a reload
        await page.reload()
        await expect(tabs).to_have_count(2)
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-title")).to_have_text("Community Solar Gardens")
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")
        await shot(page, "tabs")

        # ------------------------------------------------ history + suggestions
        await page.keyboard.press("h")
        await expect(page.locator(".nyx-web-title")).to_have_text("History")
        await expect(page.locator(".nyx-web-internal .nyx-section-title").first).to_have_text("Today")
        await expect(page.locator(".nyx-web-hrow")).to_have_count(2)
        await shot(page, "history")
        await page.click("#web-address")
        await page.keyboard.type("one year")
        await expect(page.locator("#web-suggest li")).to_have_count(1)
        await page.keyboard.press("ArrowDown")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-title")).to_have_text("Follow-up: one year later")

        # ------------------------------------------------ private tab: no history
        await page.keyboard.press("Alt+Shift+N")
        await expect(page.locator(".nyx-web-tab.is-active .nyx-web-tab-private")).to_be_visible()
        await page.fill("#web-address", f"{MOCK}/web/third")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-title")).to_have_text("Part three")
        assert await db.fetchval("SELECT count(*) FROM browser_visits WHERE url LIKE '%/web/third'") == 0
        await page.keyboard.press("x")

        # ------------------------------------------------ downloads: file link -> card -> workspace -> Files
        await page.fill("#web-address", f"{MOCK}/web/files")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-title")).to_have_text("Downloads test page")
        await page.click("#web-view a:has-text('annual report')")
        await page.wait_for_selector("#web-file-download")
        await expect(page.locator(".nyx-web-file")).to_contain_text("application/pdf")
        await page.click("#web-file-download")
        await page.keyboard.press("Shift+D")
        await expect(page.locator(".nyx-web-title")).to_have_text("Downloads")
        await expect(page.locator(".nyx-web-drow .nyx-badge").first).to_have_text("stored", timeout=30000)
        await shot(page, "downloads")
        await page.locator(".nyx-web-drow a:has-text('show in Files')").click()
        await page.wait_for_url("**/files?path=downloads")
        await expect(page.locator("body")).to_contain_text("report.pdf")

        # ------------------------------------------------ the shortcut sheet lists the browser keys
        await page.goto(f"{app_url}/browser")
        await expect(tabs).to_have_count(2)
        await page.keyboard.press("?")
        await page.wait_for_selector(".nyx-keys-sheet")
        sheet = (await page.inner_text(".nyx-keys-sheet")).lower()
        assert "reopen the last closed tab" in sheet and "bookmark / unbookmark" in sheet and "downloads" in sheet
        await page.keyboard.press("Escape")
        assert not problems, problems
    finally:
        await context.close()


SETTLED = "() => document.fonts.ready.then(() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(r)))))"


async def poll(fetch, ok, timeout: float = 15.0, what: str = "value"):
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    value = await fetch()
    while not ok(value):
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}, last value: {value!r}")
        await asyncio.sleep(0.2)
        value = await fetch()
    return value


async def open_app(browser, client, app_url, scheme="dark", motion="no-preference"):
    context = await browser.new_context(viewport={"width": 1400, "height": 900}, color_scheme=scheme, reduced_motion=motion)
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    await page.goto(f"{app_url}/browser")
    await page.wait_for_selector(".nyx-web-home")
    return context, page, problems


async def test_reading_list_end_to_end(browser, client, app_url, db):
    """save -> badge -> list -> saved copy -> scroll (progress saved) -> reload (position restored) -> the end (read)."""
    from playwright.async_api import expect

    from tests.conftest import MOCK

    context, page, problems = await open_app(browser, client, app_url)
    scroller = page.locator("#web-scroll")
    fraction = "el => el.scrollTop / (el.scrollHeight - el.clientHeight)"
    try:
        await page.fill("#web-address", f"{MOCK}/web/long")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-title")).to_have_text("A very long report")
        await expect(page.locator("#web-rl-count")).to_be_hidden()
        assert "0.18s" in await scroller.evaluate("el => getComputedStyle(el).transitionDuration")  # motion allowed: a short fade
        await page.keyboard.press("Shift+S")
        await expect(page.locator("#web-rl-count")).to_have_text("1")
        await expect(page.locator("#web-later")).to_have_attribute("aria-pressed", "true")
        item_id = await db.fetchval("SELECT id FROM browser_reading_list")

        await page.click("#web-rl")
        await expect(page.locator(".nyx-web-title")).to_have_text("Reading list")
        await expect(page.locator(".nyx-web-rrow")).to_have_count(1)
        await expect(page.locator(".nyx-web-rrow .nyx-web-row-sub")).to_contain_text("unread")
        await shot(page, "reading-list")
        await page.locator(".nyx-web-rrow").first.focus()
        await page.keyboard.press("Enter")  # keyboard: open the saved copy
        await expect(page.locator(".nyx-web-saved-bar")).to_contain_text("saved copy from")
        await expect(page.locator(".nyx-web-title")).to_have_text("A very long report")
        await expect(page.locator("#web-lock")).to_have_text("saved")
        assert f"about%3Asaved%2F{item_id}" in page.url
        await page.evaluate(SETTLED)  # the copy restores its reading position first (fonts, then a frame)

        await scroller.evaluate("el => { el.scrollTop = Math.round((el.scrollHeight - el.clientHeight) * 0.4); }")
        saved = await poll(lambda: db.fetchval("SELECT progress FROM browser_reading_list"), lambda v: v > 0.3, what="the saved progress")
        assert 0.35 < saved < 0.45 and await db.fetchval("SELECT read_at FROM browser_reading_list") is None
        await expect(page.locator("#web-saved-when")).to_contain_text("40% read")

        await page.reload()  # the tab comes back on the saved copy, at the same place
        await expect(page.locator(".nyx-web-saved-bar")).to_be_visible()
        await page.evaluate(SETTLED)
        restored = await poll(lambda: scroller.evaluate(fraction), lambda v: abs(v - saved) < 0.03, what="the restored position")
        assert abs(restored - saved) < 0.03

        await scroller.evaluate("el => { el.scrollTop = el.scrollHeight; }")  # the end
        await expect(page.locator("#web-saved-when")).to_contain_text("· read", timeout=10000)
        await expect(page.locator("#web-rl-count")).to_be_hidden()
        assert await db.fetchval("SELECT read_at IS NOT NULL FROM browser_reading_list")

        await page.keyboard.press("s")  # summarize the saved copy (offline); kept with the item
        await expect(page.locator("#web-summary")).to_contain_text("TL;DR", timeout=30000)
        await poll(lambda: db.fetchval("SELECT summary FROM browser_reading_list"), lambda v: v.startswith("**TL;DR"), what="the stored summary")

        await page.keyboard.press("Shift+L")
        await page.click("#web-reading button[data-view='read']")
        await expect(page.locator(".nyx-web-rrow")).to_have_count(1)
        await page.locator(".nyx-web-rrow summary").click()
        await expect(page.locator(".nyx-web-rsum .nyx-md")).to_contain_text("TL;DR")
        await page.locator(".nyx-web-rrow .nyx-web-row-sub").click(button="right")
        await page.get_by_role("menuitem", name="mark unread").click()
        await expect(page.locator("#web-rl-count")).to_have_text("1")
        await expect(page.locator(".nyx-web-rrow")).to_have_count(0)  # it left the "read" view
        await page.click("#web-reading button[data-view='all']")
        await expect(page.locator(".nyx-web-rrow")).to_have_count(1)
        await page.locator(".nyx-web-rrow").first.focus()
        await page.keyboard.press("m")
        await expect(page.locator("#web-rl-count")).to_be_hidden()
        await page.keyboard.press("Delete")
        await expect(page.locator(".nyx-web-rrow")).to_have_count(0)
        assert await db.fetchval("SELECT count(*) FROM browser_reading_list") == 0

        await page.keyboard.press("?")
        await page.wait_for_selector(".nyx-keys-sheet")
        sheet = (await page.inner_text(".nyx-keys-sheet")).lower()
        assert "save this page for later" in sheet and "reading list" in sheet
        await page.keyboard.press("Escape")
        assert not problems, problems
    finally:
        await context.close()


async def test_reader_display_settings(browser, client, app_url, db):
    """Aa popover: size / font / line height / width / theme apply at once, persist per device, reach saved copies."""
    from playwright.async_api import expect

    from tests.conftest import MOCK

    context, page, problems = await open_app(browser, client, app_url, motion="reduce")  # no colour fades to wait for
    article = page.locator(".nyx-web-article").first
    scroller = page.locator("#web-scroll")

    async def style(locator, prop):
        return await locator.evaluate(f"el => getComputedStyle(el).{prop}")

    try:
        await page.fill("#web-address", f"{MOCK}/web/article")
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")
        assert await style(article, "fontSize") == "15px" and "JetBrains Mono" in await style(article, "fontFamily")
        assert float((await style(scroller, "transitionDuration")).split(",")[0].rstrip("s")) < 0.01  # reduced motion: no fade

        await page.click("#web-aa")
        pop = page.locator("#web-aa-pop")
        await expect(pop).to_be_visible()
        assert await page.evaluate("document.activeElement.id") == "web-aa-size"  # focus moves into the popover
        await page.keyboard.press("ArrowRight")  # the slider
        await page.click("#web-aa-bigger")
        await expect(page.locator("#web-aa-size-value")).to_have_text("17px")
        assert await style(article, "fontSize") == "17px"
        await page.click("#web-aa-font label[data-value='serif']")
        family = await style(article, "fontFamily")
        assert "Georgia" in family and "Charter" in family and "JetBrains" not in family
        await page.click("#web-aa-leading label[data-value='relaxed']")
        assert await style(article, "lineHeight") == "34px"
        await page.click("#web-aa-width label[data-value='narrow']")
        assert await style(page.locator("#web-view"), "maxWidth") == "608px"
        await page.click("#web-aa-theme label[data-value='sepia']")
        assert await style(scroller, "backgroundColor") == "rgb(244, 236, 216)"
        assert await style(article, "color") == "rgb(59, 47, 34)"
        assert await style(page.locator(".nyx-web-article a").first, "color") == "rgb(138, 61, 12)"
        assert await style(page.locator("#web-aa-preview"), "backgroundColor") == "rgb(244, 236, 216)"  # the live preview
        assert await style(page.locator(".nyx-web-bar"), "backgroundColor") != "rgb(244, 236, 216)"  # the app chrome keeps its theme
        await shot(page, "reader-display")
        await page.keyboard.press("Escape")
        await expect(pop).to_be_hidden()
        assert await page.evaluate("document.activeElement.id") == "web-aa"  # focus returns to the button

        await page.keyboard.press("Equal")  # + / - while not typing
        await page.keyboard.press("Equal")
        await page.keyboard.press("Minus")
        assert await style(article, "fontSize") == "18px"
        await page.click("#web-address")
        await page.keyboard.type("-0=")  # typing never changes the size
        assert await style(article, "fontSize") == "18px"
        await page.fill("#web-address", "")
        await page.keyboard.press("Escape")

        await page.reload()  # persisted on this device
        await expect(page.locator(".nyx-web-title")).to_have_text("Community Solar Gardens")
        assert await style(article, "fontSize") == "18px" and "Georgia" in await style(article, "fontFamily")
        assert await style(scroller, "backgroundColor") == "rgb(244, 236, 216)"
        assert await style(page.locator("#web-view"), "maxWidth") == "608px"

        await page.keyboard.press("Shift+S")  # the reading list's saved copy uses the same settings
        await expect(page.locator("#web-rl-count")).to_have_text("1")
        await page.keyboard.press("Shift+L")
        await expect(page.locator(".nyx-web-rrow")).to_have_count(1)
        assert await style(scroller, "backgroundColor") == "rgb(244, 236, 216)"  # the list pages too
        await page.click(".nyx-web-rrow .nyx-web-row-link")
        await expect(page.locator(".nyx-web-saved-bar")).to_be_visible()
        assert await style(article, "fontSize") == "18px" and "Georgia" in await style(article, "fontFamily")
        assert await style(article, "lineHeight") == "36px"

        await page.keyboard.press("Shift+A")
        await expect(pop).to_be_visible()
        await page.click("#web-aa-theme label[data-value='black']")
        assert await style(scroller, "backgroundColor") == "rgb(0, 0, 0)"
        await page.evaluate("document.documentElement.dataset.theme = 'light'")  # the app in light mode...
        assert await style(page.locator(".nyx-web-article pre").first, "backgroundColor") == "rgb(16, 19, 23)"  # ...the reader stays black
        await page.click("#web-aa-theme label[data-value='app']")  # match the app: the light app palette again
        assert await style(article, "color") == "rgb(26, 34, 45)"
        await page.click("#web-aa-theme label[data-value='dark']")
        assert await style(scroller, "backgroundColor") == "rgb(27, 30, 35)"
        assert await style(page.locator(".nyx-web-article pre").first, "backgroundColor") == "rgb(38, 42, 49)"
        await page.keyboard.press("Escape")
        await page.keyboard.press("0")  # reset the size
        assert await style(article, "fontSize") == "15px"

        await page.keyboard.press("?")
        await page.wait_for_selector(".nyx-keys-sheet")
        sheet = (await page.inner_text(".nyx-keys-sheet")).lower()
        assert "bigger reader text" in sheet and "smaller reader text" in sheet and "reader display" in sheet and "reset the reader text size" in sheet
        await page.keyboard.press("Escape")
        assert not problems, problems
    finally:
        await context.close()
