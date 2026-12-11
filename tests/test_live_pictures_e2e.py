"""Browser E2E: pictures in live talk - attach, camera snapshot (Chromium's fake camera), typed question with
pictures, the tray clears only for pictures the server used, thumbnails in the transcript. No console / CSP errors."""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from PIL import Image

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "live-pictures"))
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture(scope="module")
async def browser():
    playwright_api = pytest.importorskip("playwright.async_api")
    pw = await playwright_api.async_playwright().start()
    try:
        chromium = await pw.chromium.launch(args=["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"])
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


async def test_pictures_in_live_talk(browser, client, app_url, mock, tmp_path):
    from playwright.async_api import expect

    SHOTS.mkdir(parents=True, exist_ok=True)
    red = tmp_path / "red.png"
    buf = io.BytesIO()
    Image.new("RGB", (320, 200), "red").save(buf, "PNG")
    red.write_bytes(buf.getvalue())
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark", permissions=["microphone", "camera"])
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    try:
        await page.goto(f"{app_url}/live")
        await expect(page.locator("#live-start")).to_have_attribute("title", "start / end live talk (S)")  # init finished
        try:  # let the shell's first fetches (notifications, status) settle: under heavy load the key raced them
            await page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        await page.select_option("#live-voice-out", "off")  # captions only: no audio playback needed here

        # attach with Alt+A
        async with page.expect_file_chooser() as chooser_info:
            await page.keyboard.press("Alt+a")
        await (await chooser_info.value).set_files(str(red))
        await expect(page.locator("#live-pictures .nyx-attach")).to_have_count(1)
        await expect(page.locator("#live-pictures .nyx-attach-status")).to_have_count(0, timeout=15000)
        await expect(page.locator("#live-picture-hint")).to_be_visible()

        # camera snapshot from Chromium's fake camera ("C")
        await page.keyboard.press("c")
        await page.wait_for_selector(".nyx-camera")
        await expect(page.locator(".nyx-camera button", has_text="capture")).to_be_enabled(timeout=15000)
        await page.screenshot(path=str(SHOTS / "camera.png"))
        await page.keyboard.press("Enter")
        await expect(page.locator(".nyx-camera")).to_have_count(0)
        await expect(page.locator("#live-pictures .nyx-attach")).to_have_count(2)
        await expect(page.locator("#live-pictures .nyx-attach-status")).to_have_count(0, timeout=15000)
        await page.screenshot(path=str(SHOTS / "tray.png"))

        # start the session and ask in text: both pictures go along and leave the tray
        await page.click("#live-start")
        await expect(page.locator("#live-conn-text")).to_have_text("live", timeout=20000)
        await page.fill("#live-text", "what do you see?")
        await page.keyboard.press("Enter")
        await expect(page.locator("#live-pictures .nyx-attach")).to_have_count(0, timeout=20000)
        await expect(page.locator("#live-log .nyx-live-log-pictures img")).to_have_count(2)
        await expect(page.locator("#live-ai-caption")).to_contain_text("I can see 2 picture(s)", timeout=30000)
        await page.screenshot(path=str(SHOTS / "answered.png"))
        assert not problems, problems
    finally:
        await context.close()
