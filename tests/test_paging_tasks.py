"""Cursor paging of the tasks workspace, the planner history, notifications and pending proposals.

Every list: all rows once and in order (ties included), the same number of queries on every page, no long text or big
JSON on the wire, filters in SQL, 400 for a broken cursor and 422 for a limit that is too large. The browser tests fail
on any console error, uncaught page error or CSP / Trusted Types violation.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from neuronyx.core.paging import encode_cursor
from neuronyx.models import EMBED_DIM
from tests.helpers import queries

NOW = datetime(2030, 1, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)  # in the future: no reminder goes off during a test
IGNORED = ("img.icons8.com", "favicon")
LONG = "".join(f"line {i}: äöü € \U0001f680\n" for i in range(400))  # ~8,000 characters, not all of them ASCII
LISTS = ["/api/todos", "/api/notes", "/api/reminders", "/api/plans", "/api/notifications", "/api/actions/pending"]


# ------------------------------------------------------------------- helpers
async def walk(client, path: str, key: str, limit: int, **filters) -> list[dict]:
    items, cursor, cost = [], None, set()
    while True:
        params = {**filters, "limit": limit, **({"cursor": cursor} if cursor else {})}
        resp = await client.get(path, params=params)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data[key]) <= limit
        items += data[key]
        cost.add(queries(resp))
        cursor = data["next_cursor"]
        if cursor is None:
            assert len(cost) == 1, f"the query count changes from page to page: {cost}"
            return items
        assert len(data[key]) == limit, "only the last page may be short"


def ids(items: list[dict]) -> list:
    return [item["id"] for item in items]


async def ordered(db, sql: str) -> list:
    return [row["id"] for row in await db.fetch(sql)]


@contextmanager
def statements(table: str):
    """The SELECTs the app sends for a list (it runs in this process): shows which columns are NOT read."""
    from neuronyx.db import get_engine

    seen: list[str] = []

    def record(_conn, _cursor, sql, *_rest) -> None:
        if f"FROM {table}" in sql and sql.startswith("SELECT") and "FOR UPDATE" not in sql and "count(" not in sql:
            seen.append(sql)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def seed_todos(db, count: int, done_every: int = 5) -> None:
    await db.execute("DELETE FROM todos")
    await db.executemany(
        "INSERT INTO todos (title, notes, done, priority, due_at, source, position, created_at) VALUES ($1, '', $2, $3, $4, 'user', 0, now())",
        [(f"todo {i:03}", bool(done_every) and i % done_every == 0, 1 + i % 3, None if i % 4 == 0 else NOW + timedelta(days=i % 6))
         for i in range(count)])


async def seed_notes(db, count: int, bodies: dict[int, str] | None = None) -> None:
    """With a vector: the embedding worker leaves them alone."""
    await db.execute("DELETE FROM notes")
    await db.executemany(
        f"INSERT INTO notes (title, body, pinned, created_at, updated_at, embedding) VALUES ($1, $2, $3, $4, $4, array_fill(0.1::real, ARRAY[{EMBED_DIM}])::vector)",
        [(f"note {i:03}", (bodies or {}).get(i, f"text {i}"), i % 9 == 0, NOW - timedelta(minutes=i // 4)) for i in range(count)])


async def seed_plans(db, count: int) -> None:
    await db.execute("DELETE FROM plans")
    await db.executemany(
        "INSERT INTO plans (kind, title, request, output, status, created_at) VALUES ($1, $2, $3, $4, 'done', $5)",
        [(("trip", "study", "event")[i % 3], f"plan {i:03}", json.dumps({"notes": "r" * 4000}), f"## Plan\n\n{i}  " + "text " * 4000, NOW - timedelta(minutes=i // 4))
         for i in range(count)])


async def seed_notifications(db, count: int, read_every: int = 0) -> None:
    await db.execute("DELETE FROM notifications")
    await db.executemany(
        "INSERT INTO notifications (kind, title, body, link, read, created_at) VALUES ('success', $1, 'done', '/jobs', $2, now())",
        [(f"job {i:03} finished", bool(read_every) and i % read_every == 0) for i in range(count)])


async def seed_actions(db, count: int) -> None:
    await db.execute("DELETE FROM actions")
    await db.executemany(
        "INSERT INTO actions (id, kind, status, title, request_text, params, preview, result, source, created_at)"
        " VALUES ($1, 'todo.add', $2, $3, $4, $5, $6, '{}', 'chat', $7)",
        [(f"{i:032x}", "proposed" if i % 10 else "accepted", f"proposal {i:03}", "q" * 3000, json.dumps({"p": "p" * 3000}),
          json.dumps({"title": f"proposed task {i:03}", "priority": 1, "filler": "v" * 50_000}), NOW - timedelta(minutes=i // 3)) for i in range(count)])


@pytest.fixture(autouse=True)
async def _leave_nothing_behind(db):
    yield
    for table in ("todos", "notes", "reminders", "plans", "notifications", "actions"):
        await db.execute(f"DELETE FROM {table}")


# --------------------------------------------------------------------- lists
async def test_todos_every_row_once_in_order(client, db):
    await seed_todos(db, 130)
    order = "ORDER BY done, priority, due_at IS NULL, due_at, id DESC"
    for show, where in (("all", ""), ("open", "WHERE NOT done"), ("done", "WHERE done")):
        expected = await ordered(db, f"SELECT id FROM todos {where} {order}")
        for limit in (7, 50, 200):
            assert ids(await walk(client, "/api/todos", "todos", limit, show=show)) == expected, (show, limit)
    first = (await client.get("/api/todos")).json()
    assert len(first["todos"]) == 50 and first["next_cursor"], "50 rows unless asked otherwise"


async def test_todos_changed_between_two_pages(client, db):
    await seed_todos(db, 60, done_every=0)
    expected = await ordered(db, "SELECT id FROM todos ORDER BY priority, due_at IS NULL, due_at, id DESC")
    first = (await client.get("/api/todos?limit=25")).json()
    assert (await client.patch(f"/api/todos/{expected[3]}", json={"done": True})).json()["done"]
    assert (await client.delete(f"/api/todos/{expected[24]}")).status_code == 200  # the row the cursor points at
    rest = await client.get("/api/todos", params={"limit": 200, "cursor": first["next_cursor"]})
    assert ids(first["todos"]) + ids(rest.json()["todos"]) == expected, "nothing skipped, nothing twice"


async def test_todo_list_does_not_carry_long_notes(client):
    short = (await client.post("/api/todos", json={"title": "short", "notes": "n" * 500})).json()
    long = (await client.post("/api/todos", json={"title": "long", "notes": "n" * 4000})).json()
    with statements("todos") as sent:
        rows = {t["id"]: t for t in (await client.get("/api/todos")).json()["todos"]}
    assert (rows[short["id"]]["notes"], rows[short["id"]]["notes_truncated"]) == ("n" * 500, False)
    assert (rows[long["id"]]["notes"], rows[long["id"]]["notes_truncated"]) == ("n" * 500, True)
    assert len(sent) == 1 and sent[0].count("todos.notes") == 1 and "left(todos.notes" in sent[0]
    whole = (await client.get(f"/api/todos/{long['id']}")).json()
    assert whole["notes"] == "n" * 4000 and not whole["notes_truncated"]
    assert (await client.get("/api/todos/999999")).status_code == 404


async def test_clear_done_removes_all_of_them_in_batches(client, db, monkeypatch):
    from neuronyx.routers import productivity

    monkeypatch.setattr(productivity, "CLEAR_BATCH", 10)
    await seed_todos(db, 130)
    resp = await client.post("/api/todos/clear-done")
    assert resp.json() == {"removed": 26} and queries(resp) == 7  # 10 + 10 + 6, two statements each, and a look that finds nothing
    assert await db.fetchval("SELECT count(*) FROM todos WHERE done") == 0
    assert await db.fetchval("SELECT count(*) FROM todos") == 104


async def test_notes_every_card_once_and_only_its_start(client, db):
    bodies = {3: "b" * 1200, 4: "b" * 1201, 5: LONG, 61: LONG}
    await seed_notes(db, 70, bodies)
    expected = await ordered(db, "SELECT id FROM notes ORDER BY pinned DESC, updated_at DESC, id DESC")
    for limit in (9, 50, 200):
        assert ids(await walk(client, "/api/notes", "notes", limit)) == expected
    with statements("notes") as sent:
        resp = await client.get("/api/notes?limit=200")
    cards = {n["title"]: n for n in resp.json()["notes"]}
    assert (cards["note 003"]["body"], cards["note 003"]["body_truncated"]) == ("b" * 1200, False)
    assert (cards["note 004"]["body"], cards["note 004"]["body_truncated"]) == ("b" * 1200, True)
    assert (cards["note 061"]["body"], cards["note 061"]["body_truncated"]) == (LONG[:1200], True)
    assert len(sent) == 1 and sent[0].count("notes.body") == 1 and "left(notes.body" in sent[0] and "embedding" not in sent[0]


async def test_a_long_note_keeps_its_text(client, db):
    await seed_notes(db, 60, {55: LONG})
    card = next(n for n in await walk(client, "/api/notes", "notes", 50) if n["title"] == "note 055")
    assert card["body_truncated"] and len(card["body"]) == 1200
    url = f"/api/notes/{card['id']}"
    pinned = (await client.patch(url, json={"pinned": True})).json()  # what the card's menu does
    assert pinned["pinned"] and pinned["body"] == LONG and not pinned["body_truncated"]
    assert await db.fetchval("SELECT embedding IS NOT NULL FROM notes WHERE id = $1", card["id"]), "the text did not change"
    whole = (await client.get(url)).json()
    assert whole["body"] == LONG
    edited = (await client.patch(url, json={"title": "renamed", "body": whole["body"] + "the end"})).json()  # what the editor does
    assert edited["title"] == "renamed" and edited["pinned"]
    assert await db.fetchval("SELECT body FROM notes WHERE id = $1", card["id"]) == LONG + "the end"
    replaced = (await client.put(url, json={"title": " ", "body": "new"})).json()  # PUT still replaces the whole note
    assert (replaced["title"], replaced["body"], replaced["pinned"]) == ("Untitled", "new", False)
    assert (await client.get("/api/notes/999999")).status_code == 404
    assert (await client.patch("/api/notes/999999", json={"pinned": True})).status_code == 404
    assert (await client.patch(url, json={"body": "x" * 100_001})).status_code == 422


async def test_reminders_every_row_once_in_order(client, db):
    await db.execute("DELETE FROM reminders")
    await db.executemany(
        "INSERT INTO reminders (text, remind_at, delivered, created_at) VALUES ($1, $2, $3, now())",
        [(f"reminder {i:03}", (NOW if i % 3 else NOW - timedelta(days=9000)) + timedelta(hours=i // 5), i % 3 == 0) for i in range(120)])
    expected = await ordered(db, "SELECT id FROM reminders ORDER BY delivered, remind_at, id")
    for limit in (7, 50, 200):
        rows = await walk(client, "/api/reminders", "reminders", limit)
        assert ids(rows) == expected
    assert [r["delivered"] for r in rows] == [False] * 80 + [True] * 40, "the ones still to come are first"


async def test_plans_list_never_reads_the_plans_themselves(client, db):
    await seed_plans(db, 70)
    for kind, where in ((None, ""), ("study", "WHERE kind = 'study'")):
        expected = await ordered(db, f"SELECT id FROM plans {where} ORDER BY created_at DESC, id DESC")
        for limit in (9, 50):
            assert ids(await walk(client, "/api/plans", "plans", limit, **({"kind": kind} if kind else {}))) == expected
    with statements("plans") as sent:
        resp = await client.get("/api/plans")
    assert len(sent) == 1 and sent[0].count("plans.output") == 1 and "left(plans.output" in sent[0] and "plans.request" not in sent[0]
    row = resp.json()["plans"][0]
    assert row["output"] == "" and row["snippet"].startswith("## Plan ") and len(row["snippet"]) <= 140 and len(resp.content) < 25_000
    whole = (await client.get(f"/api/plans/{row['id']}")).json()
    assert len(whole["output"]) > 20_000 and whole["request"] and whole["snippet"] == row["snippet"]


async def test_notifications_and_a_poll_that_missed_more_than_a_page(client, db):
    await seed_notifications(db, 130, read_every=4)
    every = await ordered(db, "SELECT id FROM notifications ORDER BY id DESC")
    for limit in (9, 50):
        assert ids(await walk(client, "/api/notifications", "items", limit)) == every
    unread = await ordered(db, "SELECT id FROM notifications WHERE NOT read ORDER BY id DESC")
    assert ids(await walk(client, "/api/notifications", "items", 20, unread=True)) == unread
    last_seen = every[100]
    poll = (await client.get("/api/notifications", params={"after": last_seen, "limit": 8})).json()
    assert ids(poll["items"]) == every[:8] and poll["next_cursor"] and poll["unread"] == len(unread)
    assert ids(await walk(client, "/api/notifications", "items", 8, after=last_seen)) == every[:100], "all that came in since then"
    quiet = (await client.get("/api/notifications", params={"after": every[0]})).json()
    assert quiet["items"] == [] and quiet["next_cursor"] is None
    assert (await client.get("/api/notifications", params={"after": 99999999999})).status_code == 422


async def test_mark_all_read_and_clear_cover_everything(client, db, monkeypatch):
    from neuronyx.routers import notifications

    monkeypatch.setattr(notifications, "BATCH", 50)
    await seed_notifications(db, 130)
    every = await ordered(db, "SELECT id FROM notifications ORDER BY id DESC")

    async def left() -> list:
        return await ordered(db, "SELECT id FROM notifications WHERE NOT read ORDER BY id DESC")

    assert (await client.post("/api/notifications/read", json={"ids": [every[5], every[129]]})).json() == {"ok": True}
    assert await left() == [i for i in every if i not in (every[5], every[129])]
    await client.post("/api/notifications/read", json={"all": True, "up_to": every[2]})  # two came in after the list was loaded
    assert await left() == every[:2]
    assert (await client.delete("/api/notifications")).status_code == 200
    assert await ordered(db, "SELECT id FROM notifications ORDER BY id DESC") == every[:2], "unread ones are never cleared"
    await client.post("/api/notifications/read", json={"all": True})
    assert await left() == [] and (await client.get("/api/notifications")).json()["unread"] == 0


async def test_pending_proposals_without_their_previews(client, db):
    await seed_actions(db, 60)
    expected = await ordered(db, "SELECT id FROM actions WHERE status = 'proposed' ORDER BY created_at DESC, id DESC")
    for limit in (7, 50):
        assert ids(await walk(client, "/api/actions/pending", "actions", limit)) == expected
    with statements("actions") as sent:
        resp = await client.get("/api/actions/pending")
    rows = resp.json()["actions"]
    assert len(rows) == 20 and resp.json()["next_cursor"] and len(resp.content) < 12_000
    assert len(sent) == 1 and not any(f"actions.{name}" in sent[0] for name in ("preview", "params", "result", "request_text"))
    assert rows[0]["title"] and rows[0]["label"] == "To-do" and "preview" not in rows[0]
    whole = (await client.get(f"/api/actions/{rows[0]['id']}")).json()
    assert whole["preview"]["title"].startswith("proposed task") and whole["params"] and whole["request_text"]


@pytest.mark.parametrize("path", LISTS)
async def test_bad_cursor_and_limit(client, path):
    for cursor in ("!!!", "AAAA", encode_cursor(["another", "list"]), encode_cursor([NOW, 1, 2, 3, 4, 5])):
        resp = await client.get(path, params={"cursor": cursor})
        assert resp.status_code == 400, (path, cursor, resp.text)
    for limit in (0, 201, "many"):
        assert (await client.get(path, params={"limit": limit})).status_code == 422, (path, limit)
    assert (await client.get(path, params={"limit": 200})).status_code == 200


# ------------------------------------------------------------------- browser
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


@contextmanager
def no_problems(page):
    problems: list[str] = []
    page.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    page.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    yield
    assert not problems, problems


@pytest.fixture
async def page(browser, client, app_url):
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark", base_url=app_url)
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    page = await context.new_page()
    await page.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));")
    with no_problems(page):
        yield page
        await context.close()


async def to_the_end(items) -> None:
    """In one jump: a wheel can overshoot into the page after the next."""
    await items.evaluate("el => el.nextElementSibling.scrollIntoView({ block: 'end' })")


async def settled(items) -> int:
    """Where the list is scrolled to, once it stopped moving (a scroll event closes open menus)."""
    return await items.evaluate("""el => new Promise((done) => {
        const area = el.parentElement;
        let last = -1;
        const look = () => { if (area.scrollTop === last) done(Math.round(last)); else { last = area.scrollTop; setTimeout(look, 150); } };
        look();
    })""")


async def menu_of(page, items, row):
    await row.scroll_into_view_if_needed()
    await settled(items)
    await row.click(button="right")
    return page.locator(".nyx-menu")


@pytest.mark.e2e
async def test_long_todo_list_in_a_real_browser(page, db):
    from playwright.async_api import expect

    await seed_todos(db, 130, done_every=0)
    await page.goto("/tasks")
    rows, area = page.locator("#todo-list li[data-todo-id]"), page.locator("#todo-list")
    await expect(rows).to_have_count(50)
    await to_the_end(area)
    await expect(rows).to_have_count(100)

    # tick one of the second page: only that row goes, the next one takes its place under the pointer
    target = rows.nth(80)
    await target.scroll_into_view_if_needed()
    todo_id, after = await target.get_attribute("data-todo-id"), await rows.nth(81).get_attribute("data-todo-id")
    scrolled, place = await settled(area), await target.bounding_box()
    assert scrolled > 1000
    await target.locator("input[type=checkbox]").click()
    await expect(page.locator(f"#todo-list li[data-todo-id='{todo_id}']")).to_have_count(0)
    assert await db.fetchval("SELECT done FROM todos WHERE id = $1", int(todo_id))
    assert await settled(area) == scrolled
    moved = await page.locator(f"#todo-list li[data-todo-id='{after}']").bounding_box()
    assert abs(moved["y"] - place["y"]) < 2
    assert await rows.count() == 99

    # a menu on a later page; the new priority gives the row another place: the list reloads as far as it was open
    row = rows.nth(85)
    todo_id = await row.get_attribute("data-todo-id")
    menu = await menu_of(page, area, row)
    scrolled = await settled(area)
    await menu.get_by_role("menuitemcheckbox", name="high").click()
    await expect(rows).to_have_count(100)
    assert await settled(area) == scrolled
    assert await db.fetchval("SELECT priority FROM todos WHERE id = $1", int(todo_id)) == 1

    # "all": a ticked row stays where it is, and is not there twice once the page with the finished ones loads
    await page.click("[data-show='all']")
    await expect(rows).to_have_count(50)
    assert await settled(area) == 0
    first = await rows.nth(0).get_attribute("data-todo-id")
    await rows.nth(0).locator("input[type=checkbox]").click()
    await expect(rows.nth(0).locator("span.line-through")).to_have_count(1)
    assert await rows.nth(0).get_attribute("data-todo-id") == first
    for count in (100, 130):
        await to_the_end(area)
        await expect(rows).to_have_count(count)
    shown = await rows.evaluate_all("els => els.map((el) => el.dataset.todoId)")
    assert len(set(shown)) == 130 and shown.index(first) >= 128, "the finished one moved to the end"


@pytest.mark.e2e
async def test_everyday_use_in_a_real_browser(page, db):
    """Short lists: the forms, the empty states, changes in place, and the keyboard."""
    from playwright.async_api import expect

    for table in ("todos", "reminders", "notes"):
        await db.execute(f"DELETE FROM {table}")
    await page.goto("/tasks")
    todos, reminders, notes = (page.locator(f"#{name}-list") for name in ("todo", "reminder", "note"))
    await expect(todos).to_have_text("all clear ✓")
    await expect(reminders).to_have_text("no reminders")
    await expect(notes).to_have_text("no notes yet")
    await expect(page.locator("#app-main .nyx-pager:visible")).to_have_count(0)

    rows = todos.locator("li[data-todo-id]")
    for count, title in enumerate(("first", "second", "third"), 1):
        await page.fill("#todo-form [name='title']", title)
        await page.keyboard.press("Enter")
        await expect(rows).to_have_count(count)
    await rows.nth(1).click(button="right")
    await page.locator(".nyx-menu").get_by_role("menuitem", name="edit…").click()
    await page.locator(".nyx-modal input").fill("second, edited")
    await page.keyboard.press("Enter")
    await expect(rows.nth(1)).to_contain_text("second, edited")
    await rows.nth(0).locator("input").focus()
    await page.keyboard.press("Space")  # ticked by keyboard: Tab goes on from the same place
    await expect(rows).to_have_count(2)
    await page.keyboard.press("Tab")
    await expect(rows.nth(0).locator("input")).to_be_focused()
    for left in (1, 0):
        await rows.nth(0).locator("input").click()
        await expect(rows).to_have_count(left)
    await expect(todos).to_have_text("all clear ✓")
    await page.click("[data-show='done']")
    await expect(rows).to_have_count(3)
    await page.click("#todo-clear")
    await expect(todos).to_have_text("nothing here")

    await page.fill("#reminder-form [name='text']", "stretch")
    await page.fill("#reminder-form [name='when']", "in 20 minutes")
    await page.keyboard.press("Enter")
    await expect(reminders.locator("li[data-reminder-id]")).to_have_count(1)
    await reminders.get_by_role("button", name="delete").click()
    await expect(reminders).to_have_text("no reminders")

    await page.click("#note-new")
    await page.fill("#note-title", "groceries")
    await page.fill("#note-body", "- oat milk")
    await page.keyboard.press("Control+Enter")
    await expect(notes.locator("li[data-note-id]")).to_have_count(1)
    await expect(notes).to_contain_text("oat milk")
    await notes.get_by_role("button", name="delete note").click()
    await page.locator(".nyx-modal .nyx-btn-danger").click()
    await expect(notes).to_have_text("no notes yet")


@pytest.mark.e2e
async def test_long_notes_in_a_real_browser(page, db):
    from playwright.async_api import expect

    await seed_notes(db, 70, {60: LONG})
    note_id = await db.fetchval("SELECT id FROM notes WHERE title = 'note 060'")
    await page.goto("/tasks")
    cards, area = page.locator("#note-list li[data-note-id]"), page.locator("#note-list")
    await expect(cards).to_have_count(50)
    await to_the_end(area)
    await expect(cards).to_have_count(70)

    card = page.locator(f"#note-list li[data-note-id='{note_id}']")
    menu = await menu_of(page, area, card)
    await menu.get_by_role("menuitem", name="pin").click()
    await expect(card.locator("img[src*='/pin']")).to_have_count(1)
    assert await cards.count() == 70
    assert await db.fetchval("SELECT body FROM notes WHERE id = $1", note_id) == LONG, "pinning from the card keeps the text"

    await card.get_by_role("button", name="edit note").click()
    await expect(page.locator("#note-title")).to_have_value("note 060")
    assert await page.input_value("#note-body") == LONG
    await page.fill("#note-title", "a long note")
    await page.click("#note-save")
    await expect(card.locator("strong")).to_have_text("a long note")
    saved = await db.fetchrow("SELECT body, pinned FROM notes WHERE id = $1", note_id)
    assert saved["body"] == LONG and saved["pinned"]


@pytest.mark.e2e
async def test_planner_history_in_a_real_browser(page, db):
    from playwright.async_api import expect

    await seed_plans(db, 70)
    await page.goto("/planner")
    rows, area = page.locator("#plan-history li[data-plan]"), page.locator("#plan-history")
    await expect(rows).to_have_count(50)
    await to_the_end(area)
    await expect(rows).to_have_count(70)
    last = rows.nth(69)
    title = await last.locator("button span").first.inner_text()
    menu = await menu_of(page, area, last)
    await menu.get_by_role("menuitem", name="open", exact=True).click()
    await expect(page.locator("#plan-title")).to_have_text(title)
    await expect(page.locator("#plan-output")).to_contain_text("text text text")


@pytest.mark.e2e
async def test_notification_burst_in_a_real_browser(page, db):
    from playwright.async_api import expect

    await seed_notifications(db, 1)
    async with page.expect_response(lambda r: "/api/notifications?after=" in r.url):
        await page.goto("/jobs")
    await expect(page.locator(".nyx-toast", has_text="job 000 finished")).to_be_visible()
    await db.executemany("INSERT INTO notifications (kind, title, body, link, read, created_at) VALUES ('success', $1, '', '/jobs', false, now())",
                         [(f"burst {i:02}",) for i in range(60)])
    await page.reload()  # the next poll
    await expect(page.locator(".nyx-toast", has_text="burst")).to_have_count(8)
    rest = page.locator(".nyx-toast", has_text="53 more unread notification(s)")
    await expect(rest).to_be_visible()
    await expect(page.locator("#nyx-bell-count")).to_have_text("61")

    await rest.click()
    items = page.locator(".nyx-modal li[data-note-id]")
    await expect(items).to_have_count(40)
    await expect(page.locator("#nyx-bell-count")).to_be_hidden()
    assert await db.fetchval("SELECT count(*) FROM notifications WHERE NOT read") == 0, "opening the list reads all of them"
    await to_the_end(page.locator(".nyx-modal ul"))
    await expect(items).to_have_count(61)
    await expect(page.locator(".nyx-modal li.border-arch")).to_have_count(61)  # the second page still shows what was new
    await items.nth(60).get_by_role("link").click()
    await expect(page.locator(".nyx-modal")).to_have_count(0)


@pytest.mark.e2e
async def test_pending_proposals_in_a_real_browser(page, db):
    from playwright.async_api import expect

    await seed_actions(db, 27)  # 3 of them are decided already
    await page.goto("/")
    rows = page.locator("#dash-actions .nyx-card")
    await expect(rows).to_have_count(20)
    await page.locator("#dash-actions + .nyx-pager button").click()
    await expect(rows).to_have_count(24)
    await rows.nth(23).get_by_role("button", name="review").click()
    popup = page.locator(".nyx-popup")
    title = await popup.locator("input[data-edit='title']").input_value()
    assert title.startswith("proposed task"), "the popup has the preview the list left out"
    await popup.get_by_role("button", name="accept").click()
    await expect(popup.locator(".nyx-badge-ok")).to_have_text("accepted")
    assert await db.fetchval("SELECT count(*) FROM todos WHERE title = $1", title) == 1
