"""Browser end-to-end tests for live talk / immersive / characters (headless Chromium + fake microphone).

The fake microphone plays a generated WAV (tone bursts separated by silence), so the real AudioWorklet,
VAD, WAV encoder and WebSocket run exactly as they do for a user. Any CSP / Trusted Types violation or
uncaught page error fails the test.
"""

from __future__ import annotations

import io
import math
import struct
import wave

import pytest

pytestmark = [pytest.mark.asyncio, pytest.mark.e2e]

IGNORED = ("favicon", "img.icons8.com", "net::ERR_INTERNET_DISCONNECTED")


def mic_wav(path) -> None:
    rate = 16000
    frames = bytearray()
    for seconds, freq in ((0.8, 0.0), (1.6, 240.0), (3.4, 0.0)):
        for i in range(int(seconds * rate)):
            value = int(9000 * math.sin(2 * math.pi * freq * i / rate)) if freq else 0
            frames += struct.pack("<h", value)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(bytes(frames))


@pytest.fixture(scope="module")
async def browser(tmp_path_factory):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        pytest.skip("playwright not installed")
    wav = tmp_path_factory.mktemp("mic") / "mic.wav"
    mic_wav(wav)
    pw = await async_playwright().start()
    try:
        instance = await pw.chromium.launch(args=[
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={wav}",
            "--autoplay-policy=no-user-gesture-required",
        ])
    except Exception as exc:  # browser binaries missing
        await pw.stop()
        pytest.skip(f"chromium unavailable: {exc}")
    yield instance
    await instance.close()
    await pw.stop()


@pytest.fixture
async def page(browser, client, app_url):
    context = await browser.new_context(base_url=app_url, viewport={"width": 1400, "height": 900})
    await context.add_cookies([{"name": name, "value": value, "url": app_url} for name, value in client.cookies.items()])
    page = await context.new_page()
    page.problems = []

    def on_console(msg):
        text = msg.text
        if msg.type == "error" and not any(skip in text for skip in IGNORED):
            page.problems.append(f"console: {text}")

    page.on("console", on_console)
    page.on("pageerror", lambda exc: page.problems.append(f"pageerror: {exc}"))
    yield page
    await context.close()


async def wait_text(page, selector: str, text: str, timeout: float = 20000, absent: bool = False):
    """CSP-safe wait (locators run in Playwright's isolated world; wait_for_function needs eval)."""
    locator = page.locator(selector, has_not_text=text) if absent else page.locator(selector, has_text=text)
    try:
        await locator.first.wait_for(timeout=timeout)
    except Exception as exc:
        raise AssertionError(f"{selector} {'still has' if absent else 'never showed'} {text!r}; page problems: {page.problems}") from exc


async def wait_selector(page, selector: str, timeout: float = 20000, state: str = "visible"):
    try:
        await page.locator(selector).first.wait_for(timeout=timeout, state=state)
    except Exception as exc:
        raise AssertionError(f"{selector} never appeared; page problems: {page.problems}") from exc


async def test_live_talk_end_to_end_with_fake_microphone(page, mock):
    await mock.stt("testing the fake microphone")
    await page.goto("/live")
    await wait_selector(page, "#live-character option", state="attached")
    await page.click("#live-start")
    await wait_text(page, "#live-conn-text", "live")
    await wait_text(page, "#live-log", "testing the fake microphone", timeout=30000)
    await wait_text(page, "#live-log", "[gemma]", timeout=30000)
    assert "live" in (await page.text_content("#live-conn-text"))
    assert "whisper" in (await page.text_content("#live-stt"))
    await page.click("#live-stop")
    assert not page.problems, page.problems


async def test_live_mic_mode_setting_shortcuts_and_migration(page):
    """'Mic while NYX speaks': an old 'interrupt by voice: off' becomes 'ignore every voice', the choice is
    remembered, D cycles it, ? lists the live shortcuts, and S starts / ends a session with it."""
    import json
    from pathlib import Path

    shots = Path(__file__).resolve().parent.parent / ".pytest_data" / "shots" / "live"
    shots.mkdir(parents=True, exist_ok=True)
    await page.add_init_script("if (!localStorage.getItem('nyx:live:duplex')) localStorage.setItem('nyx:live:bargein', 'false')")
    await page.goto("/live")
    await wait_selector(page, "#live-character option", state="attached")
    assert await page.locator("#live-duplex").input_value() == "ignore"
    assert await page.evaluate("localStorage.getItem('nyx:live:bargein')") is None
    await page.select_option("#live-duplex", "smart")
    assert json.loads(await page.evaluate("localStorage.getItem('nyx:live:duplex')")) == "smart"
    await page.locator("#live-log").click()  # leave the select: single-key shortcuts pause while a field has focus
    await page.keyboard.press("d")
    assert await page.locator("#live-duplex").input_value() == "ignore"
    await page.keyboard.press("d")
    assert await page.locator("#live-duplex").input_value() == "headphones"
    await page.keyboard.press("d")
    assert await page.locator("#live-duplex").input_value() == "smart"
    await page.locator(".nyx-toast").first.wait_for(state="detached", timeout=15000)
    await page.keyboard.press("Shift+Slash")  # "?"
    await wait_text(page, ".nyx-keys-sheet", "Live talk")
    await wait_text(page, ".nyx-keys-sheet", "mic while NYX speaks")
    await page.screenshot(path=str(shots / "live-shortcuts.png"))
    await page.keyboard.press("Escape")
    await wait_selector(page, ".nyx-keys-sheet", state="detached")
    await page.keyboard.press("s")
    await wait_text(page, "#live-conn-text", "live")
    await page.locator(".nyx-toast").first.wait_for(state="detached", timeout=15000)
    await page.screenshot(path=str(shots / "live-mic-mode.png"))
    await page.keyboard.press("m")
    assert await page.get_attribute("#live-mute", "aria-pressed") == "true"
    await page.keyboard.press("m")
    await page.keyboard.press("s")
    await wait_text(page, "#live-conn-text", "offline")
    assert not page.problems, page.problems


async def test_live_typed_task_shows_countdown_and_popup(page):
    await page.goto("/live")
    await wait_selector(page, "#live-character option", state="attached")
    await page.click("#live-start")
    await wait_text(page, "#live-conn-text", "live")
    await page.fill("#live-text", "remind me to stand up and stretch in 30 minutes")
    await page.press("#live-text", "Enter")
    await wait_selector(page, "#live-pending:not(.hidden)", timeout=10000)
    await wait_selector(page, "#nyx-popups [data-action] button.nyx-btn-ok", timeout=15000)
    await page.click("#nyx-popups button.nyx-btn-ok")
    await wait_text(page, "#nyx-popups", "done", timeout=10000)
    assert not page.problems, page.problems


async def test_immersive_scene_renders(page):
    await page.goto("/immersive")
    await wait_selector(page, "#xr-host canvas")
    await wait_text(page, "#xr-support", "checking", absent=True)
    size = await page.evaluate("(() => { const c = document.querySelector('#xr-host canvas'); return [c.width, c.height]; })()")
    assert size[0] > 100 and size[1] > 100
    await page.mouse.move(700, 450)
    await page.mouse.down()
    await page.mouse.move(820, 430)
    await page.mouse.up()
    assert not page.problems, page.problems


async def test_characters_page_renders_cards(page):
    await page.goto("/characters")
    await wait_selector(page, "#char-grid article")
    assert "NYX" in await page.text_content("#char-grid")
    options = await page.evaluate("document.querySelectorAll('#char-kokoro option').length")
    assert options >= 2
    assert not page.problems, page.problems

