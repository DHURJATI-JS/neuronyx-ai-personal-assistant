"""Browser E2E for office design + structure: theme swatches, attached / FLUX background pictures, the
presenter, Excel row / column tools (toolbar, right-click, shortcuts), Word table tools and fullscreen.

Fails on any console error, uncaught page error or CSP / Trusted Types violation.
Screenshots land in .pytest_data/shots/office-design (set NYX_SHOT_DIR to override).
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from tests.helpers import follow_job
from tests.mock_universe import gradient_png

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "office-design"))
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture(autouse=True)
async def _ai_budget(redis):
    """These tests start many AI office / FLUX jobs: start with, and give back, an empty rate-limit budget so
    no later suite is throttled (the limiter itself is tested elsewhere)."""
    async def reset():
        for pattern in ("nyx:rl:office-ai*", "nyx:rl:images*"):
            async for name in redis.scan_iter(match=pattern):
                await redis.delete(name)

    await reset()
    yield
    await reset()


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
    context = await browser.new_context(viewport={"width": 1500, "height": 940}, color_scheme="dark", device_scale_factor=1)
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
        await page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:
        pass
    await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


async def make(client, kind, request, **extra):
    resp = await client.post("/api/office/generate", json={"kind": kind, "request": request, **extra})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    return out.result["file_id"]


def budget_xlsx() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["Item", "Cost"])
    for name, cost in (("rent", 900), ("food", 300), ("bus", 60)):
        ws.append([name, cost])
    ws["B6"] = "=SUM(B2:B4)"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


async def test_office_design_and_structure_in_a_real_browser(browser, client, app_url):
    from playwright.async_api import expect

    deck_id = await make(client, "pptx", "a deck about ocean conservation", slides=3)
    doc_id = await make(client, "docx", "write a document about community gardens")
    await client.post("/api/files/mkdir", json={"path": "backgrounds"})
    demo = os.environ.get("NYX_DEMO_BACKGROUND")  # README captures: use a real FLUX picture instead of the test gradient
    art = Path(demo).read_bytes() if demo else gradient_png(1200, 675, 11)
    picture = await client.post("/api/files/upload?folder=backgrounds", files={"files": ("waves.png", art, "image/png")})
    assert picture.json()["results"][0]["status"] == "stored"
    sheet = await client.post("/api/files/upload", files={"files": ("budget.xlsx", budget_xlsx(), "application/octet-stream")})
    sheet_id = sheet.json()["results"][0]["file_id"]
    context, page, problems = await open_page(browser, client, app_url)
    try:
        # ---------------------------------------------------- PowerPoint design
        await page.goto(f"{app_url}/office/slides/{deck_id}")
        await page.wait_for_selector("#slide-view .nyx-slide")
        await page.click("#slide-design")
        await page.wait_for_selector(".nyx-swatch[data-theme='sunset']")
        await page.click(".nyx-swatch[data-theme='sunset']")
        await page.get_by_role("button", name="attach image").click()
        await page.get_by_role("tab", name="attach image").click()  # FLUX is available here, so its tab opens first
        await page.wait_for_selector(".nyx-pick-tile img[alt='waves.png']")
        await page.locator(".nyx-pick-tile", has=page.locator("img[alt='waves.png']")).dblclick()
        await page.wait_for_selector(".nyx-design-thumb img")
        await shot(page, "01-design-dialog")
        await page.get_by_role("button", name="apply design").click()
        await expect(page.locator("#file-version")).to_have_text("v2")
        bg = await page.locator("#slide-view .nyx-slide").evaluate("el => getComputedStyle(el).backgroundColor")
        assert bg == "rgb(43, 19, 32)", bg  # sunset #2B1320
        image_layer = await page.locator("#slide-view .nyx-slide").evaluate("el => getComputedStyle(el, '::before').backgroundImage")
        assert "/background?v=2" in image_layer
        await shot(page, "02-slides-themed")

        # --------------------------------------------------- right-click + present
        await page.locator("#thumbs > li").nth(1).click(button="right")
        await page.wait_for_selector(".nyx-menu")
        assert "present from this slide" in await page.inner_text(".nyx-menu")
        await page.keyboard.press("Escape")
        await expect(page.locator(".nyx-menu")).to_have_count(0)
        await page.keyboard.press("p")
        await page.wait_for_selector(".nyx-present .nyx-slide")
        await expect(page.locator(".nyx-present-counter")).to_have_text("1 / 4")
        await page.keyboard.press("ArrowRight")
        await expect(page.locator(".nyx-present-counter")).to_have_text("2 / 4")
        await page.keyboard.press("End")
        await expect(page.locator(".nyx-present-counter")).to_have_text("4 / 4")
        await page.keyboard.press("s")
        await expect(page.locator(".nyx-present-notes")).to_be_visible()
        await shot(page, "03-presenting")
        await page.keyboard.press("Escape")
        await expect(page.locator(".nyx-present")).to_have_count(0)
        # page shortcuts never fired while presenting ("e" would have opened the editor)
        assert await page.locator("#slide-form").is_hidden()

        # --------------------------------------------------------- Excel structure
        await page.goto(f"{app_url}/office/excel/{sheet_id}")
        await page.wait_for_selector(".nyx-grid td[title='A3']")
        await page.click(".nyx-grid td[title='A3']")
        await expect(page.locator("#grid-sel")).to_have_text("A3")
        await page.click("[data-grid='row-above']")
        await expect(page.locator("#file-version")).to_have_text("v2")
        await page.locator(".nyx-grid td[title='B2']").click(button="right")
        await page.wait_for_selector(".nyx-menu")
        await shot(page, "04-excel-menu")
        await page.get_by_role("menuitem", name="insert column right").click()
        await page.wait_for_selector(".nyx-modal input")
        await page.fill(".nyx-modal input", "Notes")
        await page.keyboard.press("Enter")
        await expect(page.locator("#file-version")).to_have_text("v3")
        await page.click(".nyx-grid td[title='A2']")
        await page.keyboard.type("gym")
        await page.keyboard.press("Enter")
        await page.keyboard.press("Alt+Shift+ArrowDown")  # pending edit + structural change in one version
        await expect(page.locator("#file-version")).to_have_text("v4")
        await shot(page, "05-excel-rows-columns")
        data = (await client.get(f"/api/office/files/{sheet_id}/download")).content
        ws = load_workbook(io.BytesIO(data))["Budget"]
        assert [c.value for c in ws[1]][:3] == ["Item", "Cost", "Notes"]
        assert ws["A2"].value == "gym"
        assert ws["B8"].value == "=SUM(B2:B6)", ws["B8"].value

        # --------------------------------------------------------- Word tables
        await page.goto(f"{app_url}/office/word/{doc_id}")
        await page.wait_for_selector("#doc-paper h2")
        await page.keyboard.press("e")
        await page.wait_for_selector("#doc-markdown:visible")
        area = page.locator("#doc-markdown")
        text = await area.input_value()
        line = next(i for i, row in enumerate(text.split("\n")) if row.startswith("| alpha"))
        caret = sum(len(row) + 1 for row in text.split("\n")[:line]) + 3
        await area.evaluate(f"(el) => {{ el.focus(); el.setSelectionRange({caret}, {caret}); }}")
        await page.keyboard.press("Alt+Shift+ArrowDown")
        await page.keyboard.press("Alt+Shift+ArrowRight")
        edited = await area.input_value()
        rows = [row for row in edited.split("\n") if row.startswith("|")]
        assert len(rows) == 5 and all(row.count("|") == 4 for row in rows), rows
        await shot(page, "06-word-table-tools")
        await page.keyboard.press("Control+s")
        await expect(page.locator("#file-version")).to_have_text("v2")
        await page.click("#doc-fullscreen")
        full = await page.evaluate("() => document.fullscreenElement ? document.fullscreenElement.id : ''")
        if full:  # headless Chromium may refuse fullscreen; then a warning toast is shown instead
            assert full == "doc-stage"
            await page.evaluate("() => document.exitFullscreen()")

        # ------------------------------------------------------- shortcut sheet
        await page.keyboard.press("?")
        await page.wait_for_selector(".nyx-keys-sheet")
        sheet_text = await page.inner_text(".nyx-keys-sheet")
        assert "word" in sheet_text.lower() and "insert a table" in sheet_text  # titles are uppercased by CSS
        await shot(page, "07-shortcut-sheet")
        await page.keyboard.press("Escape")
        assert not problems, problems
    finally:
        await context.close()
