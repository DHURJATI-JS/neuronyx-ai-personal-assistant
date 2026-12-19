"""Built-in browser reading list (PostgreSQL, single user).

"Save for later" keeps an OFFLINE COPY of the page as reader mode shows it: Markdown for reading and plain text for
the AI, together capped at NYX_BROWSER_READING_COPY_KB. The server fetches the page itself with the same SSRF-safe
fetcher as every page; a client never supplies page content. One row per address: saving an address again refreshes
its copy, moves it back to the top as unread and keeps the summary and reading position when the text did not change.
Reading progress (0-1 of the scrollable height of the saved copy) is saved while the user scrolls; crossing 90 %
marks the item read. A list is one page: one query plus one for the counts; every write is a single statement (no
N+1). The list keeps NYX_BROWSER_READING_CAP items (read ones are pruned first, oldest first).
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import defer, undefer

from ..config import get_settings
from ..core.paging import DEFAULT_PAGE, fetch_page
from ..db import session_scope
from ..models import ReadingItem
from . import browser
from .browser_library import LibraryError, _contains, _iso, clean_text, clean_url

READ_AT = 0.9  # progress that counts as "read to the end"
MAX_SUMMARY = 20000
SUMMARY_PREVIEW = 1500  # characters of the AI summary in a list ("summary_cut": the item itself has the rest)
EXCERPT = 280
GONE = "this reading-list item is gone"
ORDERS = {
    "newest": (ReadingItem.added_at.desc(), ReadingItem.id.desc()),
    "shortest": (ReadingItem.words.asc(), ReadingItem.added_at.desc(), ReadingItem.id.desc()),
}


def item_json(row: ReadingItem, *, copy: bool = False, summary: str | None = None) -> dict[str, Any]:
    out = {"id": row.id, "url": row.url, "title": row.title, "site": row.site, "excerpt": row.excerpt,
           "words": row.words, "minutes": row.minutes, "summary": row.summary if summary is None else summary, "progress": round(row.progress or 0.0, 4),
           "scroll": row.scroll, "read": row.read_at is not None, "read_at": _iso(row.read_at),
           "added_at": _iso(row.added_at), "saved_at": _iso(row.saved_at), "truncated": row.truncated,
           "copy_bytes": row.copy_bytes}
    if copy:
        out["markdown"] = row.markdown
    return out


def _cut(value: str, limit: int) -> tuple[str, bool]:
    data = value.encode("utf-8")
    if len(data) <= limit:
        return value, False
    head = data[:max(0, limit)].decode("utf-8", "ignore")
    at = head.rfind("\n\n")
    if at > len(head) // 2:  # end at a paragraph, so no Markdown construct is cut in half
        head = head[:at]
    return head.rstrip(), True


def cap_copy(markdown: str, text: str, budget: int) -> tuple[str, str, bool]:
    """Fit the offline copy into ``budget`` bytes: the plain text (for the AI) gets at most a third, the reader
    Markdown gets the rest. Returns (markdown, text, truncated)."""
    text_part, cut_text = _cut(text, budget // 3)
    md_part, cut_md = _cut(markdown, budget - len(text_part.encode("utf-8")))
    return md_part, text_part, cut_text or cut_md


def excerpt_of(page: dict[str, Any]) -> str:
    description = clean_text(page.get("description"), EXCERPT)
    if description:
        return description
    text = " ".join((page.get("text") or "")[:EXCERPT * 3].split())
    if len(text) > EXCERPT:
        text = text[:EXCERPT].rsplit(" ", 1)[0] + "…"
    return text


async def _counts(db) -> dict[str, int]:
    unread, total = (await db.execute(
        select(func.count(ReadingItem.id).filter(ReadingItem.read_at.is_(None)), func.count(ReadingItem.id))
    )).one()
    return {"unread": int(unread), "read": int(total) - int(unread), "total": int(total)}


async def count_items() -> dict[str, int]:
    async with session_scope() as db:
        return await _counts(db)


async def _prune(db) -> int:
    """Keep the newest NYX_BROWSER_READING_CAP items; read ones go first (unread sort before read)."""
    cap = max(1, get_settings().browser_reading_cap)
    extra = (select(ReadingItem.id)
             .order_by(ReadingItem.read_at.is_not(None), ReadingItem.added_at.desc(), ReadingItem.id.desc())
             .offset(cap))
    result = await db.execute(delete(ReadingItem).where(ReadingItem.id.in_(extra)).returning(ReadingItem.id)
                              .execution_options(synchronize_session=False))
    return len(result.scalars().all())


# ------------------------------------------------------------------- saving
async def save(url: str, *, private: bool = False, summary: str | None = None, page: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fetch the page now (fresh, SSRF-safe) - or take a live tab's rendered page - and keep its reader copy. Saving an
    address again refreshes the copy."""
    url = clean_url(url)
    if page is None:
        try:
            page = await browser.load(url, fresh=True, private=private)
        except browser.BrowseError as exc:
            raise LibraryError(str(exc), exc.status) from exc
    if page.get("kind") not in ("page", "text"):
        raise LibraryError("only web pages can be saved for later - use download for files", 415)
    status = int(page.get("status") or 200)
    if status >= 400:
        raise LibraryError(f"that address answered HTTP {status}, so there is nothing to save", 422)
    budget = max(4, get_settings().browser_reading_copy_kb) * 1024
    markdown, text, truncated = cap_copy(page.get("markdown") or "", page.get("text") or "", budget)
    if not text.strip():
        raise LibraryError("this page has no readable text to save", 422)
    final_url = clean_url(page.get("url") or url)  # the address after redirects
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "title": clean_text(page.get("title"), 300) or (urlsplit(final_url).hostname or final_url),
        "site": clean_text(page.get("site"), 120), "excerpt": excerpt_of(page),
        "words": int(page.get("words") or 0), "minutes": int(page.get("reading_minutes") or 0),
        "markdown": markdown, "text": text, "copy_hash": digest,
        "copy_bytes": len(markdown.encode("utf-8")) + len(text.encode("utf-8")),
        "truncated": truncated or bool(page.get("truncated")), "saved_at": now, "updated_at": now, "added_at": now,
    }
    async with session_scope() as db:
        old = (await db.execute(select(ReadingItem.id, ReadingItem.copy_hash).where(ReadingItem.url == final_url))).one_or_none()
        same = old is not None and old.copy_hash == digest
        values = {"url": final_url, **fields, "progress": 0.0, "scroll": 0, "summary": ""}
        updates = {**fields, "read_at": None}  # saved again = back on top, unread
        if not same:  # the text changed: the old summary and reading position no longer fit
            updates.update(progress=0.0, scroll=0, summary="")
        if summary and summary.strip():
            values["summary"] = updates["summary"] = summary.strip()[:MAX_SUMMARY]
        stmt = pg_insert(ReadingItem).values(**values)
        stmt = stmt.on_conflict_do_update(index_elements=[ReadingItem.url], set_=updates).returning(ReadingItem)
        row = (await db.execute(stmt)).scalar_one()
        item = item_json(row)
        pruned = await _prune(db)
        tally = await _counts(db)
    return {"item": item, "created": old is None, "same_copy": same, "pruned": pruned, "counts": tally}


# ------------------------------------------------------------------ reading
async def list_items(query: str = "", view: str = "all", sort: str = "newest", *, limit: int = DEFAULT_PAGE,
                     cursor: str | None = None) -> dict[str, Any]:
    # the offline copy columns are deferred in the model: never loaded for a list. Long summaries are cut.
    stmt = select(ReadingItem, func.left(ReadingItem.summary, SUMMARY_PREVIEW), func.length(ReadingItem.summary) > SUMMARY_PREVIEW)
    stmt = stmt.options(defer(ReadingItem.summary))
    if view == "unread":
        stmt = stmt.where(ReadingItem.read_at.is_(None))
    elif view == "read":
        stmt = stmt.where(ReadingItem.read_at.is_not(None))
    needle = " ".join(query.split())
    if needle:
        stmt = stmt.where(or_(*(_contains(column, needle) for column in (
            ReadingItem.title, ReadingItem.url, ReadingItem.site, ReadingItem.excerpt, ReadingItem.summary))))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, ORDERS[sort], limit=limit, cursor=cursor, tag=sort)
        tally = await _counts(db)
    items = [{**item_json(row, summary=summary), "summary_cut": cut} for row, summary, cut in page.items]
    return {"items": items, "counts": tally, "next_cursor": page.next_cursor}


async def get_item(item_id: int) -> dict[str, Any]:
    """One item with its offline copy (Markdown)."""
    async with session_scope() as db:
        row = (await db.execute(select(ReadingItem).options(undefer(ReadingItem.markdown))
                                .where(ReadingItem.id == item_id))).scalar_one_or_none()
        if row is None:
            raise LibraryError(GONE, 404)
        return item_json(row, copy=True)


async def brief(item_id: int) -> dict[str, Any]:
    async with session_scope() as db:
        row = (await db.execute(select(ReadingItem.id, ReadingItem.url, ReadingItem.title)
                                .where(ReadingItem.id == item_id))).one_or_none()
    if row is None:
        raise LibraryError(GONE, 404)
    return {"id": row.id, "url": row.url, "title": row.title}


async def saved_page(item_id: int) -> dict[str, Any] | None:
    """The saved copy as a page for the summarize / ask jobs (works when the live page is gone)."""
    async with session_scope() as db:
        row = (await db.execute(select(ReadingItem).options(undefer(ReadingItem.text))
                                .where(ReadingItem.id == item_id))).scalar_one_or_none()
        if row is None:
            return None
        return {"url": row.url, "title": row.title, "site": row.site, "text": row.text, "item_id": row.id,
                "saved_at": _iso(row.saved_at)}


async def lookup(url: str) -> dict[str, Any] | None:
    """Is this address in the reading list? (for the toolbar button of an open page)"""
    async with session_scope() as db:
        row = (await db.execute(select(ReadingItem.id, ReadingItem.read_at, ReadingItem.progress, ReadingItem.saved_at)
                                .where(ReadingItem.url == url))).one_or_none()
    if row is None:
        return None
    return {"id": row.id, "read": row.read_at is not None, "progress": round(row.progress or 0.0, 4), "saved_at": _iso(row.saved_at)}


# ------------------------------------------------------------------ changes
async def update_item(item_id: int, *, read: bool | None = None, progress: float | None = None,
                      scroll: int | None = None) -> dict[str, Any]:
    """Mark read / unread and save the reading position. Progress crossing 90 % (from below) marks the item read,
    so an item marked unread on purpose is not marked read again just by reopening it at the end."""
    async with session_scope() as db:
        row = (await db.execute(select(ReadingItem).where(ReadingItem.id == item_id).with_for_update())).scalar_one_or_none()
        if row is None:
            raise LibraryError(GONE, 404)
        now = datetime.now(UTC)
        was_read = row.read_at is not None
        auto = False
        if progress is not None:
            value = min(1.0, max(0.0, float(progress)))
            if read is None and not was_read and value >= READ_AT > (row.progress or 0.0):
                row.read_at = now
                auto = True
            row.progress = value
        if scroll is not None:
            row.scroll = max(0, min(int(scroll), 50_000_000))
        if read is True and row.read_at is None:
            row.read_at = now
        elif read is False:
            row.read_at = None
        row.updated_at = now
        await db.flush()
        item = item_json(row)
        tally = await _counts(db) if (row.read_at is not None) != was_read else None
    return {"item": item, "auto_read": auto, "counts": tally}


async def store_summary(summary: str, *, item_id: int | None = None, url: str | None = None) -> bool:
    """Keep a finished summary on the item (by id, or by address for a summary of the live page)."""
    if not summary.strip() or (item_id is None and not url):
        return False
    stmt = update(ReadingItem).values(summary=summary.strip()[:MAX_SUMMARY], updated_at=datetime.now(UTC))
    stmt = stmt.where(ReadingItem.id == item_id) if item_id is not None else stmt.where(ReadingItem.url == url)
    async with session_scope() as db:
        result = await db.execute(stmt.returning(ReadingItem.id).execution_options(synchronize_session=False))
        return result.scalar_one_or_none() is not None


async def remove_item(item_id: int) -> dict[str, Any]:
    async with session_scope() as db:
        result = await db.execute(delete(ReadingItem).where(ReadingItem.id == item_id).returning(ReadingItem.id)
                                  .execution_options(synchronize_session=False))
        if result.scalar_one_or_none() is None:
            raise LibraryError(GONE, 404)
        return {"ok": True, "counts": await _counts(db)}


async def bulk(action: str, ids: list[int]) -> dict[str, Any]:
    """Mark many items read / unread, or remove them - one statement."""
    wanted = sorted({int(i) for i in ids})
    if not wanted:
        raise LibraryError("pick at least one item")
    now = datetime.now(UTC)
    if action == "remove":
        stmt = delete(ReadingItem).where(ReadingItem.id.in_(wanted))
    elif action == "read":
        stmt = update(ReadingItem).where(ReadingItem.id.in_(wanted), ReadingItem.read_at.is_(None)).values(read_at=now, updated_at=now)
    elif action == "unread":
        stmt = update(ReadingItem).where(ReadingItem.id.in_(wanted), ReadingItem.read_at.is_not(None)).values(read_at=None, updated_at=now)
    else:
        raise LibraryError("action must be read, unread or remove")
    async with session_scope() as db:
        result = await db.execute(stmt.returning(ReadingItem.id).execution_options(synchronize_session=False))
        changed = len(result.scalars().all())
        tally = await _counts(db)
    return {"changed": changed, "counts": tally}


async def clear_read() -> dict[str, Any]:
    async with session_scope() as db:
        deleted = (await db.execute(delete(ReadingItem).where(ReadingItem.read_at.is_not(None)))).rowcount
        tally = await _counts(db)
    return {"deleted": deleted, "counts": tally}
