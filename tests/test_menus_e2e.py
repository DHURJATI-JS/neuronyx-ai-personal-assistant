"""Browser E2E: right-click menus, the "⋯" buttons, keyboard shortcuts, the "?" sheet and the Ctrl+K jump box.

Fails on any console error, uncaught page error or CSP / Trusted Types violation.
Screenshots land in .pytest_data/shots/menus (gitignored).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.helpers import follow_job

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "menus"))
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture(scope="module")
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    pw = await playwright_api.async_playwright().start()
    try:
        chromium = await pw.chromium.launch()
    except Exception as exc:  # browsers not installed
        await pw.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    yield chromium
    await chromium.close()
    await pw.stop()


async def open_page(browser, client, app_url):
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark", accept_downloads=True)
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    return context, page, problems


async def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    try:
        await page.wait_for_load_state("networkidle", timeout=6000)
    except Exception:
        pass
    await page.wait_for_timeout(350)  # let the menu / dialog fade-in finish
    await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


async def chat(client, text, **extra):
    sent = (await client.post("/api/chat/send", json={"text": text, **extra})).json()
    out = await follow_job(client, sent["job_id"])
    assert out.status == "succeeded", out.error
    return sent["conversation_id"]


async def test_menus_and_shortcuts_in_a_real_browser(browser, client, app_url):
    from playwright.async_api import expect

    first = await chat(client, "plan a weekend in Lisbon with good coffee")
    await chat(client, "add a day trip to Sintra", conversation_id=first)
    second = await chat(client, "write a haiku about rain")
    upload = await client.post("/api/files/upload", files={"files": ("menu-notes.txt", b"shopping: oat milk, coffee beans\n", "text/plain")})
    assert upload.json()["results"][0]["status"] == "stored"

    context, page, problems = await open_page(browser, client, app_url)
    menu = page.locator(".nyx-menu")
    try:
        # ---------------------------------------------------------- chat: session list
        await page.goto(f"{app_url}/chat/{first}")
        row = page.locator(f"#chat-list li[data-conv-id='{first}']")
        await row.wait_for()
        await row.click(button="right")
        await expect(menu).to_be_visible()
        for label in ("rename…", "pin to top", "as Markdown (.md)", "as JSON (.json)", "copy link", "delete…"):
            await expect(menu.get_by_role("menuitem", name=label)).to_be_visible()
        await shot(page, "menu-chat")
        async with page.expect_download() as info:
            await menu.get_by_role("menuitem", name="as Markdown (.md)").click()
        download = await info.value
        assert download.suggested_filename == f"plan-a-weekend-in-lisbon-with-good-coffee-{first}.md"
        saved = Path(await download.path()).read_text(encoding="utf-8")
        assert saved.startswith("# ") and "add a day trip to Sintra" in saved
        await expect(menu).to_have_count(0)

        await row.click(button="right")
        await menu.get_by_role("menuitem", name="pin to top").click()
        await expect(page.locator(f"#chat-list li[data-conv-id='{first}'] [title='pinned']")).to_have_count(1)

        # keyboard: Shift+F10 on a focused session opens its menu, arrows move, Esc closes
        await page.locator(f"#chat-list li[data-conv-id='{second}'] a").focus()
        await page.keyboard.press("Shift+F10")
        await expect(menu).to_be_visible()
        await expect(menu.locator(".nyx-menu-item").first).to_be_focused()
        await page.keyboard.press("ArrowDown")
        await expect(menu.locator(".nyx-menu-item").nth(1)).to_be_focused()
        await page.keyboard.press("Escape")
        await expect(menu).to_have_count(0)

        # the "⋯" button opens the same menu (touch / Quest)
        await page.locator(f"#chat-list li[data-conv-id='{second}']").hover()
        await page.locator(f"#chat-list li[data-conv-id='{second}'] .nyx-row-more").click()
        await expect(menu.get_by_role("menuitem", name="delete…")).to_be_visible()
        await page.keyboard.press("Escape")

        # message menu
        reply = page.locator("#chat-messages .nyx-msg-assistant").first
        await reply.click(button="right")
        for label in ("copy text", "copy as Markdown", "quote in reply", "read aloud", "regenerate"):
            await expect(menu.get_by_role("menuitem", name=label)).to_be_visible()
        await menu.get_by_role("menuitem", name="quote in reply").click()
        assert (await page.input_value("#chat-input")).startswith("> ")

        # "?" sheet (focus must leave the composer first) and Ctrl+K jump box
        await page.locator("#chat-input").fill("")
        await page.locator("#chat-title").focus()
        await page.locator("#chat-title").blur()
        await page.keyboard.press("?")
        sheet = page.locator(".nyx-keys-sheet")
        await expect(sheet).to_be_visible()
        await expect(sheet).to_contain_text("new session")
        await expect(sheet).to_contain_text("jump to a page")
        await shot(page, "keys-sheet")
        await page.keyboard.press("Escape")
        await expect(sheet).to_have_count(0)

        await page.keyboard.press("Control+k")
        jump = page.locator(".nyx-switcher input")
        await expect(jump).to_be_focused()
        await jump.fill("haiku")
        await expect(page.locator(".nyx-switch-item.is-selected")).to_contain_text("haiku")
        await page.keyboard.press("Enter")
        await page.wait_for_url(f"**/chat/{second}")

        # delete through the menu (confirm dialog)
        target = page.locator(f"#chat-list li[data-conv-id='{second}']")
        await target.wait_for()
        await target.click(button="right")
        await menu.get_by_role("menuitem", name="delete…").click()
        await page.locator(".nyx-modal .nyx-btn-danger").click()
        await expect(target).to_have_count(0)
        assert (await client.get(f"/api/conversations/{second}/messages")).status_code == 404

        # ---------------------------------------------------------- shell: sidebar menu
        await page.locator("#nyx-sidebar a[data-nav='/files']").click(button="right")
        await expect(menu.get_by_role("menuitem", name="open in new tab")).to_be_visible()
        await menu.get_by_role("menuitem", name="open", exact=True).click()
        await page.wait_for_url("**/files")

        # ---------------------------------------------------------- files: menu, Delete key, recycle bin
        file_row = page.locator("#file-rows tr[data-path='menu-notes.txt']")
        await file_row.wait_for()
        await file_row.click(button="right")
        for label in ("preview", "download", "ask NYX about this file", "rename…", "copy path", "move to recycle bin"):
            await expect(menu.get_by_role("menuitem", name=label)).to_be_visible()
        await shot(page, "menu-files")
        await page.keyboard.press("Escape")
        await file_row.focus()
        await page.keyboard.press("Delete")
        await expect(file_row).to_have_count(0)
        await page.click("[data-tab='recycle']")
        bin_row = page.locator("#bin-rows tr[data-bin-id]", has_text="menu-notes.txt").first
        await bin_row.wait_for()
        await bin_row.click(button="right")
        await menu.get_by_role("menuitem", name="restore").click()
        await page.click("[data-tab='workspace']")
        await expect(page.locator("#file-rows tr[data-path='menu-notes.txt']")).to_have_count(1)

        # g-sequence navigation (focus is on the workspace tab button: not a text field)
        await page.keyboard.press("g")
        await page.keyboard.press("j")
        await page.wait_for_url("**/jobs")
        await page.locator("#jobs-body tr[data-job-id]").first.click(button="right")
        await expect(menu.get_by_role("menuitem", name="details…")).to_be_visible()
        await page.keyboard.press("Escape")

        assert not problems, problems
    finally:
        await context.close()
