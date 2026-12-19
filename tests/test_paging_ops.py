"""Paging of mail, background jobs, API keys, memory facts, sessions and the lists of the terminal.

Every list is seeded with more than one page (several rows share a timestamp), walked to the end and compared with
the order PostgreSQL gives for the whole table: each row once, in order, for the same number of queries per page.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from sqlalchemy import event

from tests.helpers import queries

SHOTS = Path(os.environ.get("NYX_SHOT_DIR", Path(__file__).resolve().parent.parent / ".pytest_data" / "shots" / "paging"))
MAIL_ORDER = "coalesce(received_at, sent_at, updated_at, created_at) DESC, id DESC"
VECTOR = "array_fill(0.1::real, ARRAY[768])::vector"  # already embedded: the background embedder leaves the row alone
MINUTE = "now() - (i / 4) * interval '1 minute'"  # four rows share every timestamp


# ------------------------------------------------------------------ seeding
async def seed_mail(db, count: int, *, folder: str = "inbox", subject: str = "paging mail", body: str = "short body") -> None:
    """Dates come from received_at, sent_at or updated_at, like real inbox mail, sent mail and drafts."""
    await db.execute(
        f"""INSERT INTO emails (folder, status, "references", from_addr, to_addrs, cc_addrs, subject, body_text, seen,
                                received_at, sent_at, created_at, updated_at)
            SELECT $1, 'ok', '', 'Sender ' || i || ' <s' || i || '@paging.test>', 'me@neuronyx.test', '', $2 || ' ' || i, $3, i % 3 > 0,
                   CASE WHEN i % 3 = 0 THEN t END, CASE WHEN i % 3 = 1 THEN t END, t - interval '1 day', t
            FROM (SELECT i, {MINUTE} AS t FROM generate_series(1, $4) i) s""",
        folder, subject, body, count,
    )


async def seed_jobs(db, count: int, *, status: str = "succeeded", title: str = "paging job", error: str | None = None) -> None:
    await db.execute(
        f"""INSERT INTO jobs (id, kind, title, status, payload, result, error, progress, progress_note, attempts, max_attempts,
                              notify, created_at, started_at, finished_at, heartbeat_at)
            SELECT md5($2 || $1 || i), 'system.sleep', $2 || ' ' || i, $1, '{{"secret": "never listed"}}',
                   jsonb_build_object('link', '/files?id=' || i, 'blob', repeat('x', 5000)), $3, 100, '', 1, 3, false, t, t, t,
                   now() + interval '1 day'
            FROM (SELECT i, {MINUTE} AS t FROM generate_series(1, $4) i) s""",
        status, title, error, count,
    )


async def seed_keys(db, count: int) -> None:
    await db.execute(
        f"""INSERT INTO api_keys (id, name, prefix, key_hash, request_count, created_at)
            SELECT md5('paging-id' || i), 'paging key ' || i, 'nyx_p' || i, md5('paging-hash' || i), i, {MINUTE} FROM generate_series(1, $1) i""",
        count,
    )


async def seed_facts(db, count: int, *, dismissed_every: int = 5) -> None:
    await db.execute(
        f"""INSERT INTO memory_facts (kind, topic, text, confidence, dismissed, used_count, created_at, embedding)
            SELECT 'event', 'paging', 'paging fact ' || i, 0.7, i % $2 = 0, 0, {MINUTE}, {VECTOR} FROM generate_series(1, $1) i""",
        count, dismissed_every,
    )


async def seed_characters(db, count: int, *, persona: str = "") -> None:
    await db.execute(
        """INSERT INTO characters (name, persona, greeting, voice_engine, kokoro_voice, speech_rate, accent, is_builtin,
                                   consent_confirmed, created_at, updated_at)
           SELECT 'Paging ' || lpad(i::text, 3, '0'), $2, '', 'kokoro', 'af_heart', 1, '#1793d1', false, true, now(), now()
           FROM generate_series(1, $1) i""",
        count, persona,
    )


@pytest.fixture(autouse=True)
async def _clean(db, redis):
    async def wipe():
        for statement in (
            "DELETE FROM emails WHERE from_addr LIKE '%@paging.test>'",
            "DELETE FROM jobs WHERE title LIKE 'paging job%'",
            "DELETE FROM api_keys WHERE name LIKE 'paging key%'",
            "DELETE FROM memory_facts WHERE topic = 'paging'",
            "DELETE FROM todos WHERE title LIKE 'paging todo%'",
            "DELETE FROM notes WHERE title LIKE 'paging note%'",
            "DELETE FROM reminders WHERE text LIKE 'paging reminder%'",
            "DELETE FROM recycle_bin WHERE original_path LIKE 'paging-bin/%'",
            "DELETE FROM characters WHERE name LIKE 'Paging %'",
        ):
            await db.execute(statement)
        async for name in redis.scan_iter(match="nyx:rl:terminal:*"):
            await redis.delete(name)

    await wipe()
    yield
    await wipe()


@pytest.fixture
def statements(app_url):
    """Every SQL statement (and its parameters) the app runs during the test."""
    from neuronyx.db import get_engine

    seen: list[tuple[str, tuple]] = []

    def note(_conn, _cursor, statement, parameters, _context, _many):
        seen.append((statement, parameters))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", note)
    yield seen
    event.remove(engine, "before_cursor_execute", note)


async def walk(client, path: str, key: str, limit: int) -> tuple[list[dict], list[int]]:
    """(every row of the list, the SQL queries each page took)."""
    rows, counts, cursor = [], [], ""
    while True:
        resp = await client.get(f"{path}{'&' if '?' in path else '?'}limit={limit}{'&cursor=' + cursor if cursor else ''}")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert len(data[key]) <= limit
        rows += data[key]
        counts.append(queries(resp))
        cursor = data["next_cursor"]
        if not cursor:
            return rows, counts
        assert data[key] and len(counts) < 200, "the cursor does not advance"


async def ids(db, sql: str, *args) -> list:
    return [row[0] for row in await db.fetch(sql, *args)]


# ---------------------------------------------------------------- endpoints
LISTS = [
    ("/api/mail?folder=inbox", "emails", f"SELECT id FROM emails WHERE folder = 'inbox' ORDER BY {MAIL_ORDER}"),
    ("/api/jobs", "jobs", "SELECT id FROM jobs ORDER BY created_at DESC, id DESC"),
    ("/api/jobs?status=failed", "jobs", "SELECT id FROM jobs WHERE status = 'failed' ORDER BY created_at DESC, id DESC"),
    ("/api/apikeys", "keys", "SELECT id FROM api_keys ORDER BY created_at DESC, id DESC"),
    ("/api/memory/facts", "facts", "SELECT id FROM memory_facts WHERE NOT dismissed ORDER BY created_at DESC, id DESC"),
    ("/api/memory/facts?include_dismissed=true", "facts", "SELECT id FROM memory_facts ORDER BY created_at DESC, id DESC"),
]


@pytest.mark.parametrize("path,key,sql", LISTS)
async def test_every_row_once_in_order_with_constant_queries(client, db, path, key, sql):
    await seed_mail(db, 130)
    await seed_jobs(db, 90)
    await seed_jobs(db, 61, status="failed", error="boom")
    await seed_keys(db, 130)
    await seed_facts(db, 130)
    expected = await ids(db, sql)
    assert len(expected) > 60
    for limit in (7, 50, 200):
        rows, counts = await walk(client, path, key, limit)
        assert [row["id"] for row in rows] == expected
        # one query per page; the first page of the facts also counts what is remembered
        assert counts[0] <= 2 and set(counts[1:]) <= {1}, counts


async def test_the_default_page_is_bounded(client, db):
    await seed_mail(db, 60)
    await seed_jobs(db, 60)
    await seed_keys(db, 60)
    await seed_facts(db, 80)
    for path, key in (("/api/mail", "emails"), ("/api/jobs", "jobs"), ("/api/apikeys", "keys"), ("/api/memory/facts", "facts")):
        data = (await client.get(path)).json()
        assert len(data[key]) == 50 and data["next_cursor"], path


@pytest.mark.parametrize("path", ["/api/mail", "/api/jobs", "/api/apikeys", "/api/memory/facts", "/api/settings/sessions"])
async def test_bad_cursor_is_400_and_a_bad_limit_422(client, path):
    for cursor in ("!!!", "AAAA", "eyJhIjoxfQ"):
        assert (await client.get(f"{path}?cursor={cursor}")).status_code == 400, cursor
    for limit in ("0", "201", "-1", "many"):
        assert (await client.get(f"{path}?limit={limit}")).status_code == 422, limit


async def test_nothing_is_skipped_or_repeated_when_mail_arrives_or_goes_between_pages(client, db):
    await seed_mail(db, 60)
    before = await ids(db, f"SELECT id FROM emails WHERE folder = 'inbox' ORDER BY {MAIL_ORDER}")
    first = (await client.get("/api/mail?limit=20")).json()
    await client.post(f"/api/mail/{before[3]}/trash")  # with OFFSET this would skip a mail...
    await db.execute("""INSERT INTO emails (folder, status, "references", from_addr, to_addrs, cc_addrs, subject, body_text, seen, received_at,
                        created_at, updated_at) VALUES ('inbox', 'ok', '', 'New <n@paging.test>', '', '', 'new', '', false, now(), now(), now())""")
    second = (await client.get(f"/api/mail?limit=20&cursor={first['next_cursor']}")).json()  # ... and this would repeat one
    assert [m["id"] for m in first["emails"] + second["emails"]] == before[:40]


# --------------------------------------------------------------------- mail
async def test_mail_search_runs_over_every_page(client, db):
    await seed_mail(db, 120)
    await seed_mail(db, 40, subject="zebra crossing")
    await seed_mail(db, 5, subject="plain", body="the word zebra is only in the text")
    rows, counts = await walk(client, "/api/mail?q=ZEBRA", "emails", 10)
    assert [m["id"] for m in rows] == await ids(
        db, f"SELECT id FROM emails WHERE folder = 'inbox' AND (subject LIKE '%zebra%' OR body_text LIKE '%zebra%') ORDER BY {MAIL_ORDER}")
    assert len(rows) == 45 and set(counts) == {1}
    assert (await client.get("/api/mail?q=zebra&folder=sent")).json()["emails"] == []


async def test_mail_search_takes_percent_and_underscore_literally(client, db):
    await seed_mail(db, 2, subject="100% sure")
    await seed_mail(db, 2, subject="1000 sure")
    await seed_mail(db, 1, subject="snake_case")
    await seed_mail(db, 1, subject="snakeXcase")
    assert {m["subject"] for m in (await client.get("/api/mail", params={"q": "100%"})).json()["emails"]} == {"100% sure 1", "100% sure 2"}
    assert [m["subject"] for m in (await client.get("/api/mail", params={"q": "snake_case"})).json()["emails"]] == ["snake_case 1"]
    assert (await client.get("/api/mail", params={"q": "a\x00b"})).status_code == 200


async def test_the_mail_list_has_a_snippet_but_never_the_text(client, db, statements):
    await seed_mail(db, 3, body="  Hello there,\n\n this is    the start. " + "x" * 300_000)
    listed = (await client.get("/api/mail")).json()["emails"][0]
    full = (await client.get(f"/api/mail/{listed['id']}")).json()
    assert len(full["body"]) > 300_000 and set(listed) == set(full), "same keys as before"
    assert listed["body"] == "" and listed["snippet"] == full["snippet"] and listed["snippet"].startswith("Hello there, this is the start. x")
    assert {name: listed[name] for name in ("subject", "from", "to", "received_at")} == {name: full[name] for name in ("subject", "from", "to", "received_at")}
    sql = next(text for text, _ in statements if "FROM emails" in text and "LIMIT" in text)
    assert sql.count("emails.body_text") == sql.count("left(emails.body_text") == 1 and '"references"' not in sql


async def test_a_mailing_list_mail_does_not_blow_up_the_list(client, db):
    await seed_mail(db, 1)
    everyone = [f"person-number-{i}@somewhere.example" for i in range(3000)]
    await db.execute("UPDATE emails SET to_addrs = $1 WHERE from_addr LIKE '%@paging.test>'", ", ".join(everyone))
    listed = next(m for m in (await client.get("/api/mail")).json()["emails"] if "@paging.test" in m["from"])
    assert 50 < len(listed["to"]) < 200 and listed["to"] == everyone[:len(listed["to"])], "whole addresses only"
    assert (await client.get(f"/api/mail/{listed['id']}")).json()["to"] == everyone


# --------------------------------------------------------------------- jobs
async def test_the_job_list_leaves_out_payload_and_result(client, db, statements):
    await seed_jobs(db, 3, status="failed", error="Traceback " + "e" * 9000)
    await seed_jobs(db, 1, title="paging job quiet")
    await db.execute("UPDATE jobs SET result = NULL WHERE title = 'paging job quiet 1'")
    jobs = {job["title"]: job for job in (await client.get("/api/jobs")).json()["jobs"]}
    failed, quiet = jobs["paging job 1"], jobs["paging job quiet 1"]
    assert failed["result"] == {"link": "/files?id=1"} and quiet["result"] is None
    assert len(failed["error"]) == 500 and failed["retryable"] is True and quiet["error"] is None and quiet["retryable"] is False
    full = (await client.get(f"/api/jobs/{failed['id']}")).json()
    assert len(full["error"]) == 9010 and len(full["result"]["blob"]) == 5000 and set(failed) == set(full)
    sql = next(text for text, _ in statements if "FROM jobs" in text and "page_key_0" in text)
    assert "payload" not in sql and sql.count("jobs.result") == sql.count("jobs.result ->>") == 1


async def test_asking_for_some_jobs_only(client, db):
    await seed_jobs(db, 80)
    every = [job["id"] for job in (await walk(client, "/api/jobs", "jobs", 200))[0]]
    wanted = [every[70], every[2], every[55]]
    resp = await client.get(f"/api/jobs?limit=100&ids={','.join([*wanted, '0' * 32, '%00', '', 'a;b'])}")
    assert [job["id"] for job in resp.json()["jobs"]] == [every[2], every[55], every[70]] and queries(resp) == 1
    assert (await client.get("/api/jobs?ids=%2C")).json()["jobs"] == []
    assert (await client.get("/api/jobs?status=nonsense")).status_code == 422


# ------------------------------------------------------------------- memory
async def test_facts_tell_if_they_are_embedded_without_loading_vectors(client, db, statements):
    await seed_facts(db, 60)
    first = (await client.get("/api/memory/facts?limit=20")).json()
    assert all(fact["embedded"] is True for fact in first["facts"] if fact["topic"] == "paging")
    assert first["stats"]["facts"] >= 48
    second = (await client.get(f"/api/memory/facts?limit=20&cursor={first['next_cursor']}")).json()
    assert len(second["facts"]) == 20 and "stats" not in second, "the counts are only needed once"
    sql = [text for text, _ in statements if "FROM memory_facts" in text and "page_key_0" in text]
    assert len(sql) == 2 and all(text.count("memory_facts.embedding") == text.count("memory_facts.embedding IS NOT NULL") == 1 for text in sql)


# ----------------------------------------------------------------- sessions
class SpyRedis:
    """The real client, but SCAN reports every name twice (Redis may do that) and each command is written down."""

    def __init__(self, real) -> None:
        self.real, self.calls = real, []

    def __getattr__(self, name):
        self.calls.append(name)
        return getattr(self.real, name)

    async def scan_iter(self, **options):
        self.calls.append("scan_iter")
        async for name in self.real.scan_iter(**options):
            yield name
            yield name


async def test_sessions_are_scanned_fetched_in_one_go_and_paged(client, redis, monkeypatch):
    from neuronyx.routers import settings as settings_router

    now = time.time()
    names = [hashlib.sha256(f"paging {i}".encode()).hexdigest() for i in range(130)]
    async with redis.pipeline(transaction=False) as pipe:
        for i, name in enumerate(names):
            record = {"u": "tester", "csrf": "x", "iat": now, "seen": now - 100 - i // 4, "ip": f"10.0.0.{i}"}
            pipe.set(f"nyx:sess:{name}", json.dumps(record), ex=600)
        pipe.set("nyx:sess:" + "e" * 64, b"not json", ex=600)
        await pipe.execute()
    spy = SpyRedis(settings_router.get_redis())
    monkeypatch.setattr(settings_router, "get_redis", lambda: spy)
    try:
        first = (await client.get("/api/settings/sessions")).json()
        assert spy.calls == ["scan_iter", "mget"]
        assert len(first["sessions"]) == 50 and first["count"] >= 131
        rows, counts = await walk(client, "/api/settings/sessions", "sessions", 50)
        assert set(counts) == {0} and len(rows) == first["count"] == len({row["id"] for row in rows})
        assert [row["last_seen"] for row in rows] == sorted((row["last_seen"] for row in rows), reverse=True)
        assert {name[:12] for name in names} <= {row["id"] for row in rows} and sum(row["current"] for row in rows) == 1
        spy.calls.clear()
        assert (await client.delete(f"/api/settings/sessions/{names[129][:12]}")).json()["ok"] is True
        assert spy.calls == ["scan_iter", "delete"] and not await redis.exists(f"nyx:sess:{names[129]}")
    finally:
        await redis.delete("nyx:sess:" + "e" * 64, *(f"nyx:sess:{name}" for name in names))


# ------------------------------------------------------------------ indexes
def _nodes(plan: dict) -> list[dict]:
    return [plan, *(node for child in plan.get("Plans", []) for node in _nodes(child))]


@pytest.mark.parametrize("path,table,index", [
    ("/api/mail?folder=inbox", "emails", "ix_emails_page"),
    ("/api/jobs", "jobs", "ix_jobs_page"),
    ("/api/memory/facts", "memory_facts", "ix_memory_page"),
])
async def test_a_page_comes_straight_from_the_index(client, db, statements, path, table, index):
    """The statement the app really sends, explained: no sort and no table scan, on the first and on a later page."""
    await seed_mail(db, 4000)
    await seed_jobs(db, 4000)
    await seed_facts(db, 4000)
    await db.execute(f"ANALYZE {table}")
    first = (await client.get(path)).json()
    await client.get(f"{path}{'&' if '?' in path else '?'}cursor={first['next_cursor']}")
    sent = [(text, parameters) for text, parameters in statements if "page_key_0" in text and f"FROM {table}" in text]
    assert len(sent) == 2
    for text, parameters in sent:
        nodes = _nodes(json.loads(await db.fetchval("EXPLAIN (FORMAT JSON) " + text, *parameters))[0]["Plan"])
        assert index in {node.get("Index Name") for node in nodes}, nodes
        assert not {"Sort", "Seq Scan", "Incremental Sort"} & {node["Node Type"] for node in nodes}, nodes


# ----------------------------------------------------------------- terminal
async def run(client, line: str) -> tuple[dict, int]:
    resp = await client.post("/api/terminal/exec", json={"line": line})
    assert resp.status_code == 200, resp.text
    return resp.json(), queries(resp)


def table_rows(out: dict) -> list[list[str]]:
    return [row for block in out["blocks"] if block["type"] == "table" for row in block["rows"]]


def next_command(out: dict) -> str:
    """The command the hint tells the user to type ("" = nothing more to see)."""
    hints = [block["text"] for block in out["blocks"] if "there is more: " in block.get("text", "")]
    return hints[0].partition("there is more: ")[2] if hints else ""


def said(out: dict) -> str:
    return "\n".join(block.get("text", "") for block in out["blocks"])


@pytest.mark.parametrize("command,size,sql", [
    ("todo", 50, "SELECT id FROM todos WHERE NOT done ORDER BY priority, id DESC"),
    ("todo ls -a", 50, "SELECT id FROM todos ORDER BY done, priority, id DESC"),
    ("todo ls --done", 50, "SELECT id FROM todos WHERE done ORDER BY priority, id DESC"),
    ("note ls", 50, "SELECT id FROM notes ORDER BY pinned DESC, updated_at DESC, id DESC"),
    ("remind ls", 50, "SELECT id FROM reminders ORDER BY delivered, remind_at, id"),
    ("trash", 50, "SELECT id FROM recycle_bin ORDER BY deleted_at DESC, id DESC"),
    ("jobs", 15, "SELECT left(id, 7) FROM jobs ORDER BY created_at DESC, id DESC"),
    ("jobs -a", 60, "SELECT left(id, 7) FROM jobs ORDER BY created_at DESC, id DESC"),
    ("apikey ls", 50, "SELECT left(id, 8) FROM api_keys ORDER BY created_at DESC, id DESC"),
    ("chars", 50, "SELECT id FROM characters ORDER BY is_builtin DESC, name, id"),
])
async def test_terminal_lists_say_how_to_see_the_rest(client, db, command, size, sql):
    await db.execute("""INSERT INTO todos (title, notes, priority, done, source, position, created_at)
        SELECT 'paging todo ' || i, '', 1 + i % 3, i % 2 = 0, 'user', 0, now() FROM generate_series(1, 240) i""")
    await db.execute(f"""INSERT INTO notes (title, body, pinned, created_at, updated_at, embedding)
        SELECT 'paging note ' || i, 'x', i % 7 = 0, now(), {MINUTE}, {VECTOR} FROM generate_series(1, 120) i""")
    await db.execute("""INSERT INTO reminders (text, remind_at, delivered, created_at)
        SELECT 'paging reminder ' || i, now() + interval '9 days' + (i / 4) * interval '1 minute', i % 2 = 0, now() FROM generate_series(1, 120) i""")
    await db.execute(f"""INSERT INTO recycle_bin (kind, original_path, stored_name, size, meta, deleted_at)
        SELECT 'workspace', 'paging-bin/' || i, 'paging-' || i, i, '{{}}', {MINUTE} FROM generate_series(1, 120) i""")
    await seed_jobs(db, 130)
    await seed_keys(db, 120)
    await seed_characters(db, 120, persona="a long persona " * 3000)
    expected = [str(value) for value in await ids(db, sql)]
    assert len(expected) > 2 * size
    seen, counts, line = [], [], command
    while line:
        out, count = await run(client, line)
        counts.append(count)
        page = [row[0] for row in table_rows(out)]
        assert 0 < len(page) <= size
        seen += page
        line = next_command(out)
        assert len(counts) < 40
    assert seen == expected and len(set(counts)) == 1, counts
    assert len(counts) == -(-len(expected) // size), "exactly as many pages as needed, the last one without a hint"


async def test_terminal_page_numbers(client, db):
    await db.execute("""INSERT INTO todos (title, notes, priority, done, source, position, created_at)
        SELECT 'paging todo ' || i, '', 1, false, 'user', 0, now() FROM generate_series(1, 110) i""")
    second, _ = await run(client, "todo ls --page 2")
    assert len(table_rows(second)) == 50 and table_rows(second) == table_rows((await run(client, "todo --page=2"))[0])
    assert "nothing on page 900" in said((await run(client, "todo ls --page 900"))[0])
    for wrong in ("0", "-1", "two", "9" * 40, "²", ""):
        out, _ = await run(client, f"todo ls --page {wrong}")
        assert "--page needs a number" in said(out) and "usage: todo" in said(out), wrong
    last_open = await db.fetchval("SELECT id FROM todos WHERE title = 'paging todo 1'")
    assert str(last_open) not in [row[0] for row in table_rows((await run(client, "todo"))[0])]
    assert f"completed #{last_open}" in said((await run(client, f"todo done {last_open}"))[0]), "a row of the last page, by number"
    assert "--page" in said((await run(client, "help todo"))[0]) and "come in pages" in said((await run(client, "help"))[0])


async def test_terminal_characters_work_beyond_the_first_page(client, db):
    """`chars use` and Tab completion look in the database, not in the rows that were printed."""
    await seed_characters(db, 120)
    try:
        assert "Paging 120 is now your active companion" in said((await run(client, "chars use paging 120"))[0])
        number = await db.fetchval("SELECT id FROM characters WHERE name = 'Paging 119'")
        assert "Paging 119 is now your active companion" in said((await run(client, f"chars use {number}"))[0])
        ambiguous = said((await run(client, "chars use paging 11"))[0])
        assert "matches Paging 110, Paging 111" in ambiguous and "…" not in ambiguous
        assert "Paging 010, …" in said((await run(client, "chars use paging"))[0]), "a few names, not all 120"
        for literal in ("%", "_aging 001"):
            assert f"no character named '{literal}'" in said((await run(client, f"chars use {literal}"))[0])
        resp = await client.get("/api/terminal/complete", params={"line": "chars use Pag"})
        assert resp.json()["candidates"][:2] == ["Paging 001", "Paging 002"] and len(resp.json()["candidates"]) == 80
    finally:
        await run(client, "chars use NYX")


async def test_terminal_ls_pages_a_big_folder(client, data_dir):
    folder = data_dir / "workspace" / "paging big"
    (folder / "sub").mkdir(parents=True, exist_ok=True)
    for i in range(120):
        (folder / f"file-{i:03}.txt").write_text("x", encoding="utf-8")
    names, line, pages = [], "ls 'paging big'", 0
    while line:
        out, count = await run(client, line)
        names += [row[-1] for row in table_rows(out)]
        assert "1 dir(s), 120 file(s), 120B" in said(out) and count <= 1, "the totals are those of the whole folder"
        line, pages = next_command(out), pages + 1
    assert names == ["sub/", *(f"file-{i:03}.txt" for i in range(120))] and pages == 3


# -------------------------------------------------------------- browser e2e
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
    """A signed-in tab that fails the test on console errors and CSP violations, and remembers what it requested."""
    context = await browser.new_context(base_url=app_url, viewport={"width": 1440, "height": 900}, color_scheme="dark")
    await context.add_cookies([{"name": c.name, "value": c.value, "url": app_url} for c in client.cookies.jar])
    tab = await context.new_page()
    problems: list[str] = []
    tab.on("console", lambda msg: problems.append(msg.text) if msg.type == "error" and "icons8" not in msg.text and "favicon" not in msg.text else None)
    tab.on("pageerror", lambda err: problems.append(f"pageerror: {err}"))
    tab.asked = []
    tab.on("request", lambda request: tab.asked.append(request.url.removeprefix(app_url)))
    yield tab
    await context.close()
    assert not problems, problems


async def scroll_to_the_end(page, rows, expected: int) -> None:
    """Turn the mouse wheel over the list, like a reader, until every page is there."""
    from playwright.async_api import expect

    while (have := await rows.count()) < expected:
        await rows.last.scroll_into_view_if_needed()
        box = await rows.last.bounding_box()
        await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        await page.mouse.wheel(0, 4000)
        await expect(rows.nth(have)).to_be_attached(timeout=10000)
    await expect(rows).to_have_count(expected)
    await rows.last.scroll_into_view_if_needed()
    before = None
    while (now := await rows.last.bounding_box()) != before:  # wait for the wheel to stop: scrolling closes an open menu
        before = now
        await page.wait_for_timeout(200)


async def shot(page, name: str) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(SHOTS / f"{name}.png"))


@pytest.mark.e2e
async def test_scrolling_the_mail_list_brings_in_every_page(page, client, db):
    from playwright.async_api import expect

    await db.execute("DELETE FROM emails WHERE folder = 'inbox'")
    await seed_mail(db, 130)
    await seed_mail(db, 60, subject="zebra")
    order = await ids(db, f"SELECT id FROM emails WHERE folder = 'inbox' ORDER BY {MAIL_ORDER}")
    subjects = {row["id"]: row["subject"] for row in await db.fetch("SELECT id, subject FROM emails")}
    await page.goto("/mail")
    rows, menu = page.locator("#mail-list li[data-mail-id]"), page.locator(".nyx-menu")
    await expect(rows).to_have_count(50)
    await scroll_to_the_end(page, rows, 190)
    assert [int(i) for i in await rows.evaluate_all("rows => rows.map((r) => r.dataset.mailId)")] == order
    await expect(page.locator("#mail-list + .nyx-pager")).to_be_hidden()

    # a row of the last page: its menu works, and trashing it keeps the place in the list
    target = page.locator(f"#mail-list li[data-mail-id='{order[185]}']")
    await target.click(button="right")
    await menu.get_by_role("menuitem", name="move to trash").click()
    await expect(target).to_have_count(0)
    await expect(rows).to_have_count(189)
    assert await page.locator("#mail-list").evaluate("list => list.parentElement.scrollTop") > 1000
    await page.locator(f"#mail-list li[data-mail-id='{order[186]}'] button").click()
    await expect(page.locator("#reader-subject")).to_have_text(subjects[order[186]])
    await page.keyboard.press("j")
    await expect(page.locator("#reader-subject")).to_have_text(subjects[order[187]])
    await shot(page, "mail-last-page")
    lists = [url for url in page.asked if url.startswith("/api/mail?")]
    assert len(lists) == 4 and sum("cursor=" in url for url in lists) == 3, lists

    # the search covers the whole folder, and "j" on the last loaded e-mail fetches the next page
    await page.fill("#mail-search", "zebra")
    await expect(rows).to_have_count(50)
    await expect(rows.first).to_contain_text("zebra")
    await rows.nth(49).locator("button").click()
    await expect(page.locator("#reader-subject")).to_contain_text("zebra")
    await page.keyboard.press("j")
    found = [i for i in order if subjects[i].startswith("zebra") and i != order[185]]
    await expect(page.locator("#reader-subject")).to_have_text(subjects[found[50]])


@pytest.mark.e2e
async def test_scrolling_the_jobs_list_and_live_updates(page, client, db):
    from playwright.async_api import expect

    await db.execute("DELETE FROM jobs")
    await seed_jobs(db, 130)
    order = await ids(db, "SELECT id FROM jobs ORDER BY created_at DESC, id DESC")
    running = order[110]  # on the third page
    await db.execute("UPDATE jobs SET status = 'running', progress = 40, finished_at = NULL WHERE id = $1", running)
    await page.goto("/jobs")
    rows, menu = page.locator("#jobs-body tr[data-job-id]"), page.locator(".nyx-menu")
    await expect(rows).to_have_count(50)
    await scroll_to_the_end(page, rows, 130)
    assert await rows.evaluate_all("rows => rows.map((r) => r.dataset.jobId)") == order

    # a row of the last page has its menu, and keeps the keyboard while the list updates itself
    row = page.locator(f"#jobs-body tr[data-job-id='{running}']")
    await expect(row).to_contain_text("running")
    await row.click(button="right")
    await expect(menu.get_by_role("menuitem", name="cancel (kill)")).to_be_visible()
    await page.keyboard.press("Escape")
    await row.focus()
    await page.evaluate("() => { window.marked = [...document.querySelectorAll('#jobs-body tr')]; }")
    page.asked.clear()

    # a new task appears on top and the running one finishes, without reading the loaded pages again
    new_id = (await client.post("/api/jobs/selftest", json={"count": 1, "seconds": 0.2})).json()["jobs"][0]
    await db.execute("UPDATE jobs SET status = 'succeeded', progress = 100, finished_at = now() WHERE id = $1", running)
    await expect(rows.first).to_have_attribute("data-job-id", new_id, timeout=10000)
    await expect(row).to_contain_text("succeeded", timeout=10000)
    await expect(rows.first).to_contain_text("succeeded", timeout=10000)
    await expect(rows).to_have_count(131)
    assert await page.evaluate("() => window.marked.every((tr) => tr.isConnected)"), "the loaded rows were not drawn again"
    await expect(row).to_be_focused()
    await shot(page, "jobs-live")
    lists = [url for url in page.asked if url.startswith("/api/jobs?")]
    assert lists and not any("cursor=" in url for url in lists), lists
    assert any(f"ids={running}" in url for url in lists), "a running task further down is followed by its id"

    # the arrow keys walk on into the next page; another filter starts from the top
    await page.select_option("#jobs-filter", "succeeded")
    await expect(rows).to_have_count(50)
    await rows.nth(49).focus()
    await page.keyboard.press("j")
    await expect(rows.nth(50)).to_be_focused()
    await page.select_option("#jobs-filter", "active")
    await expect(page.locator("#jobs-body")).to_contain_text("no tasks")
    short_id = (await client.post("/api/jobs/selftest", json={"count": 1, "seconds": 5})).json()["jobs"][0]
    await expect(page.locator(f"#jobs-body tr[data-job-id='{short_id}']")).to_contain_text("running", timeout=10000)
    await expect(page.locator("#jobs-body")).to_contain_text("no tasks", timeout=15000)  # finished: it left this filter by itself


@pytest.mark.e2e
async def test_settings_tables_load_page_by_page(page, client, db):
    from playwright.async_api import expect

    await db.execute("DELETE FROM memory_facts")
    await db.execute("DELETE FROM api_keys")
    await seed_keys(db, 60)
    await seed_facts(db, 70, dismissed_every=7)
    await page.goto("/settings#apikeys")
    keys, more = page.locator("#key-rows tr"), page.locator("#panel-apikeys .nyx-pager button")
    await expect(keys).to_have_count(50)
    await more.scroll_into_view_if_needed()
    await page.wait_for_timeout(400)
    await expect(keys).to_have_count(50)  # the text below this table stays in reach: its next page waits for the button
    await shot(page, "settings-keys")
    await more.click()
    await expect(keys).to_have_count(60)
    await keys.nth(58).get_by_role("button", name="revoke").click()
    await page.locator(".nyx-modal .nyx-btn-danger").click()
    await expect(keys.nth(58)).to_contain_text("revoked")
    await expect(keys).to_have_count(60)  # still both pages

    await page.locator("[data-tab=memory]").click()
    facts = page.locator("#mem-rows tr")
    await expect(facts.first).to_contain_text("paging fact")
    await scroll_to_the_end(page, facts, 60)
    await expect(page.locator("#mem-stats")).to_contain_text("60 active facts")
    gone = await facts.nth(55).locator("td").nth(2).inner_text()
    await facts.nth(55).get_by_role("button", name="dismiss").click()
    await expect(facts).to_have_count(59)
    await expect(page.locator("#mem-rows").get_by_text(gone, exact=True)).to_have_count(0)
    await expect(page.locator("#mem-stats")).to_contain_text("59 active facts")
    await page.locator("#mem-dismissed").check()
    await expect(page.locator("#mem-rows")).to_contain_text("dismissed")  # the list was read again from the top
    await scroll_to_the_end(page, facts, 70)
    await page.locator("[data-tab=security]").click()
    await expect(page.locator("#session-rows")).to_contain_text("this browser")
