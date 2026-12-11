"""Browser E2E for pictures in chat: attach (button + Alt+A), paste, drag & drop, send, thumbnails, the reply
from a model that can see, the lightbox and the picture menu. Fails on console errors and CSP violations."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from PIL import Image

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "chat-images"))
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
async def _fresh(redis):
    from neuronyx.state import state

    async for name in redis.scan_iter(match="nyx:rl:chat*"):
        await redis.delete(name)
    state().router._vision.clear()
    yield


def png(color: str, size=(320, 200)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


async def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


async def test_pictures_in_chat_in_a_real_browser(browser, client, app_url, tmp_path):
    from playwright.async_api import expect

    demo = os.environ.get("NYX_DEMO_PICTURE")  # README captures: a real photo instead of a test colour
    red = tmp_path / "red-square.png"
    red.write_bytes(Path(demo).read_bytes() if demo else png("red"))
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark")
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    try:
        await page.goto(f"{app_url}/chat")
        await expect(page.locator("#chat-input")).to_be_focused()  # init done: shortcuts are registered

        # Alt+A opens the picker; the button does the same
        async with page.expect_file_chooser() as chooser_info:
            await page.keyboard.press("Alt+a")
        chooser = await chooser_info.value
        await chooser.set_files(str(red))
        await page.wait_for_selector(".nyx-attach img")
        await expect(page.locator(".nyx-attach-status")).to_have_count(0, timeout=15000)  # scanned + stored

        # paste a picture from the clipboard (a synthetic ClipboardEvent carrying a File)
        await page.evaluate("""async () => {
            const canvas = document.createElement('canvas'); canvas.width = 120; canvas.height = 90;
            const ctx = canvas.getContext('2d'); ctx.fillStyle = '#00ff00'; ctx.fillRect(0, 0, 120, 90);
            const blob = await new Promise((done) => canvas.toBlob(done, 'image/png'));
            const data = new DataTransfer(); data.items.add(new File([blob], 'pasted.png', { type: 'image/png' }));
            document.querySelector('#chat-input').dispatchEvent(new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true }));
        }""")
        # and drop one onto the chat
        await page.evaluate("""async () => {
            const canvas = document.createElement('canvas'); canvas.width = 100; canvas.height = 100;
            const ctx = canvas.getContext('2d'); ctx.fillStyle = '#0000ff'; ctx.fillRect(0, 0, 100, 100);
            const blob = await new Promise((done) => canvas.toBlob(done, 'image/png'));
            const data = new DataTransfer(); data.items.add(new File([blob], 'dropped.png', { type: 'image/png' }));
            const zone = document.querySelector('#chat-main');
            zone.dispatchEvent(new DragEvent('dragenter', { dataTransfer: data, bubbles: true, cancelable: true }));
            zone.dispatchEvent(new DragEvent('drop', { dataTransfer: data, bubbles: true, cancelable: true }));
        }""")
        await expect(page.locator(".nyx-attach")).to_have_count(3)
        await expect(page.locator(".nyx-attach-status")).to_have_count(0, timeout=15000)
        await shot(page, "01-tray")

        # a message that is only pictures
        await page.click("#chat-send")
        await page.wait_for_selector(".nyx-msg-user .nyx-msg-image img")
        await expect(page.locator(".nyx-msg-user .nyx-msg-image")).to_have_count(3)
        await expect(page.locator(".nyx-attach")).to_have_count(0)
        await expect(page.locator(".nyx-msg-assistant").last).to_contain_text("I can see 3 picture(s)", timeout=30000)
        await expect(page.locator(".nyx-msg-assistant .nyx-badge").first).to_have_text("gemma")
        await shot(page, "02-sent")

        # the lightbox: open, arrow through, close with Esc
        await page.locator(".nyx-msg-user .nyx-msg-image").first.click()
        await page.wait_for_selector(".nyx-lightbox img")
        assert "1/3" in await page.inner_text(".nyx-lightbox-caption")
        await page.keyboard.press("ArrowRight")
        await expect(page.locator(".nyx-lightbox-caption")).to_contain_text("2/3")
        await shot(page, "03-lightbox")
        await page.keyboard.press("Escape")
        await expect(page.locator(".nyx-lightbox")).to_have_count(0)

        # right-click a picture
        await page.locator(".nyx-msg-user .nyx-msg-image").nth(1).click(button="right")
        await page.wait_for_selector(".nyx-menu")
        menu = await page.inner_text(".nyx-menu")
        assert "open picture" in menu and "download picture" in menu
        await page.keyboard.press("Escape")

        # reload: pictures come back from the server with the conversation
        await page.reload()
        await page.wait_for_selector(".nyx-msg-user .nyx-msg-image img")
        assert await page.locator(".nyx-msg-user .nyx-msg-image").count() == 3
        assert not problems, problems
    finally:
        await context.close()
