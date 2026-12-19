"""The DATA/workspace file manager: scanned uploads, listings, rename/move/mkdir, trash, quarantine.

Rules enforced here:
* every upload is scanned before it can enter the workspace; executables are refused outright,
  infected files are refused (kept in DATA/.quarantine for forensics, never releasable),
  suspicious files are quarantined and can be released only with a typed confirmation;
* the AI may only work on registered workspace files whose scan status is clean/released;
* deleting moves to the recycle bin - permanent deletion is a separate, manual user action.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Select, func, literal_column, select, update
from sqlalchemy.orm import defer

from ..config import get_settings
from ..core import recycle as recycle_core
from ..core.paging import DEFAULT_PAGE, fetch_page, list_page
from ..core.paths import get_paths, workspace
from ..core.sandbox import SandboxViolation, sha256_file
from ..core.scanner import BLOCKED_EXTENSIONS, scan_path
from ..core.sniff import extension, sniff
from ..core.text import safe_filename
from ..core.versions import VersionError, kind_for, save_document
from ..db import session_scope
from ..models import ScanReport, WorkspaceFile
from .office import OFFICE_KINDS

log = logging.getLogger("neuronyx.workspace")

AI_ACCESSIBLE = ("clean", "released")
TEXT_PREVIEW_BYTES = 256 * 1024
LIST_NOTE_CHARS = 300  # a scan note is a tooltip in a list, not a report
MAX_FINDINGS = 60  # kept per report: a zip can hold thousands of blocked files, and a cut report is unreadable JSON
IMAGE_KINDS = {"png": "image/png", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}


class WorkspaceError(RuntimeError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


@dataclass(slots=True)
class UploadOutcome:
    name: str
    status: str  # stored | quarantined | infected | rejected
    message: str
    rel_path: str | None = None
    file_id: int | None = None
    verdict: str = ""
    findings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "message": self.message, "rel_path": self.rel_path,
                "file_id": self.file_id, "verdict": self.verdict, "findings": self.findings}


def validator_for(kind: str):
    from .office import excel, ppt, word

    return {"docx": word.validate_docx, "xlsx": excel.validate_xlsx, "pptx": ppt.validate_pptx, "csv": excel.validate_csv}.get(kind)


def file_json(record: WorkspaceFile, scan_note: str | None = None) -> dict[str, Any]:
    return {
        "id": record.id,
        "rel_path": record.rel_path,
        "name": record.rel_path.rsplit("/", 1)[-1],
        "folder": record.rel_path.rsplit("/", 1)[0] if "/" in record.rel_path else "",
        "kind": record.kind,
        "mime": record.mime,
        "size": record.size,
        "origin": record.origin,
        "scan_status": record.scan_status,
        "scan_detail": record.scan_detail if scan_note is None else scan_note,
        "versions": record.current_version,
        "ai_access": record.scan_status in AI_ACCESSIBLE,
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "updated_at": record.updated_at.isoformat() if record.updated_at else None,
    }


def _select_files() -> Select:
    """(file, shortened scan note) for lists: ``file_json(*row)``."""
    return select(WorkspaceFile, func.left(WorkspaceFile.scan_detail, LIST_NOTE_CHARS)).options(defer(WorkspaceFile.scan_detail, raiseload=True))


async def _report(target: str, sha: str, engine: str, verdict: str, detail: dict[str, Any]) -> int:
    async with session_scope() as db:
        report = ScanReport(target=target[:500], sha256=sha, engine=engine[:40], verdict=verdict[:16], detail=json.dumps(detail)[:20000])
        db.add(report)
        await db.flush()
        return report.id


def _quarantine_path(stored: str) -> Path:
    return get_paths().quarantine / stored


async def _quarantine(source: Path, name: str, *, sha: str, engine: str, verdict: str, findings: list[str], intended: str, releasable: bool) -> int:
    stored = f"{uuid.uuid4().hex[:12]}__{name}"
    size = source.stat().st_size
    if len(findings) > MAX_FINDINGS:
        findings = [*findings[:MAX_FINDINGS], f"... and {len(findings) - MAX_FINDINGS} more"]
    await asyncio.to_thread(os.replace, source, _quarantine_path(stored))
    return await _report(f"quarantine/{stored}", sha, engine, verdict,
                         {"findings": findings, "intended": intended, "name": name, "releasable": releasable, "size": size})


async def register(rel: str, *, kind: str, mime: str, size: int, sha: str, origin: str, scan_status: str, scan_detail: str) -> WorkspaceFile:
    async with session_scope() as db:
        record = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.rel_path == rel))).scalar_one_or_none()
        if record is None:
            record = WorkspaceFile(rel_path=rel, current_version=0)
            db.add(record)
        record.kind, record.mime, record.size, record.sha256 = kind, mime, size, sha
        record.origin, record.scan_status, record.scan_detail, record.trashed = origin, scan_status, scan_detail[:4000], False
        record.updated_at = datetime.now(UTC)
        await db.flush()
        return record


async def _store_clean(source: Path, rel: str, *, mime: str, sha: str, origin: str, scan_status: str, scan_detail: str) -> WorkspaceFile:
    sandbox = workspace()
    head = await asyncio.to_thread(_read_head, source, 64 * 1024)
    kind = kind_for(rel, head)
    size = source.stat().st_size
    if kind in OFFICE_KINDS and size <= get_settings().max_version_mb * 1024 * 1024:
        data = await asyncio.to_thread(source.read_bytes)
        try:
            record = await save_document(rel, data, author="user", origin=origin, note="uploaded",
                                         validate=validator_for(kind), scan_status=scan_status, scan_detail=scan_detail)
            await asyncio.to_thread(_unlink, source)
            return record
        except VersionError as exc:
            log.info("upload %s is not a valid %s (%s); stored without versions", rel, kind, exc)
            kind = "other"
    target = sandbox.resolve(rel)
    target.parent.mkdir(parents=True, exist_ok=True)
    await asyncio.to_thread(os.replace, source, target)
    return await register(rel, kind=kind, mime=mime, size=size, sha=sha, origin=origin, scan_status=scan_status, scan_detail=scan_detail)


def _read_head(path: Path, size: int) -> bytes:
    with path.open("rb") as handle:
        return handle.read(size)


def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


async def store_upload(source: Path, original_name: str, folder: str = "") -> UploadOutcome:
    """Scan a staged upload (already inside DATA/.tmp) and route it to the workspace or the quarantine."""
    sandbox = workspace()
    name = safe_filename(original_name, default="upload")
    try:
        folder_parts = sandbox.clean_parts(folder) if folder else []
        if folder_parts and not sandbox.resolve("/".join(folder_parts)).is_dir():
            raise WorkspaceError("target folder does not exist", 404)
    except SandboxViolation as exc:
        await asyncio.to_thread(_unlink, source)
        raise WorkspaceError(f"invalid folder: {exc}") from exc
    intended = "/".join(folder_parts + [name])
    head = await asyncio.to_thread(_read_head, source, 64 * 1024)
    sniffed = sniff(head)
    ext = extension(name)
    if ext in BLOCKED_EXTENSIONS or (sniffed.family == "executable" and sniffed.kind != "script"):
        sha = await asyncio.to_thread(sha256_file, source)
        await asyncio.to_thread(_unlink, source)
        reason = f"executables and macro/script containers are not allowed (.{ext or sniffed.kind})"
        await _report(f"upload:{intended}", sha, "policy", "rejected", {"findings": [reason], "name": name})
        return UploadOutcome(name, "rejected", reason, verdict="rejected", findings=[reason])
    result = await scan_path(source, name)
    if result.verdict == "infected":
        await _quarantine(source, name, sha=result.sha256, engine=result.engine, verdict="infected", findings=result.findings,
                          intended=intended, releasable=False)
        return UploadOutcome(name, "infected", "Threat detected - the file was refused and isolated: " + result.summary(),
                             verdict="infected", findings=result.findings)
    if result.verdict != "clean":
        await _quarantine(source, name, sha=result.sha256, engine=result.engine, verdict=result.verdict, findings=result.findings,
                          intended=intended, releasable=True)
        return UploadOutcome(name, "quarantined", "Suspicious content - quarantined until you release it: " + result.summary(),
                             verdict=result.verdict, findings=result.findings)
    rel = sandbox.unique_rel(intended)
    record = await _store_clean(source, rel, mime=result.mime, sha=result.sha256, origin="upload", scan_status="clean",
                                scan_detail=f"{result.engine}: {result.summary()}")
    await _report(rel, result.sha256, result.engine, "clean", {"findings": [], "name": name})
    return UploadOutcome(name, "stored", "stored and scanned clean", rel_path=record.rel_path, file_id=record.id, verdict="clean")


# ----------------------------------------------------------------- listing
def breadcrumbs(rel: str) -> list[dict[str, str]]:
    crumbs = [{"name": "workspace", "path": ""}]
    parts = [p for p in rel.split("/") if p]
    for index, part in enumerate(parts):
        crumbs.append({"name": part, "path": "/".join(parts[: index + 1])})
    return crumbs


def _hidden(entry: os.DirEntry) -> bool:
    """Dot files, and links / junctions (never followed, see core/sandbox.py)."""
    if entry.name.startswith(".") or entry.is_symlink() or entry.is_junction():
        return True
    return os.name == "nt" and bool(entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _names(folder: Path) -> list[tuple[bool, str, str]]:
    """Everything in a folder as (is a file, lower-case name, name): folders first, and that tuple is the paging key."""
    with os.scandir(folder) as entries:
        return sorted((not entry.is_dir(follow_symlinks=False), entry.name.lower(), entry.name) for entry in entries if not _hidden(entry))


def _read_folder(folder: Path, prefix: str, limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
    """One page of a folder. The names are read every time (10 ms for 3,000 files), size and date only for the page."""
    page = list_page(_names(folder), lambda key: key, limit=limit, cursor=cursor, tag="files")
    items = []
    for is_file, _, name in page.items:
        try:
            info = (folder / name).stat()
        except FileNotFoundError:  # deleted a moment ago
            continue
        items.append({"name": name, "rel_path": prefix + name, "is_dir": not is_file, "size": info.st_size if is_file else 0,
                      "modified": datetime.fromtimestamp(info.st_mtime, UTC).isoformat()})
    return items, page.next_cursor


async def list_folder(rel: str = "", limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    sandbox = workspace()
    clean = "/".join(sandbox.clean_parts(rel)) if rel else ""
    folder = sandbox.resolve(clean, allow_root=True)
    if not folder.is_dir():
        raise WorkspaceError("folder not found", 404)
    prefix = f"{sandbox.rel(folder)}/" if clean else ""  # as spelled on disk: that is what the database stores
    items, next_cursor = await asyncio.to_thread(_read_folder, folder, prefix, limit, cursor)
    paths = [item["rel_path"] for item in items if not item["is_dir"]]
    known: dict[str, dict[str, Any]] = {}
    if paths:
        async with session_scope() as db:
            rows = (await db.execute(_select_files().where(WorkspaceFile.rel_path.in_(paths), WorkspaceFile.trashed.is_(False)))).all()
        known = {record.rel_path: file_json(record, note) for record, note in rows}
    for item in items:
        if item["rel_path"] in known:
            item.update(known[item["rel_path"]])
        elif not item["is_dir"]:
            item.update(id=None, kind=kind_for(item["rel_path"]), scan_status="unregistered", versions=0, ai_access=False,
                        scan_detail="placed on disk outside the app - scan it to register")
    return {"path": clean, "breadcrumbs": breadcrumbs(clean), "items": items, "next_cursor": next_cursor}


async def recent_files(kinds: tuple[str, ...] = OFFICE_KINDS, limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    stmt = _select_files().where(WorkspaceFile.kind.in_(kinds), WorkspaceFile.trashed.is_(False))
    async with session_scope() as db:
        page = await fetch_page(db, stmt, [WorkspaceFile.updated_at.desc(), WorkspaceFile.id.desc()], limit=limit, cursor=cursor)
    return {"files": [file_json(record, note) for record, note in page.items], "next_cursor": page.next_cursor}


async def get_record(file_id: int, *, ai: bool = False) -> WorkspaceFile:
    async with session_scope() as db:
        record = await db.get(WorkspaceFile, file_id)
    if record is None or record.trashed:
        raise WorkspaceError("file not found", 404)
    if ai and record.scan_status not in AI_ACCESSIBLE:
        raise WorkspaceError("the AI may only open files that were uploaded and scanned clean (or released by you)", 403)
    return record


async def read_file(record: WorkspaceFile) -> bytes:
    sandbox = workspace()
    try:
        return await asyncio.to_thread(sandbox.read_bytes, record.rel_path, 200 * 1024 * 1024)
    except FileNotFoundError as exc:
        raise WorkspaceError("file is missing on disk", 404) from exc


# ------------------------------------------------------------- operations
async def mkdir(rel: str) -> str:
    sandbox = workspace()
    parts = sandbox.clean_parts(rel)
    if not parts:
        raise WorkspaceError("folder name required")
    target = sandbox.resolve("/".join(parts))
    if target.exists():
        raise WorkspaceError("a file or folder with that name already exists", 409)
    await asyncio.to_thread(sandbox.mkdir, "/".join(parts))
    return "/".join(parts)


async def _move_db(old: str, new: str, is_dir: bool) -> None:
    async with session_scope() as db:
        if is_dir:
            prefix = old + "/"
            await db.execute(
                update(WorkspaceFile)
                .where(func.starts_with(WorkspaceFile.rel_path, prefix))
                .values(rel_path=func.concat(new + "/", func.substr(WorkspaceFile.rel_path, len(prefix) + 1)), updated_at=datetime.now(UTC))
                .execution_options(synchronize_session=False)
            )
        else:
            await db.execute(update(WorkspaceFile).where(WorkspaceFile.rel_path == old).values(rel_path=new, updated_at=datetime.now(UTC)))


async def rename(rel: str, new_name: str) -> str:
    sandbox = workspace()
    parts = sandbox.clean_parts(rel)
    if not parts:
        raise WorkspaceError("path required")
    source = sandbox.resolve("/".join(parts))
    if not source.exists():
        raise WorkspaceError("not found", 404)
    name = safe_filename(new_name, default="")
    if not name:
        raise WorkspaceError("invalid name")
    if not source.is_dir() and extension(name) in BLOCKED_EXTENSIONS:
        raise WorkspaceError("that file type is not allowed")
    new_rel = "/".join(parts[:-1] + [name])
    if new_rel == "/".join(parts):
        return new_rel
    if sandbox.resolve(new_rel).exists():
        raise WorkspaceError("a file or folder with that name already exists", 409)
    is_dir = source.is_dir()
    await asyncio.to_thread(sandbox.move, "/".join(parts), new_rel)
    await _move_db("/".join(parts), new_rel, is_dir)
    return new_rel


async def move(rel: str, to_folder: str) -> str:
    sandbox = workspace()
    parts = sandbox.clean_parts(rel)
    dest_parts = sandbox.clean_parts(to_folder) if to_folder else []
    if not parts:
        raise WorkspaceError("path required")
    source = sandbox.resolve("/".join(parts))
    if not source.exists():
        raise WorkspaceError("not found", 404)
    dest_folder = sandbox.resolve("/".join(dest_parts), allow_root=True)
    if not dest_folder.is_dir():
        raise WorkspaceError("destination folder not found", 404)
    src_rel = "/".join(parts)
    new_rel = "/".join(dest_parts + [parts[-1]])
    if new_rel == src_rel:
        return new_rel
    if source.is_dir() and (new_rel + "/").startswith(src_rel + "/"):
        raise WorkspaceError("cannot move a folder into itself")
    if sandbox.resolve(new_rel).exists():
        raise WorkspaceError("the destination already has an item with that name", 409)
    is_dir = source.is_dir()
    await asyncio.to_thread(sandbox.move, src_rel, new_rel)
    await _move_db(src_rel, new_rel, is_dir)
    return new_rel


async def trash(rel: str) -> dict[str, Any]:
    sandbox = workspace()
    parts = sandbox.clean_parts(rel)
    if not parts:
        raise WorkspaceError("path required")
    target = sandbox.resolve("/".join(parts))
    if not target.exists():
        raise WorkspaceError("not found", 404)
    async with session_scope() as db:
        if target.is_dir():
            item = await recycle_core.trash_workspace_folder(db, "/".join(parts))
        else:
            item = await recycle_core.trash_workspace_file(db, "/".join(parts))
        return {"recycle_id": item.id, "original_path": item.original_path, "size": item.size}


async def preview(rel: str) -> dict[str, Any] | tuple[bytes, str]:
    """Text files -> JSON preview; images -> (bytes, mime). Never renders HTML/SVG inline."""
    sandbox = workspace()
    target = sandbox.resolve(rel)
    if not target.is_file():
        raise WorkspaceError("not found", 404)
    head = await asyncio.to_thread(_read_head, target, TEXT_PREVIEW_BYTES + 1)
    sniffed = sniff(head)
    if sniffed.kind in IMAGE_KINDS and target.stat().st_size <= 25 * 1024 * 1024:
        data = await asyncio.to_thread(target.read_bytes)
        return data, IMAGE_KINDS[sniffed.kind]
    if sniffed.family == "text" or sniffed.kind == "svg":
        text = head[:TEXT_PREVIEW_BYTES].decode("utf-8", "replace")
        return {"type": "text", "text": text, "truncated": len(head) > TEXT_PREVIEW_BYTES, "kind": sniffed.kind}
    return {"type": "none", "kind": sniffed.kind, "mime": sniffed.mime}


async def rescan(rel: str) -> dict[str, Any]:
    """Scan a workspace file again (or register a file that was placed on disk outside the app)."""
    sandbox = workspace()
    target = sandbox.resolve(rel)
    if not target.is_file():
        raise WorkspaceError("not found", 404)
    clean_rel = sandbox.rel(target)
    result = await scan_path(target, target.name)
    if result.verdict != "clean":
        await _quarantine(target, target.name, sha=result.sha256, engine=result.engine, verdict=result.verdict, findings=result.findings,
                          intended=clean_rel, releasable=result.verdict != "infected")
        async with session_scope() as db:
            record = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.rel_path == clean_rel))).scalar_one_or_none()
            if record is not None:
                record.trashed = True
                record.rel_path = f"~quarantine/{uuid.uuid4().hex[:8]}/{target.name}"
                record.scan_status = result.verdict
        return {"rel_path": clean_rel, "verdict": result.verdict, "findings": result.findings, "quarantined": True}
    async with session_scope() as db:
        record = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.rel_path == clean_rel))).scalar_one_or_none()
    if record is None:
        await register(clean_rel, kind=kind_for(clean_rel), mime=result.mime, size=target.stat().st_size, sha=result.sha256,
                       origin="user", scan_status="clean", scan_detail=f"{result.engine}: {result.summary()}")
    else:
        async with session_scope() as db:
            await db.execute(update(WorkspaceFile).where(WorkspaceFile.id == record.id).values(
                scan_status="clean" if record.scan_status != "released" else "released", scan_detail=f"{result.engine}: {result.summary()}"))
    await _report(clean_rel, result.sha256, result.engine, "clean", {"findings": []})
    return {"rel_path": clean_rel, "verdict": "clean", "findings": [], "quarantined": False}


# -------------------------------------------------------------- quarantine
async def list_quarantine(limit: int = DEFAULT_PAGE, cursor: str | None = None) -> dict[str, Any]:
    """``total`` comes with the first page. A file that is gone from the disk (an antivirus may remove it) is listed as
    ``missing``, so the list and its count agree; deleting it clears the entry."""
    quarantined = func.starts_with(ScanReport.target, literal_column("'quarantine/'"))  # literal: matches ix_scan_reports_quarantine
    async with session_scope() as db:
        page = await fetch_page(db, select(ScanReport).where(quarantined), [ScanReport.scanned_at.desc(), ScanReport.id.desc()],
                                limit=limit, cursor=cursor)
        total = None if cursor else await db.scalar(select(func.count(ScanReport.id)).where(quarantined))
    names = [row.target.removeprefix("quarantine/") for row in page.items]
    present = await asyncio.to_thread(lambda: {name for name in names if _quarantine_path(name).exists()})
    items = []
    for row, stored in zip(page.items, names):
        missing = stored not in present
        try:
            detail = json.loads(row.detail or "{}")
        except ValueError:
            detail = {}
        items.append({
            "id": row.id, "name": detail.get("name", stored), "verdict": row.verdict, "engine": row.engine,
            "findings": detail.get("findings", []), "intended": detail.get("intended", ""), "size": detail.get("size", 0),
            "releasable": bool(detail.get("releasable")) and not missing, "missing": missing, "sha256": row.sha256,
            "scanned_at": row.scanned_at.isoformat(),
        })
    return {"items": items, "next_cursor": page.next_cursor, **({} if total is None else {"total": total})}


async def _quarantined(report_id: int, *, may_be_missing: bool = False) -> tuple[ScanReport, dict[str, Any], Path]:
    async with session_scope() as db:
        report = await db.get(ScanReport, report_id)
    if report is None or not report.target.startswith("quarantine/"):
        raise WorkspaceError("quarantined file not found", 404)
    path = _quarantine_path(report.target.removeprefix("quarantine/"))
    if not may_be_missing and not path.exists():
        raise WorkspaceError("quarantined file is missing on disk", 404)
    try:
        detail = json.loads(report.detail or "{}")
    except ValueError:
        detail = {}
    return report, detail, path


async def release(report_id: int) -> dict[str, Any]:
    report, detail, path = await _quarantined(report_id)
    if not detail.get("releasable"):
        raise WorkspaceError("infected files can never be released", 403)
    sandbox = workspace()
    intended = detail.get("intended") or path.name.split("__", 1)[-1]
    try:
        rel = sandbox.unique_rel(intended)
        parent = sandbox.resolve(rel).parent
        if not parent.exists():
            rel = sandbox.unique_rel(rel.rsplit("/", 1)[-1])
    except SandboxViolation as exc:
        raise WorkspaceError(f"cannot restore to {intended!r}: {exc}") from exc
    findings = "; ".join(detail.get("findings", [])) or "released by user"
    staged = get_paths().tmp / f"release-{uuid.uuid4().hex[:8]}"
    await asyncio.to_thread(os.replace, path, staged)
    record = await _store_clean(staged, rel, mime=sniff(await asyncio.to_thread(_read_head, staged, 4096)).mime,
                                sha=report.sha256, origin="upload", scan_status="released", scan_detail=f"released despite: {findings}")
    async with session_scope() as db:
        await db.execute(update(ScanReport).where(ScanReport.id == report_id).values(target=f"released/{rel}"[:500]))
    return file_json(record)


async def delete_quarantined(report_id: int) -> None:
    report, _detail, path = await _quarantined(report_id, may_be_missing=True)
    await asyncio.to_thread(_unlink, path)
    async with session_scope() as db:
        await db.execute(update(ScanReport).where(ScanReport.id == report_id).values(target=("purged/" + report.target.removeprefix("quarantine/"))[:500]))
