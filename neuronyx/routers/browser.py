"""Built-in browser (reader mode): open pages / web searches through the SSRF-safe fetcher, summarize / ask jobs,
history (never from private tabs), bookmarks (Netscape HTML export / import), downloads and the reading list
(offline copies, reading progress)."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..core import jobs as jobs_core
from ..core.paging import DEFAULT_PAGE, MAX_PAGE, PageCursor, PageLimit
from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import browser as browser_service
from ..services import browser_downloads as downloads
from ..services import browser_library as library
from ..services import browser_engine as engine
from ..services import browser_reading as reading
from ..templating import render

router = APIRouter()
IMPORT_MAX = 5 * 1024 * 1024


@router.get("/browser")
async def browser_page(request: Request, url: str = "", target: str = "", session=Depends(page_user)):
    # ?target= is what the address bar submits when Enter is pressed before the page's script has started (a slow
    # load): open it instead of silently dropping what was typed
    return render(request, "browser.html", page="browser", title="web", start=(url or target).strip()[:2048])


async def _limit(bucket: str, limit: int) -> None:
    result = await hit(bucket, limit=limit, window_s=60)
    if not result.allowed:
        raise HTTPException(429, "Too many requests - wait a moment.", headers={"Retry-After": str(result.reset_in)})


def _http(exc: library.LibraryError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


# --------------------------------------------------------------------- pages
class OpenIn(BaseModel):
    target: str = Field(min_length=1, max_length=2048)  # an address or search words
    fresh: bool = False  # skip the cache (reload)
    private: bool = False  # private tab: no history, no page cache


@router.post("/api/browser/open")
async def open_page(body: OpenIn, session=Depends(api_user)):
    await _limit("browser", 90)
    try:
        page = await browser_service.open_target(body.target, fresh=body.fresh, private=body.private)
    except browser_service.BrowseError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    if page.get("kind") in ("page", "text"):
        if not body.private:
            await library.record_visit(page["url"], page.get("title", ""), page.get("site", ""))
        page = {**page, "reading": await reading.lookup(page["url"])}  # in the reading list? (toolbar button)
    return page


def _web_url(url: str) -> str:
    url = url.strip()
    if urlsplit(url).scheme.lower() not in ("http", "https"):
        raise HTTPException(400, "only http:// and https:// pages can be summarized")
    return url


class SummarizeIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    private: bool = False
    tab: str | None = Field(default=None, max_length=40)  # a live (Chromium) tab: read its rendered page
    answer_in: str | None = Field(default=None, max_length=40)  # the page is shown translated: answer in that language


async def _live_snapshot(tab: str | None) -> tuple[str, str]:
    """(snapshot key, url) for a live tab, or ("", "")."""
    if not tab:
        return "", ""
    try:
        page, key = await engine.snapshot_for_job(tab)
    except engine.EngineError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return key, page["url"]


@router.post("/api/browser/summarize")
async def summarize(body: SummarizeIn, session=Depends(api_user)):
    url = _web_url(body.url)
    await _limit("browser-ai", 30)
    snapshot, live_url = await _live_snapshot(body.tab)
    url = live_url or url
    title = "summarize a private page" if body.private else f"summarize {urlsplit(url).hostname or url}"
    payload = {"url": url, "private": body.private, **({"snapshot": snapshot} if snapshot else {}),
               **({"answer_in": body.answer_in} if body.answer_in else {})}
    job_id = await jobs_core.enqueue("browser.summarize", payload, title=title, notify=not body.private, max_attempts=2)
    return {"job_id": job_id}


class AskIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    question: str = Field(min_length=2, max_length=1000)
    private: bool = False
    item_id: int | None = Field(default=None, ge=1)  # ask the reading-list item's saved copy (offline)
    tab: str | None = Field(default=None, max_length=40)  # a live (Chromium) tab: read its rendered page
    answer_in: str | None = Field(default=None, max_length=40)


@router.post("/api/browser/ask")
async def ask(body: AskIn, session=Depends(api_user)):
    url = _web_url(body.url)
    await _limit("browser-ai", 30)
    if body.item_id is not None:
        try:
            await reading.brief(body.item_id)
        except library.LibraryError as exc:
            raise _http(exc) from exc
    snapshot, live_url = await _live_snapshot(None if body.item_id is not None else body.tab)
    url = live_url or url
    title = "ask about a private page" if body.private else f"ask {urlsplit(url).hostname or url}"
    payload = {"url": url, "question": body.question, "private": body.private, **({"snapshot": snapshot} if snapshot else {}),
               **({"answer_in": body.answer_in} if body.answer_in else {})}
    if body.item_id is not None:
        payload["item_id"] = body.item_id
    job_id = await jobs_core.enqueue("browser.ask", payload, title=title, notify=not body.private, max_attempts=2)
    return {"job_id": job_id}


# ------------------------------------------------------------------- history
@router.get("/api/browser/history")
async def history(q: str = Query("", max_length=200), limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None,
                  session=Depends(api_user)):
    return await library.list_history(q, limit=limit, cursor=cursor)


class VisitIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    title: str = Field(default="", max_length=300)


@router.post("/api/browser/history")
async def add_visit(body: VisitIn, session=Depends(api_user)):
    """A page a live (Chromium) tab finished loading - the page never sends this for private tabs."""
    await _limit("browser-write", 120)
    try:
        url = library.clean_url(body.url)
    except library.LibraryError as exc:
        raise _http(exc) from exc
    await library.record_visit(url, body.title, (urlsplit(url).hostname or "").removeprefix("www."))
    return {"ok": True}


@router.delete("/api/browser/history/{visit_id}")
async def delete_visit(visit_id: int, session=Depends(api_user)):
    await _limit("browser-write", 120)
    if not await library.delete_visit(visit_id):
        raise HTTPException(404, "history entry not found")
    return {"ok": True}


class ClearIn(BaseModel):
    range: Literal["hour", "today", "all"]
    tz_offset: int = Field(default=0, ge=-900, le=900)  # minutes, as JavaScript's getTimezoneOffset()


@router.post("/api/browser/history/clear")
async def clear_history(body: ClearIn, session=Depends(api_user)):
    await _limit("browser-write", 120)
    return {"deleted": await library.clear_history(body.range, body.tz_offset)}


@router.get("/api/browser/suggest")
async def suggest(q: str = Query("", max_length=200), session=Depends(api_user)):
    return {"suggestions": await library.suggest(q)}


# ----------------------------------------------------------------- bookmarks
@router.get("/api/browser/bookmarks")
async def bookmarks(q: str = Query("", max_length=200), folder: str | None = Query(None, max_length=80),
                    limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    """``folder=`` (empty) is the bookmarks bar; without it: every folder."""
    return await library.list_bookmarks(q, folder, limit=limit, cursor=cursor)


@router.get("/api/browser/bookmarks/folders")
async def bookmark_folders(limit: PageLimit = MAX_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    return await library.list_folders(limit=limit, cursor=cursor)


class LookupIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


@router.post("/api/browser/bookmarks/lookup")
async def find_bookmark(body: LookupIn, session=Depends(api_user)):
    """Is this address bookmarked? A POST, so the address of a private tab never ends up in an access log."""
    try:
        return {"bookmark": await library.find_bookmark(body.url)}
    except library.LibraryError as exc:
        raise _http(exc) from exc


class BookmarkIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    title: str = Field(default="", max_length=300)
    folder: str = Field(default="", max_length=80)
    summary: str | None = Field(default=None, max_length=20000)


@router.post("/api/browser/bookmarks")
async def add_bookmark(body: BookmarkIn, session=Depends(api_user)):
    await _limit("browser-write", 120)
    try:
        return await library.save_bookmark(body.url, body.title, body.folder, body.summary)
    except library.LibraryError as exc:
        raise _http(exc) from exc


class BookmarkPatch(BaseModel):
    title: str | None = Field(default=None, max_length=300)
    folder: str | None = Field(default=None, max_length=80)


@router.patch("/api/browser/bookmarks/{bookmark_id}")
async def edit_bookmark(bookmark_id: int, body: BookmarkPatch, session=Depends(api_user)):
    await _limit("browser-write", 120)
    try:
        return await library.update_bookmark(bookmark_id, title=body.title, folder=body.folder)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.delete("/api/browser/bookmarks/{bookmark_id}")
async def remove_bookmark(bookmark_id: int, session=Depends(api_user)):
    await _limit("browser-write", 120)
    if not await library.delete_bookmark(bookmark_id):
        raise HTTPException(404, "bookmark not found")
    return {"ok": True}


@router.get("/api/browser/bookmarks/export")
async def export_bookmarks(session=Depends(api_user)):
    return Response(await library.export_html(), media_type="text/html; charset=utf-8", headers={
        "content-disposition": 'attachment; filename="neuronyx-bookmarks.html"', "cache-control": "no-store"})


@router.post("/api/browser/bookmarks/import")
async def import_bookmarks(file: UploadFile = File(...), session=Depends(api_user)):
    await _limit("browser-write", 20)
    data = await file.read(IMPORT_MAX + 1)
    await file.close()
    if len(data) > IMPORT_MAX:
        raise HTTPException(413, "bookmark files can be at most 5 MB")
    try:
        return await library.import_bookmarks(data.decode("utf-8", errors="replace"))
    except library.LibraryError as exc:
        raise _http(exc) from exc


# ----------------------------------------------------------------- downloads
class DownloadIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    kind: Literal["file", "page", "html"] = "file"  # a file / the reader view as Markdown / the raw HTML
    filename: str = Field(default="", max_length=200)


@router.post("/api/browser/downloads")
async def start_download(body: DownloadIn, session=Depends(api_user)):
    await _limit("browser-download", 30)
    try:
        return await downloads.start(body.url, body.kind, body.filename)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.get("/api/browser/downloads")
async def list_downloads(active: bool = False, limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    return await downloads.list_downloads(active=active, limit=limit, cursor=cursor)


@router.get("/api/browser/downloads/{download_id}")
async def get_download(download_id: int, session=Depends(api_user)):
    try:
        return await downloads.get_download(download_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.post("/api/browser/downloads/clear")
async def clear_downloads(session=Depends(api_user)):
    return {"deleted": await downloads.clear_finished()}


@router.post("/api/browser/downloads/{download_id}/cancel")
async def cancel_download(download_id: int, session=Depends(api_user)):
    try:
        return await downloads.cancel(download_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.post("/api/browser/downloads/{download_id}/retry")
async def retry_download(download_id: int, session=Depends(api_user)):
    await _limit("browser-download", 30)
    try:
        return await downloads.retry(download_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.delete("/api/browser/downloads/{download_id}")
async def remove_download(download_id: int, session=Depends(api_user)):
    try:
        await downloads.remove(download_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc
    return {"ok": True}


# -------------------------------------------------------------- reading list
class ReadingIn(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    private: bool = False  # saved from a private tab: fetched without the page cache (the list itself is not private)
    summary: str | None = Field(default=None, max_length=20000)  # a summary the tab already has
    tab: str | None = Field(default=None, max_length=40)  # a live (Chromium) tab: save its rendered page


@router.get("/api/browser/reading-list")
async def reading_list(q: str = Query("", max_length=200), view: Literal["unread", "read", "all"] = "all",
                       sort: Literal["newest", "shortest"] = "newest", limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None,
                       session=Depends(api_user)):
    return await reading.list_items(q, view, sort, limit=limit, cursor=cursor)


@router.get("/api/browser/reading-list/count")
async def reading_count(session=Depends(api_user)):
    return await reading.count_items()


@router.post("/api/browser/reading-list")
async def save_for_later(body: ReadingIn, session=Depends(api_user)):
    await _limit("browser", 90)  # it fetches the page now
    await _limit("browser-write", 120)
    page = None
    if body.tab:
        try:
            page = await engine.rendered_page(body.tab)
        except engine.EngineError as exc:
            raise HTTPException(exc.status, str(exc)) from exc
    try:
        return await reading.save(body.url, private=body.private, summary=body.summary, page=page)
    except library.LibraryError as exc:
        raise _http(exc) from exc


class ReadingBulkIn(BaseModel):
    action: Literal["read", "unread", "remove"]
    ids: list[int] = Field(min_length=1, max_length=1000)


@router.post("/api/browser/reading-list/bulk")
async def reading_bulk(body: ReadingBulkIn, session=Depends(api_user)):
    await _limit("browser-write", 120)
    try:
        return await reading.bulk(body.action, body.ids)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.post("/api/browser/reading-list/clear-read")
async def reading_clear_read(session=Depends(api_user)):
    await _limit("browser-write", 120)
    return await reading.clear_read()


@router.get("/api/browser/reading-list/{item_id}")
async def reading_item(item_id: int, session=Depends(api_user)):
    try:
        return await reading.get_item(item_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc


class ReadingPatch(BaseModel):
    read: bool | None = None
    progress: float | None = Field(default=None, ge=0, le=1)  # 0-1 of the saved copy's scrollable height
    scroll: int | None = Field(default=None, ge=0, le=50_000_000)


@router.patch("/api/browser/reading-list/{item_id}")
async def reading_update(item_id: int, body: ReadingPatch, session=Depends(api_user)):
    await _limit("browser-write", 120)
    try:
        return await reading.update_item(item_id, read=body.read, progress=body.progress, scroll=body.scroll)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.delete("/api/browser/reading-list/{item_id}")
async def reading_remove(item_id: int, session=Depends(api_user)):
    await _limit("browser-write", 120)
    try:
        return await reading.remove_item(item_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc


@router.post("/api/browser/reading-list/{item_id}/summarize")
async def reading_summarize(item_id: int, session=Depends(api_user)):
    """Summarize the SAVED copy (works when the live page is gone); the summary is stored on the item."""
    await _limit("browser-ai", 30)
    try:
        item = await reading.brief(item_id)
    except library.LibraryError as exc:
        raise _http(exc) from exc
    job_id = await jobs_core.enqueue("browser.summarize", {"url": item["url"], "item_id": item_id, "private": False},
                                     title=f"summarize the saved copy of {urlsplit(item['url']).hostname or item['url']}",
                                     notify=True, max_attempts=2)
    return {"job_id": job_id}
