"""Recycle bin. Deleting anything moves it here; only the user can purge it, by hand."""

from __future__ import annotations

import asyncio
import os
import shutil
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import MediaItem, RecycleItem, WorkspaceFile
from .paths import get_paths, workspace
from .text import safe_filename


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


async def purge(db: AsyncSession, item_id: int) -> None:
    """Permanent deletion - exposed only to the signed-in user's explicit action."""
    item = await db.get(RecycleItem, item_id)
    if item is None:
        raise RecycleError("item not found")
    stored = _bin_path(item.stored_name)
    if stored.is_dir():
        await asyncio.to_thread(shutil.rmtree, stored, True)
    elif stored.exists():
        await asyncio.to_thread(stored.unlink)
    if item.kind == "workspace" and item.meta.get("file_id"):
        record = await db.get(WorkspaceFile, item.meta["file_id"])
        if record is not None and record.trashed:
            await db.delete(record)
    if item.kind == "workspace" and item.meta.get("folder"):
        await db.execute(
            delete(WorkspaceFile)
            .where(func.starts_with(WorkspaceFile.rel_path, f"~trash/{item.stored_name}/"), WorkspaceFile.trashed.is_(True))
            .execution_options(synchronize_session=False)
        )
    if item.kind == "media" and item.meta.get("media_id"):
        media = await db.get(MediaItem, item.meta["media_id"])
        if media is not None and media.trashed:
            await db.delete(media)
    await db.delete(item)
    await db.flush()
