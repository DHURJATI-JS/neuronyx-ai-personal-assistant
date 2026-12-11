"""All-or-nothing document writes with version snapshots stored in PostgreSQL.

``save_document`` either fully succeeds (validated bytes on disk + a new
``file_versions`` row + updated ``workspace_files`` row) or changes nothing:

1. the new bytes are validated (e.g. re-opened with python-docx) *before* anything is touched;
2. a DB transaction locks the file row and inserts the version (constraints checked by flush);
3. the file is replaced atomically on disk (temp file + fsync + ``os.replace``);
4. the transaction commits - if the commit fails, the previous bytes are put back.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import select

from ..config import get_settings
from ..db import session_scope
from ..models import FileVersion, WorkspaceFile
from .paths import workspace
from .sandbox import sha256_bytes
from .sniff import extension, sniff

OFFICE_KINDS = {"docx", "xlsx", "pptx"}


class VersionError(RuntimeError):
    pass


def kind_for(rel_path: str, data: bytes | None = None) -> str:
    ext = extension(rel_path)
    if ext in ("docx", "xlsx", "pptx", "csv", "pdf"):
        return ext
    if ext in ("md", "txt", "json", "log", "py", "js", "ts", "html", "css", "sql", "yaml", "yml", "toml"):
        return "text"
    if ext in ("png", "jpg", "jpeg", "gif", "webp", "bmp"):
        return "image"
    if data is not None:
        sniffed = sniff(data)
        if sniffed.family == "image":
            return "image"
        if sniffed.family == "text":
            return "text"
    return "other"


async def save_document(
    rel_path: str,
    data: bytes,
    *,
    author: str,
    note: str = "",
    origin: str = "ai",
    validate: Callable[[bytes], None] | None = None,
    scan_status: str = "clean",
    scan_detail: str = "",
    expect_version: int | None = None,
    _fail_before_commit: bool = False,
) -> WorkspaceFile:
    """Write ``data`` to ``rel_path`` inside the workspace and snapshot it as a new version.

    ``expect_version`` makes the write conditional (optimistic concurrency): it fails with
    VersionError if somebody saved another version since the caller read the file."""
    settings = get_settings()
    if len(data) > settings.max_version_mb * 1024 * 1024:
        raise VersionError(f"file exceeds the {settings.max_version_mb} MB version limit")
    sandbox = workspace()
    target = sandbox.resolve(rel_path)
    rel = sandbox.rel(target) if target.exists() else "/".join(sandbox.clean_parts(rel_path))
    if validate is not None:
        try:
            await asyncio.to_thread(validate, data)
        except Exception as exc:  # the document is broken: nothing is written
            raise VersionError(f"validation failed: {exc}") from exc

    backup: bytes | None = await asyncio.to_thread(target.read_bytes) if target.exists() else None
    digest = sha256_bytes(data)
    mime = sniff(data).mime
    wrote_file = False
    try:
        async with session_scope() as db:
            record = (
                await db.execute(select(WorkspaceFile).where(WorkspaceFile.rel_path == rel).with_for_update())
            ).scalar_one_or_none()
            if expect_version is not None and (record.current_version if record is not None else 0) != expect_version:
                raise VersionError("the file was changed by someone else since it was read - nothing was saved")
            if record is None:
                record = WorkspaceFile(rel_path=rel, kind=kind_for(rel, data), origin=origin, current_version=0)
                db.add(record)
                await db.flush()
            next_no = record.current_version + 1
            db.add(
                FileVersion(
                    file_id=record.id,
                    version_no=next_no,
                    content=data,
                    sha256=digest,
                    size=len(data),
                    author=author,
                    note=note[:300],
                )
            )
            record.current_version = next_no
            record.size = len(data)
            record.sha256 = digest
            record.mime = mime
            record.scan_status = scan_status
            record.scan_detail = scan_detail
            record.trashed = False
            record.updated_at = datetime.now(UTC)
            await db.flush()
            await asyncio.to_thread(sandbox.write_bytes_atomic, rel, data)
            wrote_file = True
            if _fail_before_commit:
                raise VersionError("simulated failure before commit")
            await db.commit()
            return record
    except BaseException:
        if wrote_file:
            if backup is None:
                await asyncio.to_thread(_remove_quietly, target)
            else:
                await asyncio.to_thread(sandbox.write_bytes_atomic, rel, backup)
        raise


def _remove_quietly(path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


async def restore_version(file_id: int, version_no: int, validate: Callable[[bytes], None] | None = None) -> WorkspaceFile:
    async with session_scope() as db:
        record = await db.get(WorkspaceFile, file_id)
        if record is None or record.trashed:
            raise VersionError("file not found")
        version = (
            await db.execute(
                select(FileVersion).where(FileVersion.file_id == file_id, FileVersion.version_no == version_no)
            )
        ).scalar_one_or_none()
        if version is None:
            raise VersionError("version not found")
        content = await db.scalar(select(FileVersion.content).where(FileVersion.id == version.id))
        rel = record.rel_path
    return await save_document(rel, content, author="restore", note=f"restored from v{version_no}", validate=validate)


async def read_version(file_id: int, version_no: int) -> tuple[str, bytes]:
    async with session_scope() as db:
        row = (
            await db.execute(
                select(WorkspaceFile.rel_path, FileVersion.content)
                .join(FileVersion, FileVersion.file_id == WorkspaceFile.id)
                .where(WorkspaceFile.id == file_id, FileVersion.version_no == version_no)
            )
        ).one_or_none()
    if row is None:
        raise VersionError("version not found")
    return row[0], row[1]
