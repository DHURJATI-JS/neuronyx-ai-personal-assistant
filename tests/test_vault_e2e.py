"""Browser E2E for the password manager: create a vault, add + generate, it locks on reload, wrong master password
is refused, copy works, CSV import, encrypted backup, change the master password - and the secrets never reach the
database, the backup file, or the AI. Zero console / CSP errors."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e
IGNORED = ("img.icons8.com", "favicon")
MASTER = "Glacier-Owl-Lantern-1984!"
NEW_MASTER = "Copper-Fjord-Meadow-2077?"
SECRET = "Sup3r-Secret-Test-Pw!x"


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
async def _clean_vault(db, redis):
    await db.execute("DELETE FROM vault_entries")
    await db.execute("DELETE FROM vault_meta")
    async for name in redis.scan_iter(match="nyx:rl:vault*"):
        await redis.delete(name)
    yield


async def prompt(page, value):
    """Answer a master-password dialog - which must be masked, kept out of form history and away from spellcheck."""
    await page.wait_for_selector(".nyx-modal input")
    field = page.locator(".nyx-modal input")
    assert await field.get_attribute("type") == "password"
    assert await field.get_attribute("autocomplete") in ("current-password", "new-password")
    assert await field.get_attribute("spellcheck") == "false"
    await field.fill(value)
    await page.keyboard.press("Enter")


async def test_password_manager_end_to_end(browser, client, app_url, db, mock, tmp_path):
    from playwright.async_api import expect

    context = await browser.new_context(viewport={"width": 1280, "height": 860}, color_scheme="dark", permissions=["clipboard-read", "clipboard-write"])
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
        await page.wait_for_load_state("networkidle")
        await page.keyboard.press("Alt+Shift+P")
        await page.wait_for_selector(".nyx-vault")
        await expect(page.get_by_text("Choose a master password")).to_be_visible()
        # create the vault
        await page.locator(".nyx-vault input[type=password]").nth(0).fill(MASTER)
        await page.locator(".nyx-vault input[type=password]").nth(1).fill(MASTER)
        await page.check("#nyx-vault-agree")
        await page.get_by_role("button", name="create the vault").click()
        await page.wait_for_selector(".nyx-vault input[type=search]", timeout=20000)
        # add a login with an own password, and one with a generated password
        await page.get_by_role("button", name="+ add").click()
        editor = page.locator(".nyx-vault-editor")
        await editor.locator("input").nth(0).fill("https://bank.example.com/login")
        await editor.locator("input").nth(2).fill("alice@example.com")
        await editor.locator("input[type=password], input[placeholder=password]").first.fill(SECRET)
        await editor.get_by_role("button", name="add").click()
        await expect(page.locator(".nyx-vault-row")).to_have_count(1)
        await page.get_by_role("button", name="+ add").click()
        await editor.locator("input").nth(0).fill("shop.example.org")
        await editor.locator("input").nth(2).fill("bob")
        await editor.get_by_role("button", name="add").click()  # keeps the generated password
        await expect(page.locator(".nyx-vault-row")).to_have_count(2)
        # copy the password: the clipboard gets exactly the secret
        await page.locator(".nyx-vault-row", has_text="bank.example.com").get_by_role("button", name="password").click()
        assert await page.evaluate("() => navigator.clipboard.readText()") == SECRET
        # nothing readable in the database
        rows = await db.fetch("SELECT iv, ct FROM vault_entries")
        dump = json.dumps([dict(r) for r in rows]) + json.dumps([dict(r) for r in await db.fetch("SELECT * FROM vault_meta")], default=str)
        for secret in (SECRET, "alice@example.com", "bank.example.com", MASTER):
            assert secret not in dump and base64.b64encode(secret.encode()).decode() not in dump
        # CSV import (Chrome's export format)
        csv = tmp_path / "chrome-passwords.csv"
        csv.write_text("name,url,username,password,note\r\nmail,https://mail.example.net,carol,\"pa,ss\"\"word9Z!\",\r\nbank dup,https://bank.example.com,alice@example.com," + SECRET + ",\r\n", encoding="utf-8")
        async with page.expect_file_chooser() as chooser:
            await page.get_by_role("button", name="import (CSV / backup)").click()
        await (await chooser.value).set_files(str(csv))
        await expect(page.locator(".nyx-toast", has_text="imported 1 login(s), 1 already there")).to_be_visible()
        await expect(page.locator(".nyx-vault-row")).to_have_count(3)
        # the encrypted backup is useless without the master password
        async with page.expect_download() as download_info:
            await page.get_by_role("button", name="encrypted backup").click()
        backup = (tmp_path / "backup.json")
        await (await download_info.value).save_as(str(backup))
        assert SECRET not in backup.read_text(encoding="utf-8") and "carol" not in backup.read_text(encoding="utf-8")
        # reload: locked; a wrong master password is refused; the right one opens it
        await page.reload()
        await page.wait_for_load_state("networkidle")
        await page.keyboard.press("Alt+Shift+P")
        await expect(page.get_by_text("The vault is locked.")).to_be_visible()
        await page.locator(".nyx-vault input[type=password]").fill("not-the-master-password")
        await page.get_by_role("button", name="unlock").click()
        await expect(page.get_by_text("wrong master password")).to_be_visible(timeout=20000)
        await page.locator(".nyx-vault input").first.fill(MASTER)
        await page.get_by_role("button", name="unlock").click()
        await expect(page.locator(".nyx-vault-row")).to_have_count(3, timeout=20000)
        # change the master password, then only the new one works
        await page.get_by_role("button", name="change master password").click()
        await prompt(page, MASTER)
        await prompt(page, NEW_MASTER)
        await prompt(page, NEW_MASTER)
        await expect(page.locator(".nyx-toast", has_text="master password changed")).to_be_visible(timeout=30000)
        await page.get_by_role("button", name="lock").click()
        await page.locator(".nyx-vault input[type=password]").fill(MASTER)
        await page.get_by_role("button", name="unlock").click()
        await expect(page.get_by_text("wrong master password")).to_be_visible(timeout=20000)
        await page.locator(".nyx-vault input").first.fill(NEW_MASTER)
        await page.get_by_role("button", name="unlock").click()
        await expect(page.locator(".nyx-vault-row")).to_have_count(3, timeout=20000)
        shots = Path(__file__).resolve().parent.parent / ".pytest_data" / "shots" / "vault"
        shots.mkdir(parents=True, exist_ok=True)
        await page.screenshot(path=str(shots / "vault.png"))
        # the AI never saw any of it
        assert not any(SECRET in json.dumps(r) or MASTER in json.dumps(r) for r in await mock.requests())
        assert not problems, problems
    finally:
        await context.close()
