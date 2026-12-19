"""Every list endpoint, over real HTTP, with more data than one page: it pages, it is complete, it stays small, and it
costs the same number of queries however much there is. A new list endpoint that forgets to page fails here too."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from neuronyx import models as m
from tests.helpers import queries

ROWS = 120
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
HEAVY = "long text " * 2000  # 20 KB in every column a list has no business loading
VECTOR = [0.01] * 768


def at(i: int) -> datetime:
    return NOW - timedelta(minutes=i // 3)  # three rows share every timestamp: ties must not break a page


# path -> (the list's key in the answer, model, one row)
LISTS = {
    "/api/conversations": ("conversations", m.Conversation, lambda i: {"title": f"chat {i}", "last_message_at": at(i), "pinned": i % 10 == 0}),
    "/api/jobs": ("jobs", m.Job, lambda i: {"kind": "test", "title": f"job {i}", "status": "done", "created_at": at(i), "result": {"text": HEAVY}, "payload": {"text": HEAVY}}),
    "/api/mail?folder=inbox": ("emails", m.Email, lambda i: {"folder": "inbox", "subject": f"mail {i}", "received_at": at(i), "body_text": HEAVY}),
    "/api/media": ("items", m.MediaItem, lambda i: {"kind": "audio", "title": f"song {i}", "file_name": f"{i}.mp3", "mime": "audio/mpeg", "created_at": at(i), "embedding": VECTOR}),
    "/api/notifications": ("items", m.Notification, lambda i: {"title": f"note {i}", "created_at": at(i)}),
    "/api/memory/facts": ("facts", m.MemoryFact, lambda i: {"kind": "event", "topic": "trip", "text": f"fact {i}", "created_at": at(i), "embedding": VECTOR}),
    "/api/todos?show=all": ("todos", m.Todo, lambda i: {"title": f"todo {i}", "priority": 1 + i % 3, "done": i % 5 == 0, "due_at": None if i % 4 else at(i)}),
    "/api/notes": ("notes", m.Note, lambda i: {"title": f"note {i}", "body": HEAVY, "pinned": i % 10 == 0, "updated_at": at(i), "embedding": VECTOR}),
    "/api/reminders": ("reminders", m.Reminder, lambda i: {"text": f"reminder {i}", "remind_at": NOW + timedelta(days=3650, minutes=i // 3), "delivered": i % 7 == 0}),
    "/api/plans": ("plans", m.Plan, lambda i: {"kind": "trip", "title": f"plan {i}", "output": HEAVY, "status": "done", "created_at": at(i)}),
    "/api/apikeys": ("keys", m.ApiKey, lambda i: {"name": f"key {i}", "prefix": f"nyx_{i}", "key_hash": f"{i:064x}", "created_at": at(i)}),
    "/api/recycle": ("items", m.RecycleItem, lambda i: {"original_path": f"old/{i}.txt", "stored_name": f"missing-{i}", "deleted_at": at(i)}),
    "/api/office/recent?kind=docx": ("files", m.WorkspaceFile, lambda i: {"rel_path": f"paging/{i}.docx", "kind": "docx", "updated_at": at(i), "scan_status": "clean"}),
    "/api/characters": ("characters", m.Character, lambda i: {"name": f"Person {i}", "persona": "x", "created_at": at(i)}),
    "/api/browser/history": ("visits", m.BrowserVisit, lambda i: {"url": f"https://example.org/{i}", "title": f"page {i}", "last_visit": at(i)}),
    "/api/browser/downloads": ("downloads", m.BrowserDownload, lambda i: {"url": f"https://example.org/{i}.zip", "status": "done", "created_at": at(i)}),
    "/api/browser/reading-list?view=all": ("items", m.ReadingItem, lambda i: {"url": f"https://example.org/read/{i}", "title": f"read {i}", "added_at": at(i), "markdown": HEAVY, "text": HEAVY}),
    "/api/browser/bookmarks": ("bookmarks", m.Bookmark, lambda i: {"url": f"https://example.org/mark/{i}", "title": f"mark {i}", "folder": ["", "work"][i % 2], "created_at": at(i)}),
    "/api/actions/pending": ("actions", m.Action, lambda i: {"kind": "draft_email", "title": f"proposal {i}", "status": "proposed", "created_at": at(i), "preview": {"body": HEAVY}}),
    "/api/vault/entries": ("entries", m.VaultEntry, lambda i: {"iv": "AAAAAAAAAAAAAAAA", "ct": "QUJDRA=="}),
}

# GET routes that are not growing lists, and why they need no cursor
NOT_PAGED = {
    "one item, a file or a stream": {
        "/api/actions/{action_id}", "/api/browser/reading-list/{item_id}", "/api/browser/sites/{host}", "/api/browser/media",
        "/api/characters/{character_id}/photo", "/api/characters/{character_id}/voice", "/api/chat/images/{file_id}",
        "/api/images/{job_id}/{index}", "/api/jobs/{job_id}", "/api/jobs/{job_id}/events", "/api/mail/{email_id}", "/api/media/{media_id}",
        "/api/media/{media_id}/stream", "/api/office/files/{file_id}", "/api/office/files/{file_id}/background",
        "/api/office/files/{file_id}/download", "/api/office/files/{file_id}/versions/{version_no}/download", "/api/plans/{plan_id}",
        "/api/files/download", "/api/files/preview", "/api/vault", "/api/notes/{note_id}", "/api/todos/{todo_id}",
        "/api/characters/{character_id}", "/api/browser/downloads/{download_id}",
    },
    "status, settings or a fixed set": {
        "/api/browser/engine", "/api/browser/prefs", "/api/browser/reading-list/count", "/api/chat/vision", "/api/images/status",
        "/api/mail/status", "/api/office/themes", "/api/settings/theme", "/api/settings/overview", "/api/speech/status",
        "/api/system/status", "/api/system/neofetch", "/api/terminal/commands", "/api/terminal/complete", "/api/tts/voices",
        "/api/browser/engine/tabs/{tab_id}/blocked", "/api/media/facets",
    },
    "a short list with its own small cap": {"/api/browser/suggest", "/api/suggestions", "/api/search", "/api/settings/sessions"},
    "a complete export, read in batches": {"/api/browser/bookmarks/export", "/api/browser/blocker/export", "/api/conversations/{conversation_id}/export"},
}
PAGED_ELSEWHERE = {  # they need an id, a folder or files on disk: tested in test_paging_chat / _files / _browser
    "/api/conversations/{conversation_id}/messages", "/api/office/files/{file_id}/versions", "/api/files", "/api/files/quarantine",
    "/api/browser/bookmarks/folders", "/api/browser/sites/{host}/components",
}


@pytest.fixture
async def maker(app_url):
    engine = create_async_engine(os.environ["NYX_DATABASE_URL"])
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def with_params(path: str, **params) -> str:
    extra = "&".join(f"{k}={v}" for k, v in params.items() if v is not None)
    return path + ("&" if "?" in path else "?") + extra if extra else path


async def walk(client, path: str, key: str, limit: int) -> list[dict]:
    items, cursor = [], None
    for _ in range(200):
        resp = await client.get(with_params(path, limit=limit, cursor=cursor))
        assert resp.status_code == 200, (path, resp.text[:300])
        data = resp.json()
        assert len(data[key]) <= limit
        items += data[key]
        cursor = data["next_cursor"]
        if cursor is None:
            return items
        assert data[key], f"{path}: an empty page with a next_cursor"
    raise AssertionError(f"{path}: paging never ends")


def identity(item: dict):
    return item.get("id") or item.get("url") or item.get("rel_path")


@pytest.mark.parametrize("path", sorted(LISTS))
async def test_every_list_pages(client, maker, path):
    key, model, row = LISTS[path]
    async with maker() as db:
        existing = {"characters"} & {model.__tablename__}  # keep the built-in character
        if not existing:
            await db.execute(delete(model))
        await db.execute(insert(model), [row(i) for i in range(ROWS)])
        if model is m.VaultEntry:
            await db.execute(delete(m.VaultMeta))
            await db.execute(insert(m.VaultMeta), [{"id": 1, "iterations": 600_000, "salt": "A" * 24, "check_iv": "A" * 16, "check_ct": "QUJDRA=="}])
        await db.commit()
    try:
        resp = await client.get(path)
        assert resp.status_code == 200, resp.text[:300]
        assert len(resp.json()[key]) <= 200
        assert (await client.get(with_params(path, limit=50))).json()["next_cursor"], f"{path} does not page"
        assert len(resp.content) < 400_000, f"{path}: {len(resp.content)} bytes for one page - it sends text the list does not show"
        items = await walk(client, path, key, 50)
        ids = [identity(item) for item in items]
        assert len(ids) == len(set(ids)), f"{path}: rows repeat across pages"
        assert len(ids) >= ROWS, f"{path}: only {len(ids)} of {ROWS} rows can be reached"
        assert [identity(i) for i in await walk(client, path, key, 7)] == ids, f"{path}: the order depends on the page size"
        small, large = await client.get(with_params(path, limit=3)), await client.get(with_params(path, limit=100))
        assert queries(small) == queries(large) <= 6, f"{path}: {queries(small)} queries for 3 rows, {queries(large)} for 100"
        for bad, status in ((with_params(path, limit=201), 422), (with_params(path, limit=0), 422), (with_params(path, cursor="garbage"), 400)):
            assert (await client.get(bad)).status_code == status, bad
    finally:
        async with maker() as db:
            stmt = delete(model)
            if model is m.Character:
                stmt = stmt.where(m.Character.is_builtin.is_(False))
            await db.execute(stmt)
            if model is m.VaultEntry:
                await db.execute(delete(m.VaultMeta))
            await db.commit()


async def test_many_readers_at_once(client, maker):
    """Sixty list requests together: every answer is right, and none waits for a huge result."""
    async with maker() as db:
        await db.execute(delete(m.Note))
        await db.execute(insert(m.Note), [LISTS["/api/notes"][2](i) for i in range(ROWS)])
        await db.commit()
    answers = await asyncio.gather(*(client.get(p) for p in ["/api/notes", "/api/conversations", "/api/jobs", "/api/mail", "/api/media", "/api/todos"] * 10))
    assert all(a.status_code == 200 for a in answers)
    assert all(len(a.json()["notes"]) == 50 for a in answers[::6])
    async with maker() as db:
        await db.execute(delete(m.Note))
        await db.commit()


def test_no_list_endpoint_is_forgotten():
    """Adding a GET route means deciding: page it (LISTS) or say why not (NOT_PAGED)."""
    from neuronyx.main import app

    known = {path.partition("?")[0] for path in LISTS} | PAGED_ELSEWHERE | set().union(*NOT_PAGED.values())
    # openapi() and not app.routes: newer FastAPI versions keep included routers there, not their routes
    routes = {path for path, methods in app.openapi()["paths"].items() if "get" in methods and path.startswith("/api/")}
    assert len(routes) > 50
    assert routes - known == set(), "new GET routes: page them, or list them in NOT_PAGED with the reason"
    assert known - routes == set(), "routes that no longer exist"


OPEN = {"/healthz", "/login", "/legal", "/favicon.ico", "/api/auth/login"}  # everything else needs a session or an API key


async def test_every_endpoint_refuses_strangers(app_url):
    """Every operation of the app, called with no login at all: none may answer with data or do anything."""
    import httpx

    from neuronyx.main import app

    calls = [(method.upper(), path) for path, methods in app.openapi()["paths"].items() if path not in OPEN for method in methods]
    assert len(calls) > 200
    async with httpx.AsyncClient(base_url=app_url, timeout=30, follow_redirects=False) as stranger:
        for method, path in calls:
            url = path
            while "{" in url:  # any value will do: the login is checked first
                head, _, rest = url.partition("{")
                url = head + "1" + rest.partition("}")[2]
            resp = await stranger.request(method, url, json={} if method in ("POST", "PUT", "PATCH") else None)
            to_login = resp.status_code in (302, 303, 307) and "/login" in resp.headers.get("location", "")
            assert resp.status_code in (401, 403) or to_login, f"{method} {path} answered a stranger with {resp.status_code}: {resp.text[:120]}"
