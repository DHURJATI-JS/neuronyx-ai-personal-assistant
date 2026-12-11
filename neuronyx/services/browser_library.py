"""Built-in browser history and bookmarks (PostgreSQL, single user).

History: one row per address, upserted on every visit (visit count + last visit), never from private tabs or for
search-results pages, capped to the newest NYX_BROWSER_HISTORY_CAP rows. Bookmarks: one per address, one folder
level ("" = the bookmarks bar), optional saved summary, Netscape bookmark HTML export / import (parsed with lxml,
no regex, http(s) only). Every list is one query; writes are single statements (no N+1).
"""

from __future__ import annotations

import html
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from lxml import etree
from lxml import html as lhtml
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..config import get_settings
from ..db import session_scope
from ..models import Bookmark, BrowserVisit

BAR_NAMES = {"bookmarks bar", "bookmarks toolbar", "favorites bar", "favourites bar", "toolbar", "bookmarks menu"}
MAX_IMPORT = 5000


class LibraryError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def clean_url(url: str) -> str:
    value = (url or "").strip()
    parts = urlsplit(value)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc or len(value) > 2048:
        raise LibraryError("only http:// and https:// addresses (up to 2048 characters)")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in value):
        raise LibraryError("the address contains spaces or control characters")
    return value


def clean_text(value: str | None, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def visit_json(row: BrowserVisit) -> dict[str, Any]:
    return {"id": row.id, "url": row.url, "title": row.title, "site": row.site, "visits": row.visits,
            "first_visit": _iso(row.first_visit), "last_visit": _iso(row.last_visit)}


def bookmark_json(row: Bookmark) -> dict[str, Any]:
    return {"id": row.id, "url": row.url, "title": row.title, "folder": row.folder, "summary": row.summary,
            "position": row.position, "created_at": _iso(row.created_at), "updated_at": _iso(row.updated_at)}


def _contains(column, needle: str):
    """Plain substring match, case-insensitive (strpos - no LIKE wildcards, no regex)."""
    return func.strpos(func.lower(column), needle.lower()) > 0


# ------------------------------------------------------------------ history
async def record_visit(url: str, title: str, site: str) -> None:
    """Upsert one visit, then keep only the newest rows (two statements, one transaction)."""
    now = datetime.now(UTC)
    stmt = pg_insert(BrowserVisit).values(url=url[:2048], title=clean_text(title, 300), site=clean_text(site, 120),
                                          visits=1, first_visit=now, last_visit=now)
    stmt = stmt.on_conflict_do_update(
        index_elements=[BrowserVisit.url],
        set_={"title": stmt.excluded.title, "site": stmt.excluded.site, "visits": BrowserVisit.visits + 1, "last_visit": now},
    )
    cap = max(10, get_settings().browser_history_cap)
    async with session_scope() as db:
        await db.execute(stmt)
        older = select(BrowserVisit.id).order_by(BrowserVisit.last_visit.desc(), BrowserVisit.id.desc()).offset(cap)
        await db.execute(delete(BrowserVisit).where(BrowserVisit.id.in_(older)))


async def list_history(query: str = "", limit: int = 300, before: datetime | None = None) -> list[dict[str, Any]]:
    stmt = select(BrowserVisit)
    if query.strip():
        stmt = stmt.where(or_(_contains(BrowserVisit.title, query.strip()), _contains(BrowserVisit.url, query.strip())))
    if before is not None:
        stmt = stmt.where(BrowserVisit.last_visit < before)
    async with session_scope() as db:
        rows = (await db.execute(stmt.order_by(BrowserVisit.last_visit.desc(), BrowserVisit.id.desc()).limit(limit))).scalars().all()
    return [visit_json(r) for r in rows]


async def delete_visit(visit_id: int) -> bool:
    async with session_scope() as db:
        result = await db.execute(delete(BrowserVisit).where(BrowserVisit.id == visit_id).returning(BrowserVisit.id))
        return result.scalar_one_or_none() is not None


def range_start(span: str, tz_offset_minutes: int = 0, now: datetime | None = None) -> datetime | None:
    """Start of "hour" / "today" (the user's local day) / "all" (None = everything)."""
    now = now or datetime.now(UTC)
    if span == "hour":
        return now - timedelta(hours=1)
    if span == "today":
        local = now - timedelta(minutes=tz_offset_minutes)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight + timedelta(minutes=tz_offset_minutes)
    if span == "all":
        return None
    raise LibraryError("range must be hour, today or all")


async def clear_history(span: str, tz_offset_minutes: int = 0) -> int:
    since = range_start(span, tz_offset_minutes)
    stmt = delete(BrowserVisit)
    if since is not None:
        stmt = stmt.where(BrowserVisit.last_visit >= since)
    async with session_scope() as db:
        result = await db.execute(stmt.returning(BrowserVisit.id))
        return len(result.scalars().all())


# ---------------------------------------------------------------- bookmarks
async def list_bookmarks() -> list[dict[str, Any]]:
    async with session_scope() as db:
        rows = (await db.execute(select(Bookmark).order_by(Bookmark.folder, Bookmark.position, Bookmark.created_at, Bookmark.id))).scalars().all()
    return [bookmark_json(r) for r in rows]


async def save_bookmark(url: str, title: str = "", folder: str = "", summary: str | None = None) -> dict[str, Any]:
    """Add a bookmark, or update the one that already has this address."""
    url = clean_url(url)
    values: dict[str, Any] = {"url": url, "title": clean_text(title, 300) or (urlsplit(url).hostname or url),
                              "folder": clean_text(folder, 80)}
    updates: dict[str, Any] = {"title": values["title"], "folder": values["folder"], "updated_at": datetime.now(UTC)}
    if summary is not None:
        values["summary"] = str(summary)[:20000]
        updates["summary"] = values["summary"]
    stmt = pg_insert(Bookmark).values(**values)
    stmt = stmt.on_conflict_do_update(index_elements=[Bookmark.url], set_=updates).returning(Bookmark)
    async with session_scope() as db:
        row = (await db.execute(stmt)).scalar_one()
        return bookmark_json(row)


async def update_bookmark(bookmark_id: int, *, title: str | None = None, folder: str | None = None) -> dict[str, Any]:
    changes: dict[str, Any] = {"updated_at": datetime.now(UTC)}
    if title is not None:
        changes["title"] = clean_text(title, 300) or "untitled"
    if folder is not None:
        changes["folder"] = clean_text(folder, 80)
    async with session_scope() as db:
        row = (await db.execute(update(Bookmark).where(Bookmark.id == bookmark_id).values(**changes).returning(Bookmark))).scalar_one_or_none()
        if row is None:
            raise LibraryError("bookmark not found", 404)
        return bookmark_json(row)


async def delete_bookmark(bookmark_id: int) -> bool:
    async with session_scope() as db:
        result = await db.execute(delete(Bookmark).where(Bookmark.id == bookmark_id).returning(Bookmark.id))
        return result.scalar_one_or_none() is not None


async def suggest(query: str, limit: int = 8) -> list[dict[str, Any]]:
    """Address-bar suggestions: bookmarks first, then history (two queries)."""
    needle = query.strip()
    if not needle:
        return []
    async with session_scope() as db:
        marks = (await db.execute(
            select(Bookmark).where(or_(_contains(Bookmark.title, needle), _contains(Bookmark.url, needle)))
            .order_by(Bookmark.updated_at.desc()).limit(limit)
        )).scalars().all()
        seen = {m.url for m in marks}
        visits = (await db.execute(
            select(BrowserVisit).where(or_(_contains(BrowserVisit.title, needle), _contains(BrowserVisit.url, needle)))
            .order_by(BrowserVisit.visits.desc(), BrowserVisit.last_visit.desc()).limit(limit + len(seen))
        )).scalars().all()
    out = [{"kind": "bookmark", "url": m.url, "title": m.title} for m in marks]
    out += [{"kind": "history", "url": v.url, "title": v.title} for v in visits if v.url not in seen]
    return out[:limit]


# ------------------------------------------------------ Netscape bookmarks
def export_html(bookmarks: list[dict[str, Any]]) -> str:
    def stamp(value: str | None) -> str:
        try:
            return str(int(datetime.fromisoformat(value).timestamp())) if value else ""
        except ValueError:
            return ""

    def item(mark: dict[str, Any], indent: str) -> str:
        return (f'{indent}<DT><A HREF="{html.escape(mark["url"], quote=True)}" ADD_DATE="{stamp(mark.get("created_at"))}">'
                f'{html.escape(mark["title"] or mark["url"])}</A>')

    lines = ["<!DOCTYPE NETSCAPE-Bookmark-file-1>", "<!-- This is an automatically generated file. It will be read and overwritten. -->",
             '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">', "<TITLE>Bookmarks</TITLE>", "<H1>Bookmarks</H1>",
             "<DL><p>", '    <DT><H3 PERSONAL_TOOLBAR_FOLDER="true">Bookmarks bar</H3>', "    <DL><p>"]
    lines += [item(m, "        ") for m in bookmarks if not m["folder"]]
    lines.append("    </DL><p>")
    folders: dict[str, list[dict[str, Any]]] = {}
    for mark in bookmarks:
        if mark["folder"]:
            folders.setdefault(mark["folder"], []).append(mark)
    for name, marks in folders.items():
        lines += [f"    <DT><H3>{html.escape(name)}</H3>", "    <DL><p>", *[item(m, "        ") for m in marks], "    </DL><p>"]
    lines.append("</DL><p>")
    return "\n".join(lines) + "\n"


def _folder_of(anchor) -> str:
    """The name of the innermost <H3> folder an <A> belongs to ("" = top level / the bookmarks bar)."""
    for dl in anchor.iterancestors("dl"):
        heading = None
        sibling = dl.getprevious()
        while sibling is not None and not isinstance(sibling.tag, str):
            sibling = sibling.getprevious()
        if sibling is not None and sibling.tag == "h3":
            heading = sibling
        elif sibling is not None and sibling.tag == "dt":
            # libxml2 nests each <DT> inside the previous one, so the folder's <H3> is the last one in there
            found = sibling.xpath(".//h3")
            heading = found[-1] if found else None
        if heading is None and dl.getparent() is not None and dl.getparent().tag == "dt":
            heading = dl.getparent().find("h3")
        if heading is not None:
            name = clean_text(heading.text_content(), 80)
            if (heading.get("personal_toolbar_folder") or "").lower() == "true" or name.lower() in BAR_NAMES:
                return ""
            return name
    return ""


def parse_import(text: str) -> list[dict[str, str]]:
    """Bookmarks from a Netscape bookmark file (what every browser exports). http(s) only, validated."""
    if "<a" not in text.lower():
        raise LibraryError("that is not a bookmarks file (no links found)", 422)
    try:
        doc = lhtml.document_fromstring(text)
    except (etree.ParserError, ValueError) as exc:
        raise LibraryError("that bookmarks file could not be read", 422) from exc
    found: dict[str, dict[str, str]] = {}
    for anchor in doc.iter("a"):
        href = (anchor.get("href") or "").strip()
        try:
            url = clean_url(href)
        except LibraryError:
            continue
        if url not in found:
            found[url] = {"url": url, "title": clean_text(anchor.text_content(), 300) or url, "folder": _folder_of(anchor)}
        if len(found) >= MAX_IMPORT:
            break
    return list(found.values())


async def import_bookmarks(text: str) -> dict[str, int]:
    items = parse_import(text)
    if not items:
        raise LibraryError("no http(s) bookmarks were found in that file", 422)
    urls = [item["url"] for item in items]
    async with session_scope() as db:
        existing = set((await db.execute(select(Bookmark.url).where(Bookmark.url.in_(urls)))).scalars().all())
        for start in range(0, len(items), 1000):
            batch = items[start:start + 1000]
            stmt = pg_insert(Bookmark).values(batch)
            stmt = stmt.on_conflict_do_update(index_elements=[Bookmark.url],
                                              set_={"title": stmt.excluded.title, "folder": stmt.excluded.folder, "updated_at": datetime.now(UTC)})
            await db.execute(stmt)
    return {"added": len(items) - len(existing), "updated": len(existing), "total": len(items)}
