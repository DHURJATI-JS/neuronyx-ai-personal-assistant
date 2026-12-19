"""Built-in browser downloads.

A background job ("browser.download") fetches the resource with the browser's SSRF rules (address checks, pinned
connection + peer check, every redirect re-validated), streams it to DATA/.tmp/downloads in chunks with a size cap
and a time limit (progress events, cancellable, keeps running if the tab is closed), then hands the staged file to
the normal upload pipeline - ClamAV + heuristics, executables / macro containers refused by policy, suspicious files
quarantined (releasable in Files), clean files stored - in workspace/downloads/. Nothing is written anywhere else.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit

from sqlalchemy import delete, select, update

from ..config import get_settings
from ..core.jobs import JobCancelled, JobContext, JobFatal, cancel as cancel_job, enqueue, handler
from ..core.paging import DEFAULT_PAGE, fetch_page
from ..core.paths import get_paths, workspace
from ..core.sniff import extension, sniff
from ..core.text import safe_filename
from ..db import session_scope
from ..models import BrowserDownload, new_id
from . import browser
from .browser_library import LibraryError, clean_url
from .workspace import store_upload

FOLDER = "downloads"
KINDS = ("file", "page", "html")
ACTIVE = ("queued", "downloading", "scanning")
RETRYABLE = ("failed", "cancelled")
MAX_ROWS = 500
ORDER = (BrowserDownload.created_at.desc(), BrowserDownload.id.desc())
MB = 1024 * 1024
EXTENSIONS = {
    "pdf": "pdf", "png": "png", "jpeg": "jpg", "gif": "gif", "webp": "webp", "bmp": "bmp", "wav": "wav", "avi": "avi",
    "ogg": "ogg", "flac": "flac", "mp3": "mp3", "m4a": "m4a", "mov": "mov", "mp4": "mp4", "webm": "webm", "mkv": "mkv",
    "zip": "zip", "gz": "gz", "7z": "7z", "rar": "rar", "docx": "docx", "xlsx": "xlsx", "pptx": "pptx", "svg": "svg",
    "html": "html",
}
SAME = {"jpg": {"jpg", "jpeg"}, "html": {"html", "htm"}, "gz": {"gz", "tgz"}}
OFFICE_APPS = {"docx": "word", "xlsx": "excel", "csv": "excel", "pptx": "slides"}


def _head(path, size: int = 64 * 1024) -> bytes:
    with path.open("rb") as handle:
        return handle.read(size)


def human(size: int | None) -> str:
    if size is None:
        return "?"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def fix_name(name: str, sniffed, fallback: str) -> str:
    """A safe file name whose extension matches what the bytes actually are (where that is known)."""
    base = safe_filename(name or fallback, default="download", max_len=150)
    ext = extension(base)
    want = EXTENSIONS.get(sniffed.kind)
    if want and ext not in SAME.get(want, {want}):
        stem = base.rsplit(".", 1)[0] if ext else base
        base = f"{stem or 'download'}.{want}"
    elif not ext and sniffed.family == "text":
        base += ".txt"
    return base


def open_link(row: BrowserDownload) -> str:
    if row.status != "stored" or not row.rel_path:
        return ""
    app = OFFICE_APPS.get(extension(row.rel_path))
    if app and row.file_id:
        return f"/office/{app}/{row.file_id}"
    folder = row.rel_path.rsplit("/", 1)[0] if "/" in row.rel_path else ""
    return f"/files?path={quote(folder)}"


def download_json(row: BrowserDownload) -> dict[str, Any]:
    folder = row.rel_path.rsplit("/", 1)[0] if "/" in row.rel_path else ""
    return {
        "id": row.id, "url": row.url, "kind": row.kind, "filename": row.filename, "mime": row.mime, "size": row.size,
        "total": row.total, "status": row.status, "progress": row.progress, "file_id": row.file_id, "rel_path": row.rel_path,
        "error": row.error, "job_id": row.job_id, "active": row.status in ACTIVE,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "open_url": open_link(row), "files_url": f"/files?path={quote(folder)}" if row.rel_path else "",
        "save_url": f"/api/files/download?path={quote(row.rel_path)}" if row.status == "stored" and row.rel_path else "",
    }


async def _set(download_id: int, **values: Any) -> None:
    async with session_scope() as db:
        await db.execute(update(BrowserDownload).where(BrowserDownload.id == download_id).values(updated_at=datetime.now(UTC), **values))


# ------------------------------------------------------------------- API ops
async def start(url: str, kind: str = "file", filename: str = "") -> dict[str, Any]:
    if kind not in KINDS:
        raise LibraryError("kind must be file, page or html")
    url = clean_url(url)
    job_id = new_id()
    async with session_scope() as db:
        row = BrowserDownload(url=url, kind=kind, filename=safe_filename(filename, default="", max_len=150)[:200],
                              status="queued", job_id=job_id)
        db.add(row)
        await db.flush()
        older = select(BrowserDownload.id).order_by(*ORDER).offset(MAX_ROWS)
        await db.execute(delete(BrowserDownload).where(BrowserDownload.id.in_(older), BrowserDownload.status.not_in(ACTIVE)))
        data = download_json(row)
    host = urlsplit(url).hostname or url
    await enqueue("browser.download", {"id": data["id"], "url": url, "kind": kind}, title=f"download from {host}",
                  job_id=job_id, notify=True, max_attempts=1)
    return data


async def adopt_engine_download(url: str, filename: str, staged: str) -> dict[str, Any]:
    """A file the Chromium engine downloaded (it is already in DATA/.tmp/downloads): scan + store it like any other."""
    path = Path(staged).resolve()
    staging = (get_paths().tmp / "downloads").resolve()
    if path.parent != staging:
        raise LibraryError("not a staged download", 400)
    job_id = new_id()
    async with session_scope() as db:
        row = BrowserDownload(url=url[:2048], kind="file", filename=safe_filename(filename, default="download", max_len=150)[:200],
                              status="scanning", job_id=job_id, size=path.stat().st_size, total=path.stat().st_size, progress=100)
        db.add(row)
        await db.flush()
        data = download_json(row)
    await enqueue("browser.download", {"id": data["id"], "url": url, "kind": "staged", "staged": path.name, "filename": filename},
                  title=f"download {filename[:60]}", job_id=job_id, notify=True, max_attempts=1)
    return data


async def list_downloads(*, active: bool = False, limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    """One page, newest first. ``active``: only those still running (all that the browser page polls)."""
    stmt = select(BrowserDownload)
    if active:
        stmt = stmt.where(BrowserDownload.status.in_(ACTIVE))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, ORDER, limit=limit, cursor=cursor)
    return {"downloads": [download_json(r) for r in page.items], "next_cursor": page.next_cursor}


async def get_download(download_id: int) -> dict[str, Any]:
    return download_json(await _row(download_id))


async def _row(download_id: int) -> BrowserDownload:
    async with session_scope() as db:
        row = await db.get(BrowserDownload, download_id)
    if row is None:
        raise LibraryError("download not found", 404)
    return row


async def cancel(download_id: int) -> dict[str, Any]:
    row = await _row(download_id)
    if row.status not in ACTIVE:
        raise LibraryError("that download is not running", 409)
    if row.job_id:
        await cancel_job(row.job_id)
    if row.status == "queued":
        await _set(download_id, status="cancelled", error="cancelled")
    return download_json(await _row(download_id))


async def retry(download_id: int) -> dict[str, Any]:
    row = await _row(download_id)
    if row.status not in RETRYABLE:
        raise LibraryError("only failed or cancelled downloads can be retried", 409)
    job_id = new_id()
    await _set(download_id, status="queued", progress=0, size=0, total=None, error="", job_id=job_id)
    await enqueue("browser.download", {"id": download_id, "url": row.url, "kind": row.kind},
                  title=f"download from {urlsplit(row.url).hostname or row.url}", job_id=job_id, notify=True, max_attempts=1)
    return download_json(await _row(download_id))


async def remove(download_id: int) -> None:
    row = await _row(download_id)
    if row.status in ACTIVE and row.job_id:
        await cancel_job(row.job_id)
    async with session_scope() as db:
        await db.execute(delete(BrowserDownload).where(BrowserDownload.id == download_id))


async def clear_finished() -> int:
    async with session_scope() as db:
        return (await db.execute(delete(BrowserDownload).where(BrowserDownload.status.not_in(ACTIVE)))).rowcount


# ----------------------------------------------------------------------- job
@handler("browser.download")
async def download_job(ctx: JobContext) -> dict[str, Any]:
    settings = get_settings()
    download_id = int(ctx.payload["id"])
    url = str(ctx.payload["url"])
    kind = str(ctx.payload.get("kind") or "file")
    staging = get_paths().tmp / "downloads"
    staging.mkdir(parents=True, exist_ok=True)
    staged_name = str(ctx.payload.get("staged") or "")
    staged = staging / (staged_name if kind == "staged" and staged_name.isalnum() else uuid.uuid4().hex)
    host = (urlsplit(url).hostname or "download").removeprefix("www.")
    last_write = 0.0
    try:
        await _set(download_id, status="downloading", error="", progress=0)
        await ctx.progress(2, "connecting")
        if kind == "staged":  # Chromium already downloaded it (with the page's session): only scan + store
            if not staged.exists():
                raise browser.BrowseError("the downloaded file is gone", 410, "network")
            head = await asyncio.to_thread(_head, staged)
            sniffed = sniff(head)
            name = fix_name(str(ctx.payload.get("filename") or ""), sniffed, host)
            size = total = staged.stat().st_size
            mime = sniffed.mime
        elif kind == "file":
            async def progress(size: int, total: int | None) -> None:
                nonlocal last_write
                pct = min(95, int(size * 100 / total)) if total else 0
                await ctx.progress(pct or 5, f"{human(size)} of {human(total)}" if total else f"{human(size)} so far")
                if time.monotonic() - last_write > 1.5:
                    last_write = time.monotonic()
                    await _set(download_id, size=size, total=total, progress=pct)

            result = await browser.download_to(url, staged, max_bytes=settings.browser_download_max_mb * MB,
                                               timeout=settings.browser_download_timeout_s, progress=progress, check=ctx.check_cancel)
            head = await asyncio.to_thread(_head, staged)
            sniffed = sniff(head)
            name = fix_name(result.filename, sniffed, host)
            mime, size, total = result.mime or sniffed.mime, result.size, result.total
        else:
            page = await browser.load(url) if kind == "page" else None
            if kind == "page":
                if page.get("kind") == "file":
                    raise browser.BrowseError("that address is a file, not a page - download the file instead", 415, "type")
                body = (f"# {page.get('title') or url}\n\nSource: {page['url']}\nSaved: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                        + (page.get("markdown") or "")).encode("utf-8")
                name = safe_filename(f"{page.get('title') or host}.md", default="page.md", max_len=150)
                mime = "text/markdown"
            else:
                fetched = await browser.fetch(url)
                if fetched.kind == "file":
                    raise browser.BrowseError("that address is a file, not a page - download the file instead", 415, "type")
                body = fetched.text.encode("utf-8")
                title = browser.webreader.read_html(fetched.text, fetched.url)["title"] if fetched.mime in browser.HTML_TYPES else host
                name = safe_filename(f"{title or host}.html", default="page.html", max_len=150)
                mime = "text/html"
            await asyncio.to_thread(staged.write_bytes, body)
            size = total = len(body)
        await _set(download_id, status="scanning", filename=name[:200], mime=mime[:120], size=size, total=total, progress=100)
        await ctx.progress(97, "malware scan")
        await asyncio.to_thread(workspace().mkdir, FOLDER)
        outcome = await store_upload(staged, name, FOLDER)
        status = {"stored": "stored", "quarantined": "quarantined"}.get(outcome.status, "refused")
        await _set(download_id, status=status, file_id=outcome.file_id, rel_path=outcome.rel_path or "",
                   filename=(outcome.rel_path or name).rsplit("/", 1)[-1][:200], error="" if status == "stored" else outcome.message)
        row = await _row(download_id)
        data = download_json(row)
        return {**data, "message": outcome.message, "link": data["open_url"] or "/browser"}
    except JobCancelled:
        await _set(download_id, status="cancelled", error="cancelled")
        raise
    except browser.BrowseError as exc:
        await _set(download_id, status="failed", error=str(exc))
        raise JobFatal(str(exc)) from exc
    except Exception as exc:
        await _set(download_id, status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
        raise JobFatal(f"download failed ({type(exc).__name__})") from exc
    finally:
        try:
            staged.unlink()
        except FileNotFoundError:
            pass
