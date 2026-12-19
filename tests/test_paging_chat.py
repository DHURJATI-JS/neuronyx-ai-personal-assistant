"""Paging of chat sessions, their messages, exports and search results - over HTTP and in a real browser, where the
lists grow while scrolling and nothing the user is looking at moves."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from neuronyx.models import Action, Conversation, Message
from neuronyx.routers.chat import EXPORT_BATCH
from tests.helpers import queries

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
LATER = datetime(2035, 1, 1, tzinfo=timezone.utc)  # on top of whatever other tests left in the list
MODE = "paging"
IGNORED = ("img.icons8.com", "favicon")


@pytest.fixture
async def maker(app_url):
    engine = create_async_engine(os.environ["NYX_DATABASE_URL"])
    yield async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.execute(delete(Conversation).where(Conversation.mode == MODE))
        await conn.execute(delete(Conversation).where(Conversation.last_message_at >= LATER - timedelta(days=30)))
    await engine.dispose()


async def add(maker, model, rows: list[dict]) -> list[int]:
    async with maker() as db:
        ids = (await db.execute(insert(model).returning(model.id, sort_by_parameter_order=True), rows)).scalars().all()
        await db.commit()
    return list(ids)


async def add_sessions(maker, count: int, newest: datetime = NOW, **extra) -> list[int]:
    """"session 0" is the latest; three sessions share every timestamp, so only the id decides between them."""
    return await add(maker, Conversation, [
        {"title": f"session {i}", "mode": MODE, "last_message_at": newest - timedelta(minutes=i // 3), **extra} for i in range(count)])


def turns(conversation_id: int, count: int, text: str = "message") -> list[dict]:
    return [{"conversation_id": conversation_id, "role": "assistant" if i % 2 else "user", "content": f"{text} {i}"} for i in range(count)]


async def pages(client, path: str, limit: int) -> list[dict]:
    """Follow next_cursor to the end."""
    out, cursor = [], ""
    while True:
        resp = await client.get(f"{path}&limit={limit}{cursor}")
        assert resp.status_code == 200, resp.text[:300]
        out.append(resp.json())
        if out[-1]["next_cursor"] is None:
            return out
        assert len(out) < 300, "the cursor does not advance"
        cursor = f"&cursor={out[-1]['next_cursor']}"


# ---------------------------------------------------------------- sessions
async def test_every_session_is_listed_once_and_in_order(client, maker, db):
    ids = await add_sessions(maker, 130)
    await db.execute("UPDATE conversations SET pinned = true WHERE id = ANY($1::int[])", ids[::10])
    await add(maker, Message, [turn for i, cid in enumerate(ids) for turn in turns(cid, i % 4)])
    expected = [r["id"] for r in await db.fetch(
        "SELECT id FROM conversations WHERE mode = $1 ORDER BY pinned DESC, last_message_at DESC, id DESC", MODE)]
    assert len(expected) == 130
    path = f"/api/conversations?mode={MODE}"
    for limit in (7, 50, 200):
        answers = await pages(client, path, limit)
        rows = [c for answer in answers for c in answer["conversations"]]
        assert [c["id"] for c in rows] == expected
        assert all(len(answer["conversations"]) == limit for answer in answers[:-1])
        assert {c["id"]: c["messages"] for c in rows} == {cid: i % 4 for i, cid in enumerate(ids)}
    first = (await client.get(path)).json()
    assert len(first["conversations"]) == 50 and first["next_cursor"]
    assert set(first["conversations"][0]) == {"id", "title", "mode", "pinned", "character_id", "character_name",
                                              "character_photo", "messages", "last_message_at"}
    small, large = await client.get(f"{path}&limit=2"), await client.get(f"{path}&limit=200")
    assert queries(small) == queries(large) <= 2


async def test_sessions_move_between_pages_without_losing_any(client, maker, db):
    ids = await add_sessions(maker, 20)
    path = f"/api/conversations?mode={MODE}&limit=10"
    first = (await client.get(path)).json()
    await db.execute("UPDATE conversations SET last_message_at = $1 WHERE id = $2", NOW + timedelta(hours=1), ids[4])  # someone writes there
    assert (await client.delete(f"/api/conversations/{first['conversations'][-1]['id']}")).status_code == 200
    second = (await client.get(f"{path}&cursor={first['next_cursor']}")).json()
    seen = [c["id"] for c in first["conversations"] + second["conversations"]]
    assert sorted(seen) == sorted(ids) and second["next_cursor"] is None


async def test_the_title_filter_searches_every_page(client, maker):
    await add_sessions(maker, 130)
    special = ["Plan the Kyoto trip", "KYOTO food notes", "100% done", "1000 done", "snake_case", "snakeXcase", "back\\slash"]
    await add(maker, Conversation, [{"title": t, "mode": MODE, "last_message_at": NOW - timedelta(days=9)} for t in special])  # all on the last page

    async def found(q: str, limit: int = 50) -> set[str]:
        from urllib.parse import quote
        answers = await pages(client, f"/api/conversations?mode={MODE}&q={quote(q)}", limit)
        titles = [c["title"] for answer in answers for c in answer["conversations"]]
        assert len(titles) == len(set(titles))
        return set(titles)

    assert await found("kyoto") == set(special[:2])
    assert await found(" trip  kyoto ") == {special[0]}  # every word, in any order
    assert await found("100%") == {"100% done"} and await found("snake_case") == {"snake_case"} and await found("k\\s") == {"back\\slash"}
    assert await found("session 1", limit=7) == {f"session {i}" for i in range(130) if "1" in str(i)}
    assert await found("nothing like this") == set()
    assert (await client.get("/api/conversations?q=%00")).status_code == 200
    assert (await client.get("/api/conversations?q=" + "x" * 201)).status_code == 422


# ---------------------------------------------------------------- messages
async def test_older_messages_page_back_to_the_first(client, maker):
    here, other = await add_sessions(maker, 2)
    ids: list[int] = []
    for start in range(0, 130, 13):  # two conversations that grew at the same time
        ids += await add(maker, Message, turns(here, 13, f"part {start}"))
        await add(maker, Message, turns(other, 5, "elsewhere"))
    path = f"/api/conversations/{here}/messages"
    for limit in (9, 50, 200):
        answers = await pages(client, f"{path}?", limit)
        assert [m["id"] for answer in reversed(answers) for m in answer["messages"]] == ids  # every page is in reading order
    newest = (await client.get(path)).json()
    assert [m["id"] for m in newest["messages"]] == ids[-50:] and newest["conversation"]["id"] == here
    await add(maker, Message, turns(here, 3, "written meanwhile"))
    older = (await client.get(f"{path}?cursor={newest['next_cursor']}")).json()
    assert [m["id"] for m in older["messages"]] == ids[-100:-50], "new messages do not shift the older pages"
    assert [m["id"] for m in (await client.get(f"{path}?before={ids[40]}&limit=5")).json()["messages"]] == ids[35:40]


async def test_messages_bring_the_names_of_their_proposals_not_the_documents(client, maker):
    (cid,) = await add_sessions(maker, 1)
    actions = [{"id": f"{i:032x}", "kind": "reminder.add", "status": "proposed", "title": f"remind {i}", "preview": {"text": "long " * 20000},
                "conversation_id": cid, "job_id": f"{i:032x}"} for i in range(30)]
    async with maker() as db:
        await db.execute(insert(Action), actions)
        await db.commit()
    await add(maker, Message, [{**turn, "meta": {"actions": [actions[i // 2]["id"]]} if i % 2 else {}} for i, turn in enumerate(turns(cid, 60))])
    path = f"/api/conversations/{cid}/messages"
    small, large = await client.get(f"{path}?limit=2"), await client.get(f"{path}?limit=60")
    assert queries(small) == queries(large) <= 3
    assert len(large.json()["actions"]) == 30 and len(large.content) < 60_000
    chip = large.json()["actions"][actions[3]["id"]]
    assert chip["title"] == "remind 3" and chip["status"] == "proposed" and chip["label"] and "preview" not in chip
    assert (await client.get(f"/api/actions/{chip['id']}")).json()["preview"]["text"].startswith("long ")
    async with maker() as db:
        await db.execute(delete(Action).where(Action.conversation_id == cid))
        await db.commit()


async def test_bad_cursors_and_limits(client, maker):
    (cid,) = await add_sessions(maker, 1)
    await add(maker, Message, turns(cid, 60))
    sessions, messages = f"/api/conversations?mode={MODE}", f"/api/conversations/{cid}/messages?"
    message_cursor = (await client.get(f"{messages}&limit=5")).json()["next_cursor"]
    for path in (sessions, messages):
        for bad, status in (("cursor=garbage", 400), ("cursor=%00", 400), ("cursor=" + "x" * 1300, 422),
                            ("limit=201", 422), ("limit=0", 422), ("limit=ten", 422)):
            assert (await client.get(f"{path}&{bad}")).status_code == status, (path, bad[:40])
    assert (await client.get(f"{sessions}&cursor={message_cursor}")).status_code == 400, "a cursor only fits its own list"
    assert (await client.get("/api/conversations/987654321/messages")).status_code == 404


# ------------------------------------------------------------------ export
async def test_an_export_is_complete_however_long_the_chat_is(client, maker):
    count = EXPORT_BATCH * 2 + 50
    cid, other, exact = await add_sessions(maker, 3)
    half = count // 2
    await add(maker, Message, turns(cid, half, "line one\nline two \u2028"))
    await add(maker, Message, turns(other, 7, "elsewhere"))
    await add(maker, Message, turns(cid, count - half, "later \"quoted\""))
    await add(maker, Message, turns(exact, EXPORT_BATCH))
    expected = [t["content"] for t in turns(cid, half, "line one\nline two \u2028") + turns(cid, count - half, "later \"quoted\"")]

    async def export(conversation: int, fmt: str):
        resp = await client.get(f"/api/conversations/{conversation}/export?format={fmt}")
        assert resp.status_code == 200
        return resp

    data = (await export(cid, "json")).json()
    assert [m["content"] for m in data["messages"]] == expected
    assert data["conversation"]["id"] == cid and "liability" in data["disclaimer"]
    for fmt, total, speaker in (("md", f"- messages: {count}\n", "\n### You · "), ("txt", f"messages: {count}\n", "] You:\n")):
        text = (await export(cid, fmt)).text
        assert total in text and text.count(speaker) == (half + 1) // 2 + (count - half + 1) // 2
        at = [text.index(f"\n{content}\n") for content in (expected[0], expected[EXPORT_BATCH - 1], expected[EXPORT_BATCH], expected[-1])]
        assert at == sorted(at) and "elsewhere" not in text and "liability" in text[-200:]
    assert len((await export(exact, "json")).json()["messages"]) == EXPORT_BATCH  # exactly full batches
    assert queries(await export(exact, "md")) == queries(await export(cid, "md"))


# ------------------------------------------------------------------ search
async def test_search_results_page_to_the_end_of_the_ranking(client, maker, mock):
    await mock.set("embed", "down")  # full-text ranking only: nothing is re-ranked by the background embedder meanwhile
    (cid,) = await add_sessions(maker, 1)
    words = [{"conversation_id": cid, "role": "user", "content": "quokka " * (i + 1) + "x" * 4000} for i in range(75)]  # every rank differs
    ids = await add(maker, Message, words)
    first = (await client.get("/api/search?q=quokka&limit=30")).json()
    assert first["engine"] == "fulltext" and len(first["results"]) == 30 and {"notes", "facts"} <= set(first)
    answers = await pages(client, "/api/search?q=quokka", 30)
    hits = [hit for answer in answers for hit in answer["results"]]
    assert len(answers) == 3 and [h["message_id"] for h in hits] == ids[::-1]
    assert all(h["truncated"] and len(h["content"]) == 3000 for h in hits)
    assert all(answer["notes"] == [] and answer["facts"] == [] for answer in answers[1:])
    whole = (await client.get(f"/api/conversations/{cid}/messages?before={ids[7] + 1}&limit=1")).json()["messages"]  # what "copy message" loads
    assert [m["id"] for m in whole] == [ids[7]] and whole[0]["content"] == words[7]["content"]

    await add(maker, Message, [{**words[0], "content": "quokka " * (i + 80)} for i in range(60)])
    assert len([h for answer in await pages(client, "/api/search?q=quokka", 40) for h in answer["results"]]) == 100, "the ranking is capped"
    for bad, status in (("limit=101", 422), ("cursor=garbage", 400), ("cursor=" + first["next_cursor"][:-4], 400)):
        assert (await client.get(f"/api/search?q=quokka&{bad}")).status_code == status, bad
    assert (await client.get("/api/search?q=%00quokka")).status_code == 200


# ----------------------------------------------------------------- browser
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


@pytest.fixture
async def page(browser, client, app_url):
    context = await browser.new_context(viewport={"width": 1440, "height": 900}, color_scheme="dark", permissions=["clipboard-read", "clipboard-write"])
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    tab = await context.new_page()
    problems: list[str] = []
    tab.on("console", lambda msg: problems.append(f"console.{msg.type}: {msg.text}") if msg.type == "error" and not any(i in msg.text for i in IGNORED) else None)
    tab.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    await tab.add_init_script(
        "document.addEventListener('securitypolicyviolation', e => console.error('CSP violation: ' + e.violatedDirective + ' blocked ' + e.blockedURI));"
    )
    yield tab
    await context.close()
    assert not problems, problems


@pytest.mark.e2e
async def test_the_session_list_grows_while_scrolling(page, client, maker, db, app_url):
    from playwright.async_api import expect

    await db.execute("UPDATE conversations SET pinned = false")  # pins left by other tests would be listed first
    ids = await add_sessions(maker, 130, LATER, mode="chat")
    order = sorted(range(130), key=lambda i: (i // 3, -ids[i]))  # as listed: latest first, then the higher id
    rows = page.locator("#chat-list li[data-conv-id]")
    menu = page.locator(".nyx-menu")

    def row(i: int):
        return page.locator(f"#chat-list li[data-conv-id='{ids[i]}']")

    await page.goto(f"{app_url}/chat/{ids[order[49]]}")
    await expect(page.locator("#chat-input")).to_be_focused()  # the page is ready
    await expect(rows).to_have_count(50)

    # the shortcut walks on into the page that is not loaded yet
    await page.keyboard.press("Alt+ArrowDown")
    await page.wait_for_url(f"**/chat/{ids[order[50]]}")
    await expect(row(order[50]).locator("a")).to_have_attribute("aria-current", "page")
    await expect(row(order[50])).to_be_in_viewport()

    # scrolling loads the rest
    await page.goto(f"{app_url}/chat")
    await expect(rows).to_have_count(50)
    await page.wait_for_timeout(400)
    assert await rows.count() == 50, "nothing loads until it is needed"
    await row(order[49]).scroll_into_view_if_needed()
    await page.locator("#chat-list-scroll").hover()
    await page.mouse.wheel(0, 3000)
    await expect(row(order[99])).to_be_attached()
    await page.mouse.wheel(0, 6000)
    await expect(row(order[129])).to_be_attached()
    assert await rows.evaluate_all("els => new Set(els.map((el) => el.dataset.convId)).size === els.length")
    assert [int(v) for v in await rows.evaluate_all("els => els.slice(0, 130).map((el) => el.dataset.convId)")] == [ids[i] for i in order]

    # a row of a later page: its menu works, and the change does not throw the list back to the start
    target = row(order[110])
    await target.scroll_into_view_if_needed()
    loaded, top = await rows.count(), await page.evaluate("document.querySelector('#chat-list-scroll').scrollTop")
    assert top > 1000
    await target.click(button="right")
    await menu.get_by_role("menuitem", name="pin to top").click()
    await expect(rows.first).to_have_attribute("data-conv-id", str(ids[order[110]]))
    assert await rows.count() == loaded and abs(await page.evaluate("document.querySelector('#chat-list-scroll').scrollTop") - top) < 5

    # opening a session from deep in the list: the list is still there, as it was
    await row(order[105]).locator("a").click()
    await page.wait_for_url(f"**/chat/{ids[order[105]]}")
    await expect(row(order[105]).locator("a")).to_have_attribute("aria-current", "page")
    await expect(row(order[105])).to_be_in_viewport()
    assert abs(await page.evaluate("document.querySelector('#chat-list-scroll').scrollTop") - top) < 5

    # the filter finds sessions that are not loaded
    await page.goto(f"{app_url}/chat")
    await expect(rows).to_have_count(50)
    await page.locator("#chat-filter").fill("129 session")
    await expect(rows).to_have_count(1)
    await expect(rows.first).to_contain_text("session 129")
    await rows.first.locator("a").click()
    await page.wait_for_url(f"**/chat/{ids[129]}")
    await expect(rows.first.locator("a")).to_have_attribute("aria-current", "page")  # still the filtered list
    assert await page.input_value("#chat-filter") == "129 session" and await rows.count() == 1
    await page.locator("#chat-filter").fill("no such session")
    await expect(page.locator("#chat-list")).to_contain_text("no match")
    await page.locator("#chat-filter").fill("")
    await expect(rows).to_have_count(50)

    # and so does the jump box
    await page.keyboard.press("Control+k")
    await page.locator(".nyx-switcher input").fill("session 128")
    await expect(page.locator(".nyx-switch-item.is-selected")).to_contain_text("session 128")
    await page.keyboard.press("Enter")
    await page.wait_for_url(f"**/chat/{ids[128]}")


@pytest.mark.e2e
async def test_older_messages_appear_above_without_moving_the_view(page, client, maker, app_url):
    from playwright.async_api import expect

    (cid, empty) = await add_sessions(maker, 2, LATER, mode="chat")
    text = "a reply with **markdown**, a list\n\n- one\n- two\n\n```python\nprint('code')\n```\n\nnumber"
    await add(maker, Message, turns(cid, 130, text))
    messages = page.locator("#chat-messages .nyx-msg")
    button = page.get_by_role("button", name="older messages")
    position = "document.querySelector('#chat-messages .nyx-msg[data-nyx-mark]').getBoundingClientRect().top"
    to_the_top = """() => {
        const first = document.querySelector('#chat-messages .nyx-msg');
        document.querySelectorAll('[data-nyx-mark]').forEach((el) => el.removeAttribute('data-nyx-mark'));
        first.setAttribute('data-nyx-mark', '');
        document.querySelector('#chat-scroll').scrollTop = 0;
        return first.getBoundingClientRect().top;
    }"""

    await page.goto(f"{app_url}/chat/{cid}")
    await expect(page.locator("#chat-input")).to_be_focused()
    await expect(messages).to_have_count(50)
    await expect(messages.last).to_be_in_viewport()
    gap = "(() => { const s = document.querySelector('#chat-scroll'); return s.scrollHeight - s.scrollTop - s.clientHeight; })()"
    await expect(page.locator(".nyx-chip").first).to_be_visible()  # the suggestion chips arrive later and make the composer taller
    assert await page.evaluate(gap) < 3, "a chat opens at its end"

    await page.wait_for_timeout(400)
    assert await messages.count() == 50, "nothing loads until it is needed"
    for count in (100, 130):  # reaching the top loads the page before; what was on screen stays where it was
        before = await page.evaluate(to_the_top)
        await expect(messages).to_have_count(count)
        await page.wait_for_timeout(200)
        assert abs(await page.evaluate(position) - before) < 2, f"the view jumped when {count} messages were loaded"
        assert await page.evaluate("document.querySelector('#chat-scroll').scrollTop") > 1000
    await expect(button).to_be_hidden()
    numbers = await messages.evaluate_all("els => els.map((el) => Number(el.querySelector('.nyx-md').innerText.trim().split(' ').pop()))")
    assert numbers == list(range(130))

    # the oldest message has its menu, and "the last reply" is still the newest one
    await messages.first.scroll_into_view_if_needed()
    await messages.first.click(button="right")
    await page.locator(".nyx-menu").get_by_role("menuitem", name="copy text").click()
    assert (await page.evaluate("navigator.clipboard.readText()")).endswith("number 0")
    await page.keyboard.press("Alt+c")
    await expect(page.locator("#nyx-toasts")).to_contain_text("reply copied")
    assert (await page.evaluate("navigator.clipboard.readText()")).endswith("number 129")

    # a new session has no older messages, and the old one's are gone
    await page.evaluate("document.querySelector('#chat-scroll').scrollTop = 0")
    await page.keyboard.press("Alt+n")
    await expect(messages).to_have_count(0)
    await expect(page.locator("#chat-messages")).to_contain_text("./hello")
    await expect(button).to_be_hidden()
    await page.goto(f"{app_url}/chat/{empty}")
    await expect(page.locator("#chat-messages")).to_contain_text("./hello")
    await expect(button).to_be_hidden()


@pytest.mark.e2e
async def test_a_message_sent_while_the_history_loads_is_kept(page, client, maker, app_url):
    from playwright.async_api import expect

    (cid,) = await add_sessions(maker, 1, LATER, mode="chat")
    await add(maker, Message, turns(cid, 60))
    messages = page.locator("#chat-messages .nyx-msg")

    async def slow_answer(route):  # read from the database before the message is sent, shown after it
        answer = await route.fetch()
        await asyncio.sleep(1.5)
        await route.fulfill(response=answer)

    await page.route("**/messages?*", slow_answer)
    await page.goto(f"{app_url}/chat/{cid}")
    await expect(page.locator("#chat-character option")).not_to_have_count(0)  # the composer works from here on
    await page.locator("#chat-input").fill("are you there?")
    await page.keyboard.press("Enter")
    await expect(messages).to_have_count(52)
    await expect(messages.nth(49)).to_contain_text("message 59")
    await expect(messages.nth(50)).to_contain_text("are you there?")
    await expect(messages.nth(51)).to_contain_text("[gemma", timeout=30000)
    await expect(messages.last).to_be_in_viewport()


@pytest.mark.e2e
async def test_search_shows_more_results_while_scrolling(page, client, maker, mock, app_url):
    from playwright.async_api import expect

    await mock.set("embed", "down")
    (cid,) = await add_sessions(maker, 1, LATER, mode="chat")
    ids = await add(maker, Message, [{"conversation_id": cid, "role": "user", "content": "numbat " * (i + 1) + "x" * (4000 if i == 10 else 0)} for i in range(70)])
    results = page.locator("#search-results li[data-hit]")
    await page.goto(f"{app_url}/search?q=numbat")
    await expect(results).to_have_count(30)
    await expect(page.locator("#search-meta")).to_contain_text("30+ hits")
    await results.last.scroll_into_view_if_needed()
    await expect(results).to_have_count(60)
    await results.last.scroll_into_view_if_needed()
    await expect(results).to_have_count(70)
    await expect(page.locator("#search-meta")).to_contain_text("70 hits")
    long = results.nth(69 - 10)  # ranked by how often the word occurs
    await long.click(button="right")
    await page.locator(".nyx-menu").get_by_role("menuitem", name="copy message").click()
    await expect(page.locator("#nyx-toasts")).to_contain_text("copied")
    assert len(await page.evaluate("navigator.clipboard.readText()")) == len("numbat ") * 11 + 4000, "the whole message, not the preview"
    assert ids
