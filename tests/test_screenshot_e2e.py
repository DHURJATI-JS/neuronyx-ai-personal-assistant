"""Browser E2E for the app screenshot tool: Alt+Shift+S -> this tab captured (Chromium auto-accepts the capture
prompt in tests) -> area picker -> editor (rectangle, pixelate, undo / redo) -> save into workspace/screenshots
(scanned) -> send to chat (the picture waits in the chat tray). No console / CSP errors."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "screenshot"))
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture(scope="module")
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    pw = await playwright_api.async_playwright().start()
    try:
        chromium = await pw.chromium.launch(args=[
            "--use-fake-ui-for-media-stream", "--auto-accept-this-tab-capture", "--auto-select-tab-capture-source-by-title=NEURONYX",
        ])
    except Exception as exc:
        await pw.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    yield chromium
    await chromium.close()
    await pw.stop()


@pytest.fixture(autouse=True)
async def _fresh(redis):
    async for name in redis.scan_iter(match="nyx:rl:chat*"):
        await redis.delete(name)
    yield


async def drag(page, canvas, start, end):
    box = await canvas.bounding_box()
    await page.mouse.move(box["x"] + start[0], box["y"] + start[1])
    await page.mouse.down()
    await page.mouse.move(box["x"] + (start[0] + end[0]) / 2, box["y"] + (start[1] + end[1]) / 2)
    await page.mouse.move(box["x"] + end[0], box["y"] + end[1])
    await page.mouse.up()


async def test_screenshot_annotate_save_and_send_to_chat(browser, client, app_url):
    from playwright.async_api import expect

    SHOTS.mkdir(parents=True, exist_ok=True)
    context = await browser.new_context(viewport={"width": 1280, "height": 800}, color_scheme="dark")
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    try:
        await page.goto(f"{app_url}/tasks")
        await page.wait_for_selector("#nyx-shot")
        await page.keyboard.press("Alt+Shift+S")
        await page.wait_for_selector(".nyx-shot-overlay canvas", timeout=15000)
        await page.screenshot(path=str(SHOTS / "01-area-picker.png"))
        await page.keyboard.press("Enter")  # the whole screen
        await page.wait_for_selector(".nyx-shot-editor canvas")
        canvas = page.locator(".nyx-shot-editor canvas")
        undo = page.get_by_role("button", name="↶ undo")
        await expect(undo).to_be_disabled()
        await drag(page, canvas, (60, 60), (260, 160))  # rectangle (the default tool)
        await expect(undo).to_be_enabled()
        await page.keyboard.press("b")  # pixelate
        await drag(page, canvas, (300, 80), (520, 200))
        await page.keyboard.press("Control+z")
        await page.keyboard.press("Control+y")
        await page.screenshot(path=str(SHOTS / "02-editor.png"))
        await page.get_by_role("button", name="save to workspace").click()
        await expect(page.locator(".nyx-toast", has_text="saved to workspace/screenshots/")).to_be_visible(timeout=15000)
        listing = (await client.get("/api/files", params={"path": "screenshots"})).json()
        entries = listing.get("entries") or listing.get("items") or []
        pngs = [e for e in entries if str(e.get("name", "")).endswith(".png")]
        assert pngs and pngs[0].get("scan_status") == "clean", listing
        # send to chat: the editor closes, chat opens with the screenshot waiting in the tray
        await page.get_by_role("button", name="send to chat").click()
        await page.wait_for_url(f"{app_url}/chat", timeout=15000)
        await expect(page.locator("#chat-attachments .nyx-attach")).to_have_count(1, timeout=15000)
        await expect(page.locator(".nyx-shot-editor")).to_have_count(0)
        await page.screenshot(path=str(SHOTS / "03-in-chat.png"))
        assert not problems, problems
    finally:
        await context.close()


async def test_capture_is_allowed_for_this_site_only(anon):
    policy = (await anon.get("/login")).headers["permissions-policy"]
    assert "display-capture=(self)" in policy and "camera=(self)" in policy and "usb=()" in policy
