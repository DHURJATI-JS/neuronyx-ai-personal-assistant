"""Browser E2E for the office suite and file manager (Playwright / Chromium, headless).

Fails on any console error, uncaught page error or CSP / Trusted Types violation.
Screenshots land in .pytest_data/shots/office (gitignored).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tests.helpers import follow_job

pytestmark = pytest.mark.e2e
ROOT = Path(__file__).resolve().parent.parent
SHOTS = Path(os.environ.get("NYX_SHOT_DIR", ROOT / ".pytest_data" / "shots" / "office"))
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


async def make(client, kind, request, **extra):
    resp = await client.post("/api/office/generate", json={"kind": kind, "request": request, **extra})
    out = await follow_job(client, resp.json()["job_id"], timeout=60)
    assert out.status == "succeeded", out.error
    return out.result["file_id"]


def csv_bytes() -> bytes:
    lines = ["month,channel,spend,revenue"]
    for i in range(48):
        spend = 100 + (i * 29 % 60)
        lines.append(f"2025-{(i % 12) + 1:02d}-{(i // 12) * 7 + 1:02d},{['web', 'store', 'partner'][i % 3]},{spend},{spend * 3.1 + i * 2:.1f}")
    return "\n".join(lines).encode()


async def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    try:
        await page.wait_for_load_state("networkidle", timeout=8000)  # lazy Icons8 images
    except Exception:
        pass
    await page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=False)


async def test_office_suite_in_a_real_browser(browser, client, app_url):
    from playwright.async_api import expect

    doc_id = await make(client, "docx", "write a document about community solar gardens")
    deck_id = await make(client, "pptx", "pitch deck for a tool library", slides=4)
    upload = await client.post("/api/files/upload", files={"files": ("channel-sales.csv", csv_bytes(), "text/csv")})
    csv_id = upload.json()["results"][0]["file_id"]
    sheet_id = await make(client, "xlsx", "monthly budget planned vs actual")
    context, page, problems = await open_page(browser, client, app_url)
    try:
        await page.goto(f"{app_url}/office")
        await page.wait_for_selector("#recent li a")
        await shot(page, "01-office-hub")

        await page.goto(f"{app_url}/office/word/{doc_id}")
        await page.wait_for_selector("#doc-paper h2")
        assert "Key points" in await page.inner_text("#doc-paper")
        await page.click("#doc-edit")
        await page.wait_for_selector("#doc-markdown:visible")
        assert (await page.input_value("#doc-markdown")).startswith("#")
        await page.click("#doc-cancel")
        await shot(page, "02-word")

        await page.goto(f"{app_url}/office/excel/{sheet_id}")
        await page.wait_for_selector(".nyx-grid td[title='B2']")
        await page.dblclick(".nyx-grid td[title='B2']")
        await page.fill(".nyx-cell-input", "1300")
        await page.keyboard.press("Enter")
        await page.wait_for_selector("#grid-save:visible")
        await page.click("#grid-save")
        await expect(page.locator("#file-version")).to_have_text("v2")  # (string predicates would need unsafe-eval: our CSP blocks that)
        assert (await page.inner_text(".nyx-grid td[title='B2']")).replace(",", "") == "1300"

        await page.goto(f"{app_url}/office/excel/{csv_id}")
        await page.wait_for_selector(".nyx-grid")
        await page.click("#sheet-analyze")
        await page.wait_for_selector("#analysis-charts figure svg", timeout=30000)
        charts = await page.locator("#analysis-charts figure").count()
        assert charts >= 1
        await page.locator("#analysis-charts figure button").first.click()
        await page.wait_for_selector("#analysis-charts figure table:visible")
        await page.locator("#analysis-charts figure button").first.click()
        await page.locator("#analysis").scroll_into_view_if_needed()
        await shot(page, "03-excel-analysis")

        await page.goto(f"{app_url}/office/slides/{deck_id}")
        await page.wait_for_selector("#slide-view .nyx-slide")
        assert await page.locator("#thumbs > li").count() == 5
        await page.locator("#thumbs > li").nth(2).click()
        await expect(page.locator("#slide-view .nyx-slide-title")).to_contain_text("Mock slide 2")
        await shot(page, "04-slides")

        await page.goto(f"{app_url}/files")
        await page.wait_for_selector("#file-rows tr td button")
        await shot(page, "05-files")
        await page.click("[data-tab='recycle']")
        await page.wait_for_selector("#bin-rows tr")
        await page.click("[data-tab='quarantine']")
        await page.wait_for_selector("#q-rows tr")

        await page.goto(f"{app_url}/office")
        await page.click("a[href='/office/slides']")
        await page.wait_for_selector("#file-list li a")
        assert page.url.endswith("/office/slides")
    finally:
        await context.close()
    assert problems == [], "\n".join(problems)
