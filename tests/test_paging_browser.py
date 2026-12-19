"""Paging of the built-in browser's lists and the password vault: every row once and in order, a constant number of SQL
queries, no long columns in a list, clean errors for bad cursors, complete exports, an all-or-nothing re-key over several
batches - and, in a real browser, the rows of later pages (scrolling, menus, shortcuts) and a vault that opens completely
or not at all."""

from __future__ import annotations

import base64
import json
import logging
import os
from contextlib import contextmanager

import pytest

from tests.helpers import queries

MASTER = "Harbor-Violet-Compass-3141!"
IGNORED = ("img.icons8.com", "favicon")
TABLES = ("browser_visits", "browser_bookmarks", "browser_downloads", "browser_reading_list", "browser_sites", "browser_components",
          "vault_entries", "vault_meta")

VISITS = """INSERT INTO browser_visits (url, title, site, visits, first_visit, last_visit)
    SELECT 'https://visit.example/' || i, CASE WHEN i % 3 = 0 THEN 'Needle page ' ELSE 'page ' END || i, 'visit.example', 1, now(),
           now() - (i / 4) * interval '1 minute' FROM generate_series(1, $1::int) i"""
DOWNLOADS = """INSERT INTO browser_downloads (url, kind, filename, mime, size, status, progress, rel_path, error, created_at, updated_at)
    SELECT 'https://files.example/' || i, 'file', 'file-' || i || '.pdf', 'application/pdf', 10, CASE WHEN i % 40 = 0 THEN 'downloading' ELSE 'failed' END,
           5, '', '', now() - (i / 4) * interval '1 minute', now() FROM generate_series(1, $1::int) i"""
BOOKMARKS = """INSERT INTO browser_bookmarks (url, title, folder, summary, position, created_at, updated_at)
    SELECT 'https://mark.example/' || i, 'mark ' || i, CASE WHEN i % 4 = 0 THEN '' ELSE 'folder ' || (i % 4) END, repeat('s', 5000), 0,
           now() - (i / 7) * interval '1 minute', now() FROM generate_series(1, $1::int) i"""
READING = """INSERT INTO browser_reading_list (url, title, site, excerpt, words, minutes, markdown, text, copy_hash, copy_bytes, truncated,
                                  summary, progress, scroll, added_at, saved_at, read_at, updated_at)
    SELECT 'https://read.example/' || i, CASE WHEN i % 3 = 0 THEN 'Needle story ' ELSE 'story ' END || i, 'read.example', '', 100 + i % 9, 1,
           'MARKDOWN COPY', 'TEXT COPY', '', 2, false, CASE WHEN i = 1 THEN repeat('long summary ', 300) ELSE '' END, 0, 0,
           now() - (i / 4) * interval '1 minute', now(), CASE WHEN i % 2 = 0 THEN now() END, now() FROM generate_series(1, $1::int) i"""


@pytest.fixture(autouse=True)
async def _clean(db, redis):
    async def clean():
        for table in TABLES:
            await db.execute(f"DELETE FROM {table}")
        for pattern in ("nyx:rl:vault*", "nyx:rl:browser*"):
            async for name in redis.scan_iter(match=pattern):
                await redis.delete(name)

    await clean()
    yield
    await clean()


@contextmanager
def statements():
    """The SQL the app runs meanwhile (it lives in this process)."""
    from sqlalchemy import event

    from neuronyx.db import get_engine

    seen: list[str] = []

    def note(_conn, _cursor, statement, *_rest):
        seen.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


async def walk(client, path: str, key: str, limit: int = 50, **params) -> list[dict]:
    """Every row of a paged list; each page must cost the same number of queries and only the last one may be short."""
    rows, costs, cursor = [], set(), None
    while True:
        resp = await client.get(path, params={**params, "limit": limit, **({"cursor": cursor} if cursor else {})})
        assert resp.status_code == 200, resp.text
        page = resp.json()
        rows += page[key]
        costs.add(queries(resp))
        cursor = page["next_cursor"]
        if cursor is None:
            assert len(page[key]) <= limit and len(costs) == 1 and costs.pop() <= 2
            return rows
        assert len(page[key]) == limit and len(rows) < 5000


async def ids(db, sql: str) -> list[int]:
    return [row["id"] for row in await db.fetch(sql)]


# ----------------------------------------------------------------------- lists
async def test_history_pages_and_search(client, db):
    await db.execute(VISITS, 130)
    expected = await ids(db, "SELECT id FROM browser_visits ORDER BY last_visit DESC, id DESC")
    for limit in (7, 50, 130, 200):
        assert [v["id"] for v in await walk(client, "/api/browser/history", "visits", limit)] == expected
    found = await walk(client, "/api/browser/history", "visits", 10, q="NEEDLE")
    assert len(found) == 43 and all(v["title"].startswith("Needle") for v in found)
    assert await walk(client, "/api/browser/history", "visits", q="100%") == []  # plain text, not a wildcard


async def test_downloads_pages_and_the_poll_for_running_ones(client, db):
    await db.execute(DOWNLOADS, 130)
    expected = await ids(db, "SELECT id FROM browser_downloads ORDER BY created_at DESC, id DESC")
    assert [d["id"] for d in await walk(client, "/api/browser/downloads", "downloads", 50)] == expected
    running = await walk(client, "/api/browser/downloads", "downloads", 2, active="true")
    assert len(running) == 3 and all(d["active"] for d in running)
    one = await client.get(f"/api/browser/downloads/{expected[-1]}")
    assert one.json()["id"] == expected[-1] and queries(one) == 1
    assert (await client.get("/api/browser/downloads/999999")).status_code == 404


async def test_reading_list_pages_in_both_orders(client, db):
    await db.execute(READING, 130)
    orders = {"newest": "added_at DESC, id DESC", "shortest": "words, added_at DESC, id DESC"}
    path = "/api/browser/reading-list"
    with statements() as sql:
        for sort, order in orders.items():
            expected = await ids(db, f"SELECT id FROM browser_reading_list ORDER BY {order}")
            for limit in (9, 50):
                assert [i["id"] for i in await walk(client, path, "items", limit, sort=sort)] == expected
    assert sql and not any("markdown" in s or "browser_reading_list.text" in s for s in sql)  # never the offline copies
    unread = await walk(client, path, "items", 20, view="unread", q="needle", sort="shortest")
    assert len(unread) == 22 and not any(i["read"] for i in unread)
    long_one = next(i for i in await walk(client, path, "items") if i["summary"])
    assert long_one["summary_cut"] and len(long_one["summary"]) == 1500  # the list has the beginning, the item all of it
    assert len((await client.get(f"{path}/{long_one['id']}")).json()["summary"]) == 3900
    other = (await client.get(path, params={"limit": 5, "sort": "newest"})).json()["next_cursor"]
    assert (await client.get(path, params={"limit": 5, "sort": "shortest", "cursor": other})).status_code == 400


async def test_bookmark_pages_folders_and_lookup(client, db):
    await db.execute(BOOKMARKS, 130)
    path = "/api/browser/bookmarks"
    expected = await ids(db, "SELECT id FROM browser_bookmarks ORDER BY folder, position, created_at, id")
    with statements() as sql:
        for limit in (9, 50):
            assert [b["id"] for b in await walk(client, path, "bookmarks", limit)] == expected
    lists = [s for s in sql if "FROM browser_bookmarks" in s]
    assert lists and not any("browser_bookmarks.summary" in s.replace("left(browser_bookmarks.summary", "") for s in lists)  # only its beginning
    bar = (await client.get(path, params={"folder": "", "limit": 14})).json()
    assert len(bar["bookmarks"]) == 14 and bar["next_cursor"] and {b["folder"] for b in bar["bookmarks"]} == {""}
    assert len(await walk(client, path, "bookmarks", 10, folder="folder 2")) == 33
    assert {b["title"] for b in await walk(client, path, "bookmarks", 1, q="MARK 13")} == {"mark 13", "mark 130"}
    assert await walk(client, f"{path}/folders", "folders", 2) == ["folder 1", "folder 2", "folder 3"]
    assert (await client.get(f"{path}/folders")).json()["total"] == 130
    known = await client.post(f"{path}/lookup", json={"url": "https://mark.example/77"})
    assert known.json()["bookmark"]["title"] == "mark 77" and queries(known) == 1
    assert (await client.post(f"{path}/lookup", json={"url": "https://mark.example/nope"})).json() == {"bookmark": None}
    assert (await client.post(f"{path}/lookup", json={"url": "javascript:alert(1)"})).status_code == 400


async def test_the_bookmark_export_is_complete_and_read_in_batches(client, db):
    await db.execute(BOOKMARKS, 1130)
    expected = [r["title"] for r in await db.fetch("SELECT title FROM browser_bookmarks ORDER BY folder, position, created_at, id")]
    resp = await client.get("/api/browser/bookmarks/export")
    titles = [line.rpartition('">')[2].removesuffix("</A>") for line in resp.text.splitlines() if "<A HREF" in line]
    assert titles == expected and queries(resp) == 3  # 500 + 500 + 130
    assert resp.text.count("<DL><p>") == resp.text.count("</DL><p>") == 5 and resp.text.count("<H3") == 4
    await db.execute("DELETE FROM browser_bookmarks")
    again = await client.post("/api/browser/bookmarks/import", files={"file": ("b.html", resp.text.encode(), "text/html")})
    assert again.json() == {"added": 1130, "updated": 0, "total": 1130}
    assert await db.fetchval("SELECT count(*) FROM browser_bookmarks WHERE folder = 'folder 3'") == 282


async def test_blocker_components_are_paged_and_exported_in_batches(client, db):
    await db.execute("INSERT INTO browser_sites (site, allow_ads, dark, updated_at) SELECT 's' || i || '.example', true, '', now() FROM generate_series(1, 620) i")
    await db.execute("""INSERT INTO browser_components (site, selector, note, created_at)
        SELECT CASE WHEN i <= 120 THEN 'busy.example' ELSE 's' || i || '.example' END, '.ad-' || i, '', now() FROM generate_series(1, 700) i""")
    first = (await client.get("/api/browser/sites/www.busy.example")).json()
    assert first["site"] == "busy.example" and len(first["components"]) == 50 and first["next_cursor"]
    rows = await walk(client, "/api/browser/sites/busy.example/components", "components")
    assert [r["selector"] for r in rows] == [f".ad-{i}" for i in range(1, 121)] and rows[:50] == first["components"]
    exported = (await client.get("/api/browser/blocker/export")).json()
    assert len({s["site"] for s in exported["sites"]}) == len(exported["sites"]) == 620
    assert {c["selector"] for c in exported["components"]} == {f".ad-{i}" for i in range(1, 701)} and len(exported["components"]) == 700


@pytest.mark.parametrize("path", [
    "/api/browser/history", "/api/browser/downloads", "/api/browser/bookmarks", "/api/browser/bookmarks/folders", "/api/browser/reading-list",
    "/api/browser/sites/busy.example/components", "/api/vault/entries",
])
async def test_bad_cursors_and_limits(client, path):
    if path.startswith("/api/vault"):
        assert (await client.get(path)).status_code == 409  # no vault yet
        await client.post("/api/vault/setup", json=setup_body())
    foreign = base64.urlsafe_b64encode(json.dumps(["", "not", "a", "position"]).encode()).decode()
    for cursor in ("broken", foreign):
        assert (await client.get(path, params={"cursor": cursor})).status_code == 400, cursor
    for params in ({"limit": 201}, {"limit": 0}, {"cursor": "x" * 1300}):
        assert (await client.get(path, params=params)).status_code == 422, params
    assert (await client.get(path)).status_code == 200


# ----------------------------------------------------------------------- vault
def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def sealed(size: int = 64) -> dict:
    return {"iv": b64(os.urandom(12)), "ct": b64(os.urandom(size))}


def setup_body(**extra) -> dict:
    return {"iterations": 600_000, "salt": b64(os.urandom(16)), "check": sealed(48), **extra}


async def test_a_big_vault_is_paged_and_rekeyed_in_one_transaction(client, db):
    vault = setup_body()
    key = {"X-Vault-Key": vault["salt"]}
    await client.post("/api/vault/setup", json=vault)
    stored = (await client.post("/api/vault/entries/batch", json={"entries": [sealed() for _ in range(1130)]}, headers=key)).json()["entries"]
    first = await client.get("/api/vault")
    assert len(first.json()["entries"]) == 200 and queries(first) == 2
    assert len((await client.get("/api/vault?limit=1")).json()["entries"]) == 1  # "is there a vault?"
    rows = await walk(client, "/api/vault/entries", "entries", 200)
    assert [(r["id"], r["iv"], r["ct"]) for r in rows] == [(s["id"], s["iv"], s["ct"]) for s in stored]
    assert rows[:200] == first.json()["entries"]
    cursor = first.json()["next_cursor"]
    known = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    assert known == [first.json()["meta"]["updated_at"], rows[199]["id"]]  # it shows up in access logs: a date and a row number

    async def dump():
        return [tuple(r) for r in await db.fetch("SELECT id, iv, ct FROM vault_entries ORDER BY id")]

    before, old_meta = await dump(), first.json()["meta"]
    fresh = [{"id": r["id"], **sealed(70)} for r in rows]
    for wrong in (fresh[:-1], [*fresh, {"id": fresh[-1]["id"] + 1, **sealed()}], [*fresh[:-1], {"id": 2**40, **sealed()}]):  # one missing, one too many, another id
        assert (await client.post("/api/vault/rekey", json=setup_body(entries=wrong), headers=key)).status_code == 409
    assert await dump() == before and (await client.get("/api/vault")).json()["meta"] == old_meta
    assert (await client.get("/api/vault/entries", params={"cursor": cursor})).status_code == 200

    body = setup_body(entries=fresh)
    with statements() as sql:
        resp = await client.post("/api/vault/rekey", json=body, headers=key)
    assert resp.status_code == 200 and set(resp.json()) == {"configured", "meta", "rekeyed"} and resp.json()["rekeyed"] == 1130
    assert resp.json()["meta"]["salt"] == body["salt"] and resp.json()["meta"]["updated_at"] != old_meta["updated_at"]
    assert not any(s.startswith("SELECT") and ("vault_entries.ct" in s or "vault_entries.iv" in s) for s in sql)  # only the ids were read
    assert sum(s.startswith("UPDATE vault_entries") for s in sql) == 3  # 500 + 500 + 130
    assert await dump() == [(e["id"], e["iv"], e["ct"]) for e in fresh]
    # a browser that was still loading the old vault cannot go on with the new one
    assert (await client.get("/api/vault/entries", params={"cursor": cursor})).status_code == 400


@contextmanager
def log_lines():
    """Everything the app and its web server write to the log meanwhile, tracebacks included."""
    lines: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(handler.format(record))
    loggers = [logging.getLogger(name) for name in (None, "uvicorn", "uvicorn.access")]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield lines
    finally:
        for logger in loggers:
            logger.removeHandler(handler)


async def test_a_rekey_that_fails_half_way_changes_nothing_and_logs_no_ciphertext(client, db):
    vault = setup_body()
    key = {"X-Vault-Key": vault["salt"]}
    await client.post("/api/vault/setup", json=vault)
    rows = (await client.post("/api/vault/entries/batch", json={"entries": [sealed() for _ in range(700)]}, headers=key)).json()["entries"]
    before = [tuple(r) for r in await db.fetch("SELECT id, ct FROM vault_entries ORDER BY id")]
    fresh = [{"id": r["id"], **sealed()} for r in rows]
    await db.execute("CREATE FUNCTION vault_test() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'the disk is full'; END $$")
    await db.execute(f"CREATE TRIGGER vault_test BEFORE UPDATE ON vault_entries FOR EACH ROW WHEN (NEW.id = {rows[600]['id']}) EXECUTE FUNCTION vault_test()")
    try:
        with log_lines() as log, statements() as sql:
            resp = await client.post("/api/vault/rekey", json=setup_body(entries=fresh), headers=key)
    finally:
        await db.execute("DROP FUNCTION vault_test() CASCADE")
    assert resp.status_code == 500 and sum(s.startswith("UPDATE vault_entries") for s in sql) == 2  # the first batch was written already
    assert [tuple(r) for r in await db.fetch("SELECT id, ct FROM vault_entries ORDER BY id")] == before
    text = "\n".join(log)
    assert "the disk is full" in text and "UPDATE vault_entries" in text
    assert not any(e["ct"][:24] in text or e["iv"] in text for e in fresh)


# ------------------------------------------------------------- in a real browser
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


@pytest.fixture
async def page(browser, client, app_url):
    """A signed-in page (reader mode, UTC). Any console error or CSP violation fails the test."""
    from neuronyx.config import get_settings

    settings = get_settings()
    old, settings.browser_engine = settings.browser_engine, "reader"
    context = await browser.new_context(viewport={"width": 1400, "height": 900}, color_scheme="dark", timezone_id="UTC")
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    page.problems = []
    page.on("console", lambda msg: page.problems.append(msg.text) if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: page.problems.append(f"pageerror: {err}"))
    await page.add_init_script("document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective));")
    try:
        yield page
        assert not page.problems, page.problems
    finally:
        settings.browser_engine = old
        await context.close()


async def scroll_to_the_end(page, rows, count: int) -> None:
    """The next page loads when the end of the list comes into view."""
    from playwright.async_api import expect

    while (have := await rows.count()) < count:
        await page.eval_on_selector("#web-scroll", "el => { el.scrollTop = el.scrollHeight; }")
        await expect(rows).not_to_have_count(have)
    await expect(rows).to_have_count(count)


async def choose(page, row, name: str) -> None:
    """An entry of the row's context menu (which closes when the list still moves)."""
    await row.scroll_into_view_if_needed()
    await page.evaluate("() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => requestAnimationFrame(done))))")
    await row.click(button="right")
    await page.get_by_role("menuitem", name=name).click()


async def titles(rows) -> list[str]:
    return await rows.evaluate_all("els => els.map((el) => el.dataset.title)")


async def open_list(page, app_url, key: str) -> None:
    await page.goto(f"{app_url}/browser")
    await page.wait_for_selector(".nyx-web-home")
    await page.keyboard.press(key)


@pytest.mark.e2e
async def test_scrolling_the_history_brings_in_older_visits(page, app_url, db):
    from playwright.async_api import expect

    # 49 today, 50 yesterday, 31 the day before: both older days begin in one page and go on in the next
    await db.execute("""INSERT INTO browser_visits (url, title, site, visits, first_visit, last_visit)
        SELECT 'https://visit.example/' || i, 'visit ' || i, 'visit.example', 1, now(),
               date_trunc('day', now(), 'UTC') - (i / 50) * interval '1 day' + (200 - i) * interval '1 second' FROM generate_series(1, 130) i""")
    rows = page.locator(".nyx-web-hrow")
    await open_list(page, app_url, "h")
    await expect(rows).to_have_count(50)
    await scroll_to_the_end(page, rows, 130)
    assert await titles(rows) == [f"visit {i}" for i in range(1, 131)]
    headings = await page.locator("#web-history-list h2").all_text_contents()
    assert len(headings) == 3 and headings[:2] == ["Today", "Yesterday"]
    assert await page.locator("#web-history-list ul").evaluate_all("els => els.map((el) => el.children.length)") == [49, 50, 31]
    await expect(page.locator(".nyx-pager")).to_be_hidden()  # that was all

    # the menu of a row from the third page; the list stays as it is around it
    await choose(page, rows.nth(119), "delete from history")
    await expect(rows).to_have_count(129)
    assert await db.fetchval("SELECT count(*) FROM browser_visits WHERE title = 'visit 120'") == 0
    # to another tab and back: still all pages, at the same place
    place = await page.eval_on_selector("#web-scroll", "el => el.scrollTop")
    await page.keyboard.press("Alt+n")
    await page.wait_for_selector(".nyx-web-home")
    async with page.expect_response(lambda r: "/api/browser/history?" in r.url and "cursor=" in r.url):  # the pages are brought up to date
        await page.locator(".nyx-web-tab").first.click()
    await page.wait_for_load_state("networkidle")
    await expect(rows).to_have_count(129)
    assert place > 3000 and abs(await page.eval_on_selector("#web-scroll", "el => el.scrollTop") - place) < 3
    # the search covers every visit, not only what is loaded
    await page.reload()
    await expect(rows).to_have_count(50)
    await page.fill("input[aria-label='search history']", "VISIT 13")
    await expect(rows).to_have_count(2)
    assert await titles(rows) == ["visit 13", "visit 130"]


@pytest.mark.e2e
async def test_bookmarks_beyond_the_first_page(page, client, app_url, db):
    from playwright.async_api import expect

    from tests.conftest import MOCK

    await db.execute(BOOKMARKS, 520)  # 130 in the bar, 130 in each of three folders
    await client.post("/api/browser/bookmarks", json={"url": f"{MOCK}/web/second", "title": "Follow-up", "folder": "folder 3"})
    rows = page.locator(".nyx-web-brow")
    await open_list(page, app_url, "Shift+B")
    await expect(rows).to_have_count(50)
    await expect(page.locator("#web-bar a.nyx-web-mark")).to_have_count(14)
    await expect(page.locator(".nyx-web-head")).to_contain_text("521 bookmark(s)")
    await scroll_to_the_end(page, rows, 521)
    assert await page.locator("#web-marks-list h2").all_text_contents() == ["Bookmarks bar", "folder 1", "folder 2", "folder 3"]

    # rename one from a later page: it changes where it is, all pages stay
    row = rows.nth(300)
    name = await row.get_attribute("data-title")
    await row.get_by_role("button", name="edit").click()
    await page.fill(".nyx-modal input[aria-label='bookmark name']", "Renamed")
    await page.get_by_role("button", name="save", exact=True).click()
    await expect(rows.nth(300)).to_have_attribute("data-title", "Renamed")
    await expect(rows.nth(300)).to_be_in_viewport()
    await expect(rows).to_have_count(521)
    assert await db.fetchval("SELECT count(*) FROM browser_bookmarks WHERE title = $1", name) == 0
    await rows.nth(300).get_by_role("button", name="delete bookmark").click()
    await expect(rows).to_have_count(520)

    # the folder menu shows the first hundred, and the way to the rest
    await page.get_by_role("button", name="▸ folder 2").click()
    await expect(page.locator(".nyx-menu-item")).to_have_count(101)
    await page.get_by_role("menuitem", name="show the whole folder").click()
    await expect(page.locator("#web-marks-list h2")).to_have_text(["folder 2"])
    await scroll_to_the_end(page, rows, 129)
    await page.select_option("select[aria-label='folder']", label="all folders")
    await page.fill("input[aria-label='search bookmarks']", "follow")
    await expect(rows).to_have_count(1)

    # the star knows a bookmark that was never loaded into the page
    await page.fill("#web-address", f"{MOCK}/web/second")
    await page.keyboard.press("Enter")
    await expect(page.locator("#web-star")).to_have_text("★")
    await expect(page.locator("#web-star")).to_have_attribute("title", "edit bookmark (B) · bookmarked in folder 3")
    await page.keyboard.press("b")
    await expect(page.locator("#web-star")).to_have_text("☆")
    assert await db.fetchval("SELECT count(*) FROM browser_bookmarks WHERE title = 'Follow-up'") == 0


@pytest.mark.e2e
async def test_the_reading_list_beyond_the_first_page(page, app_url, db):
    from playwright.async_api import expect

    await db.execute(READING, 130)  # 65 unread, 65 read
    rows = page.locator(".nyx-web-rrow")
    await open_list(page, app_url, "Shift+L")
    await expect(rows).to_have_count(50)
    await expect(page.locator("#web-rl-count")).to_have_text("65")
    # the keyboard walks on into the next page
    await rows.nth(49).focus()
    await page.keyboard.press("ArrowDown")
    await expect(rows).to_have_count(65)
    await expect(rows.nth(50)).to_be_focused()
    # a selection over two pages, one action for both; the others stay loaded
    chosen = [await rows.nth(i).get_attribute("data-id") for i in (2, 60)]
    for index in (2, 60):
        await rows.nth(index).locator("input[type=checkbox]").check()
    await expect(page.locator("#web-rl-bulk")).to_contain_text("2 selected")
    await page.locator("#web-rl-bulk").get_by_role("button", name="mark read").click()
    await expect(rows).to_have_count(63)
    await expect(page.locator("#web-rl-count")).to_have_text("63")
    assert await db.fetchval("SELECT count(*) FROM browser_reading_list WHERE read_at IS NOT NULL AND id = ANY($1::int[])", [int(i) for i in chosen]) == 2
    # another order starts over; a long summary is completed when it is opened
    await page.click("#web-reading button[data-view='all']")
    await page.select_option("select[aria-label='sort']", "shortest")
    await expect(rows.first).to_have_attribute("data-title", "Needle story 9")
    await page.fill("input[aria-label='search the reading list']", "long summary")
    await expect(rows).to_have_count(1)
    await rows.locator("summary").click()
    await page.wait_for_function("() => document.querySelector('.nyx-web-rsum .nyx-md').textContent.trim().length > 3800")


@pytest.mark.e2e
async def test_the_download_poll_does_not_fetch_the_loaded_pages(page, client, app_url, db):
    from playwright.async_api import expect

    await db.execute(DOWNLOADS, 130)  # 40, 80 and 120 are running
    asked: list[str] = []
    page.on("request", lambda request: asked.append(request.url.partition("/api/browser/downloads")[2]) if "/api/browser/downloads" in request.url else None)
    rows = page.locator(".nyx-web-drow")
    await open_list(page, app_url, "Shift+D")
    await expect(page.locator("#web-dl-count")).to_have_text("3")
    await scroll_to_the_end(page, rows, 130)
    last = page.locator(".nyx-web-drow", has_text="file-120.pdf")
    await expect(last.locator(".nyx-badge")).to_have_text("downloading")
    download_id = int(await last.get_attribute("data-id"))
    asked.clear()
    await db.execute("UPDATE browser_downloads SET status = 'stored', progress = 100, rel_path = 'downloads/file-120.pdf' WHERE id = $1", download_id)
    await expect(last.locator(".nyx-badge")).to_have_text("stored", timeout=15000)  # its row in the third page, in place
    await expect(page.locator("#web-dl-count")).to_have_text("2")
    assert set(asked) == {"?active=true&limit=200", f"/{download_id}"} and asked.count(f"/{download_id}") == 1
    await choose(page, last, "remove from the list")
    await expect(rows).to_have_count(129)
    await page.get_by_role("button", name="clear finished").click()
    await expect(rows).to_have_count(2)
    assert await db.fetchval("SELECT count(*) FROM browser_downloads") == 2


def vault_content(password: str, logins: list[dict]) -> tuple[dict, list[dict]]:
    """What the browser would send: the settings and the sealed logins."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    salt = os.urandom(16)
    key = AESGCM(PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=600_000).derive(password.encode()))

    def seal(value) -> dict:
        iv = os.urandom(12)
        return {"iv": b64(iv), "ct": b64(key.encrypt(iv, json.dumps(value).encode(), None))}

    return {"iterations": 600_000, "salt": b64(salt), "check": seal({"check": "neuronyx-vault-v1"})}, [seal(login) for login in logins]


@pytest.mark.e2e
async def test_a_vault_with_many_logins_opens_completely_or_not_at_all(page, client, app_url, db, tmp_path):
    from playwright.async_api import expect

    logins = [{"title": f"login {i}", "origin": f"https://site{i}.example", "username": f"user{i}", "password": f"made-up-{i}-Pw!", "notes": ""} for i in range(450)]
    settings, entries = vault_content(MASTER, logins)
    assert (await client.post("/api/vault/setup", json=settings)).status_code == 200
    stored = (await client.post("/api/vault/entries/batch", json={"entries": entries}, headers={"X-Vault-Key": settings["salt"]})).json()["entries"]
    rows, field, error = page.locator(".nyx-vault-row"), page.locator(".nyx-vault input").first, page.locator(".nyx-vault .text-bad").first

    async def unlock():
        await field.fill(MASTER)
        await page.get_by_role("button", name="unlock", exact=True).click()

    await page.goto(f"{app_url}/tasks")
    await page.wait_for_load_state("networkidle")
    await page.keyboard.press("Alt+Shift+P")
    await expect(page.get_by_text("The vault is locked.")).to_be_visible()

    calls = []

    async def later_pages(route):
        calls.append(route.request.url)
        if len(calls) == 2:  # the third page of the first attempt
            await route.fulfill(status=503, json={"detail": "the database is busy"})
            return
        if len(calls) == 3:  # second attempt: another device re-encrypts the vault between the first and the second page
            changed, again = vault_content(MASTER, logins)
            body = {**changed, "entries": [{"id": s["id"], **entry} for s, entry in zip(stored, again)]}
            assert (await client.post("/api/vault/rekey", json=body, headers={"X-Vault-Key": settings["salt"]})).status_code == 200
        await route.continue_()

    await page.route("**/api/vault/entries?*", later_pages)
    for message in ("the database is busy", "the vault was changed on another device meanwhile - try again"):
        await unlock()
        await expect(error).to_have_text(message, timeout=20000)
        await expect(page.get_by_text("The vault is locked.")).to_be_visible()  # not 400 logins that look like all of them
        await expect(rows).to_have_count(0)
    assert len(calls) == 3 and len(page.problems) == 2 and all("Failed to load resource" in p for p in page.problems), page.problems
    page.problems.clear()

    # now everything
    await unlock()
    await expect(rows).to_have_count(450, timeout=20000)
    await expect(page.locator(".nyx-vault-row.is-broken")).to_have_count(0)
    await page.fill(".nyx-vault input[type=search]", "user449")
    await expect(rows).to_have_count(1)
    async with page.expect_download() as download:
        await page.get_by_role("button", name="encrypted backup").click()
    await (await download.value).save_as(str(tmp_path / "backup.json"))
    backup = json.loads((tmp_path / "backup.json").read_text(encoding="utf-8"))
    assert [e["id"] for e in backup["entries"]] == [s["id"] for s in stored]

    # a new master password: every login re-encrypted, and all of them there afterwards
    await page.get_by_role("button", name="change master password").click()
    for answer in (MASTER, MASTER + "2", MASTER + "2"):
        await page.fill(".nyx-modal input", answer)
        await page.keyboard.press("Enter")
    await expect(page.locator(".nyx-toast", has_text="master password changed")).to_be_visible(timeout=30000)
    await page.reload()
    await page.wait_for_load_state("networkidle")
    await page.keyboard.press("Alt+Shift+P")
    await field.fill(MASTER + "2")
    await page.get_by_role("button", name="unlock", exact=True).click()
    await expect(rows).to_have_count(450, timeout=20000)
    await expect(page.locator(".nyx-vault-row.is-broken")).to_have_count(0)
