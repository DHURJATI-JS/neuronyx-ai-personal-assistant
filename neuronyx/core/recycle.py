"""Recycle bin. Deleting anything moves it here; only the user can purge it, by hand."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session_scope
from ..models import MediaItem, RecycleItem, WorkspaceFile
from .paths import get_paths, workspace
from .text import safe_filename

log = logging.getLogger("neuronyx.recycle")
PURGE_BATCH = 200


class RecycleError(RuntimeError):
    pass


def _bin_path(stored_name: str) -> Path:
    return get_paths().recycle / stored_name


def _size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(child.stat().st_size for child in path.rglob("*") if child.is_file())


async def recycle(db: AsyncSession, source: Path, *, kind: str, original_path: str, meta: dict[str, Any] | None = None) -> RecycleItem:
    """Move ``source`` (inside DATA) into the recycle bin and record it. Caller commits."""
    if not source.exists():
        raise RecycleError("nothing to delete")
    data_root = Path(os.path.realpath(get_paths().root))
    real = Path(os.path.realpath(source))
    try:
        real.relative_to(data_root)
    except ValueError as exc:
        raise RecycleError("refusing to touch files outside DATA") from exc
    stored = f"{uuid.uuid4().hex[:12]}__{safe_filename(source.name)}"
    size = await asyncio.to_thread(_size, source)
    await asyncio.to_thread(os.replace, source, _bin_path(stored))
    item = RecycleItem(kind=kind, original_path=original_path, stored_name=stored, size=size, meta=meta or {})
    db.add(item)
    await db.flush()
    return item


async def trash_workspace_file(db: AsyncSession, rel_path: str) -> RecycleItem:
    sandbox = workspace()
    target = sandbox.resolve(rel_path)
    rel = sandbox.rel(target)
    record = (await db.execute(select(WorkspaceFile).where(WorkspaceFile.rel_path == rel))).scalar_one_or_none()
    item = await recycle(db, target, kind="workspace", original_path=rel, meta={"file_id": record.id if record else None})
    if record is not None:
        record.trashed = True
        record.rel_path = f"~trash/{item.stored_name}"
    return item


async def trash_workspace_folder(db: AsyncSession, rel_path: str) -> RecycleItem:
    """Recycle a whole workspace folder; its registered files (and their versions) move with it."""
    sandbox = workspace()
    target = sandbox.resolve(rel_path)
    rel = sandbox.rel(target)
    item = await recycle(db, target, kind="workspace", original_path=rel, meta={"folder": True})
    prefix = rel + "/"
    await db.execute(
        update(WorkspaceFile)
        .where(func.starts_with(WorkspaceFile.rel_path, prefix))
        .values(trashed=True, rel_path=func.concat(f"~trash/{item.stored_name}/", func.substr(WorkspaceFile.rel_path, len(prefix) + 1)))
        .execution_options(synchronize_session=False)
    )
    return item


async def restore(db: AsyncSession, item_id: int) -> str:
    item = await db.get(RecycleItem, item_id)
    if item is None:
        raise RecycleError("item not found")
    stored = _bin_path(item.stored_name)
    if not stored.exists():
        raise RecycleError("the recycled file is missing on disk")
    paths = get_paths()
    if item.kind == "workspace":
        sandbox = workspace()
        rel = sandbox.unique_rel(item.original_path)
        dest = sandbox.resolve(rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(os.replace, stored, dest)
        file_id = item.meta.get("file_id")
        if file_id:
            record = await db.get(WorkspaceFile, file_id)
            if record is not None:
                record.trashed = False
                record.rel_path = rel
        if item.meta.get("folder"):
            prefix = f"~trash/{item.stored_name}/"
            await db.execute(
                update(WorkspaceFile)
                .where(func.starts_with(WorkspaceFile.rel_path, prefix))
                .values(trashed=False, rel_path=func.concat(rel + "/", func.substr(WorkspaceFile.rel_path, len(prefix) + 1)))
                .execution_options(synchronize_session=False)
            )
        restored = rel
    elif item.kind == "media":
        dest = paths.media / item.original_path
        if dest.exists():
            raise RecycleError("a media file with that name already exists")
        await asyncio.to_thread(os.replace, stored, dest)
        media_id = item.meta.get("media_id")
        if media_id:
            media = await db.get(MediaItem, media_id)
            if media is not None:
                media.trashed = False
        restored = item.original_path
    elif item.kind == "character":
        dest = paths.characters / item.original_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            raise RecycleError("a character file with that name already exists")
        await asyncio.to_thread(os.replace, stored, dest)
        restored = item.original_path
    else:
        raise RecycleError(f"unknown recycle kind {item.kind}")
    await db.delete(item)
    await db.flush()
    return restored


def _erase_files(names: list[str]) -> set[str]:
    """Remove these from the bin folder. Returns the ones that could not be removed (a file some program holds open)."""
    stuck = set()
    for name in names:
        path = _bin_path(name)
        try:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("cannot delete %s from the recycle bin: %s", name, exc)
            stuck.add(name)
    return stuck


async def _purge(db: AsyncSession, items: list[RecycleItem]) -> int:
    """The files first, then every row that belongs to them in at most four statements, however many items there are."""
    stuck = await asyncio.to_thread(_erase_files, [item.stored_name for item in items])
    items = [item for item in items if item.stored_name not in stuck]
    files = [item.meta["file_id"] for item in items if item.kind == "workspace" and item.meta.get("file_id")]
    folders = [item.stored_name for item in items if item.kind == "workspace" and item.meta.get("folder")]
    media = [item.meta["media_id"] for item in items if item.kind == "media" and item.meta.get("media_id")]
    doomed = []
    if files:
        doomed.append(delete(WorkspaceFile).where(WorkspaceFile.id.in_(files), WorkspaceFile.trashed.is_(True)))
    if folders:  # their files are kept as ~trash/<stored name>/...
        doomed.append(delete(WorkspaceFile).where(func.starts_with(WorkspaceFile.rel_path, "~trash/"), WorkspaceFile.trashed.is_(True),
                                                  func.split_part(WorkspaceFile.rel_path, "/", 2).in_(folders)))
    if media:
        doomed.append(delete(MediaItem).where(MediaItem.id.in_(media), MediaItem.trashed.is_(True)))
    for stmt in doomed:
        await db.execute(stmt.execution_options(synchronize_session=False))
    if not items:
        return 0
    gone = delete(RecycleItem).where(RecycleItem.id.in_([item.id for item in items])).execution_options(synchronize_session=False)
    return (await db.execute(gone)).rowcount


async def purge(db: AsyncSession, item_id: int) -> None:
    """Permanent deletion - exposed only to the signed-in user's explicit action."""
    item = await db.get(RecycleItem, item_id)
    if item is None:
        raise RecycleError("item not found")
    if not await _purge(db, [item]):
        raise RecycleError("the file is in use by another program - close it and try again")


async def empty_bin() -> int:
    """Permanently delete everything that is in the bin now (not what lands there meanwhile), one batch per transaction."""
    removed = last = 0
    async with session_scope() as db:
        newest = await db.scalar(select(func.max(RecycleItem.id))) or 0
    while True:
        async with session_scope() as db:
            batch = select(RecycleItem).where(RecycleItem.id > last, RecycleItem.id <= newest).order_by(RecycleItem.id).limit(PURGE_BATCH)
            items = list((await db.execute(batch)).scalars())
            if not items:
                return removed
            last = items[-1].id
            removed += await _purge(db, items)
