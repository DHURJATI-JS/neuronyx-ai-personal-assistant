"""Cursor pagination core (neuronyx/core/paging.py) and the index migration that keeps it cheap."""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import case, func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from neuronyx.core.paging import FAR_FUTURE, decode_cursor, encode_cursor, fetch_page, list_page
from neuronyx.models import Base, Note, Todo

NOW = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)


@pytest.fixture
async def maker(app_url):
    engine = create_async_engine(os.environ["NYX_DATABASE_URL"])
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def walk(maker, stmt, order, limit, tag="") -> list:
    seen, cursor, pages = [], None, 0
    while True:
        async with maker() as db:
            page = await fetch_page(db, stmt, order, limit=limit, cursor=cursor, tag=tag)
        assert len(page.items) <= limit
        seen += page.items
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            return seen
        assert pages < 100, "the cursor does not advance"


async def test_pages_cover_every_row_once_in_order(maker, db):
    """Ties in every column but the id, one direction: the index-friendly row comparison."""
    await db.execute("DELETE FROM notes")
    async with maker() as s:
        s.add_all([Note(title=f"n{i}", pinned=i % 5 == 0, updated_at=NOW - timedelta(minutes=i // 4)) for i in range(53)])
        await s.commit()
    order = [Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc()]
    async with maker() as s:
        expected = (await s.execute(select(Note.id).order_by(*order))).scalars().all()
    for limit in (1, 7, 53, 100):
        assert [n.id for n in await walk(maker, select(Note), order, limit)] == expected
    await db.execute("DELETE FROM notes")


async def test_mixed_directions_and_missing_dates(maker, db):
    await db.execute("DELETE FROM todos")
    async with maker() as s:
        s.add_all([Todo(title=f"t{i}", done=i % 7 == 0, priority=1 + i % 3, due_at=None if i % 4 == 0 else NOW + timedelta(days=i % 6)) for i in range(47)])
        await s.commit()
    due = func.coalesce(Todo.due_at, FAR_FUTURE)
    order = [Todo.done.asc(), Todo.priority.asc(), case((Todo.due_at.is_(None), 1), else_=0).asc(), due.asc(), Todo.id.desc()]
    async with maker() as s:
        expected = (await s.execute(select(Todo.id).order_by(*order))).scalars().all()
    assert len(expected) == 47
    for limit in (1, 5, 46, 47):
        assert [t.id for t in await walk(maker, select(Todo), order, limit)] == expected
    await db.execute("DELETE FROM todos")


async def test_nothing_is_skipped_or_repeated_while_rows_come_and_go(maker, db):
    await db.execute("DELETE FROM notes")
    async with maker() as s:
        s.add_all([Note(title=f"n{i}", updated_at=NOW - timedelta(minutes=i)) for i in range(20)])
        await s.commit()
    order = [Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc()]
    async with maker() as s:
        first = await fetch_page(s, select(Note), order, limit=10)
    async with maker() as s:  # with OFFSET the new row would repeat n9 and the deleted one would skip n10
        s.add(Note(title="new", updated_at=NOW + timedelta(minutes=1)))
        await s.delete(await s.get(Note, first.items[2].id))
        await s.commit()
        second = await fetch_page(s, select(Note), order, limit=10, cursor=first.next_cursor)
    assert [n.title for n in first.items + second.items] == [f"n{i}" for i in range(20)] and second.next_cursor is None
    await db.execute("DELETE FROM notes")


async def test_tuple_selects_keep_their_shape(maker, db):
    await db.execute("DELETE FROM notes")
    async with maker() as s:
        s.add_all([Note(title=f"n{i}") for i in range(3)])
        await s.commit()
        page = await fetch_page(s, select(Note.id, Note.title), [Note.id.asc()], limit=2)
    assert [title for _id, title in page.items] == ["n0", "n1"] and page.next_cursor
    await db.execute("DELETE FROM notes")


def forged(*values) -> str:
    return base64.urlsafe_b64encode(json.dumps(list(values)).encode()).decode().rstrip("=")


@pytest.mark.parametrize("cursor", [
    "!!!", "AAAA", "%00", forged(), forged("", True, NOW.isoformat()), forged("other", True, NOW.isoformat(), 1),
    forged("", "yes", NOW.isoformat(), 1), forged("", True, "yesterday", 1), forged("", True, "2026-01-01T00:00:00", 1),
    forged("", True, NOW.isoformat(), 2**40), forged("", True, NOW.isoformat(), "1; DROP TABLE notes"), forged("", 1, None, True),
    base64.urlsafe_b64encode(b"[" * 800).decode(),
])
async def test_a_broken_or_forged_cursor_is_a_400_not_a_crash(maker, cursor):
    async with maker() as s:
        with pytest.raises(HTTPException) as err:
            await fetch_page(s, select(Note), [Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc()], limit=5, cursor=cursor)
    assert err.value.status_code == 400


def test_cursor_round_trip_and_null_keys():
    cursor = encode_cursor([True, NOW, 7, "ünï/cödé"], "newest")
    assert decode_cursor(cursor, "newest", 4) == [True, NOW.isoformat(), 7, "ünï/cödé"]
    with pytest.raises(TypeError):
        encode_cursor([None])


def test_lists_that_are_not_in_the_database():
    names = sorted(f"file-{i:03}" for i in range(25))
    first = list_page(names, lambda n: (n,), limit=10)
    names.remove("file-009")  # the very last item of the page disappears
    names.insert(0, "file-")
    second = list_page(names, lambda n: (n,), limit=10, cursor=first.next_cursor)
    third = list_page(names, lambda n: (n,), limit=10, cursor=second.next_cursor)
    assert first.items + second.items + third.items == [f"file-{i:03}" for i in range(25)] and third.next_cursor is None
    assert list_page([], lambda n: (n,), limit=10, cursor=first.next_cursor).items == []
    with pytest.raises(HTTPException):
        list_page(names, lambda n: (n,), limit=10, cursor=forged("", 5))


async def test_an_existing_install_gets_the_new_indexes(maker):
    """create_all never touches a table that already exists: the migration has to add indexes itself."""
    from neuronyx.db import _add_missing_indexes

    wanted = {index.name for table in Base.metadata.sorted_tables for index in table.indexes}
    async with maker() as s:
        for name in ("ix_notes_page", "ix_emails_page", "ix_messages_conv_id"):
            await s.execute(text(f"DROP INDEX {name}"))
        await s.run_sync(lambda sync: _add_missing_indexes(sync.connection()))
        have = set((await s.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"))).scalars())
        await s.commit()
    assert wanted <= have


async def test_a_deep_page_reads_the_index_not_the_table(maker, db):
    """The point of it all: page 190 costs the same as page 1 (OFFSET would read 9,500 rows first)."""
    await db.execute("DELETE FROM notes")
    await db.execute("""INSERT INTO notes (title, body, pinned, created_at, updated_at)
        SELECT 'n' || i, 'x', false, now(), now() - i * interval '1 minute' FROM generate_series(1, 10000) i""")
    await db.execute("ANALYZE notes")
    order = [Note.pinned.desc(), Note.updated_at.desc(), Note.id.desc()]
    async with maker() as s:
        row = (await s.execute(select(Note.updated_at, Note.id).where(Note.title == "n9500"))).one()
        page = await fetch_page(s, select(Note), order, limit=50, cursor=encode_cursor([False, row.updated_at, row.id]))
        assert page.items[0].title == "n9501" and len(page.items) == 50
    plan = await db.fetchval("""EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT * FROM notes
        WHERE (pinned, updated_at, id) < (false, $1, $2) ORDER BY pinned DESC, updated_at DESC, id DESC LIMIT 51""", row.updated_at, row.id)
    top = json.loads(plan)[0]["Plan"]
    scan = top["Plans"][0]
    assert scan["Node Type"] == "Index Scan" and scan["Index Name"] == "ix_notes_page"
    assert top["Shared Hit Blocks"] + top["Shared Read Blocks"] < 60, "reads only its own page"
    await db.execute("DELETE FROM notes")


async def test_indexing_a_note_for_search_is_not_an_edit(maker, db):
    """The embedding worker writes to the row in the background: "last edited" must stay, or old notes jump to the top."""
    from tests.helpers import wait_until

    async with maker() as s:
        note = Note(title="from last year", body="old thoughts", updated_at=NOW - timedelta(days=90))
        s.add(note)
        await s.commit()

    async def indexed():
        return await db.fetchval("SELECT embedding IS NOT NULL FROM notes WHERE id = $1", note.id)

    await wait_until(indexed, timeout=30)
    assert await db.fetchval("SELECT updated_at FROM notes WHERE id = $1", note.id) == NOW - timedelta(days=90)
    await db.execute("DELETE FROM notes")
