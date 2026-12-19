"""Workspace file manager (DATA/workspace): uploads with malware scanning, browse, rename/move/mkdir, trash, quarantine."""

from __future__ import annotations

import os
import uuid
from typing import Annotated, Literal

import aiofiles
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from ..config import get_settings
from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
from ..core.paths import get_paths, workspace
from ..core.recycle import RecycleError
from ..core.sandbox import SandboxViolation
from ..security.auth import api_user, page_user
from ..services import workspace as ws
from ..templating import render

router = APIRouter()
CHUNK = 1024 * 1024
FolderCursor = Annotated[str | None, Query(max_length=2400)]  # holds a file name twice: up to 255 characters of 3 bytes each


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, ws.WorkspaceError):
        return HTTPException(exc.status, str(exc))
    if isinstance(exc, SandboxViolation):
        return HTTPException(400, f"path rejected: {exc}")
    if isinstance(exc, (FileExistsError,)):
        return HTTPException(409, "an item with that name already exists")
    if isinstance(exc, FileNotFoundError):
        return HTTPException(404, "not found")
    if isinstance(exc, RecycleError):
        return HTTPException(409, str(exc))
    return HTTPException(400, str(exc))


@router.get("/files")
async def files_page(request: Request, path: str = "", tab: str = "workspace", session=Depends(page_user)):
    return render(request, "files.html", page="files", title="files", path=path[:400], tab=tab if tab in ("workspace", "recycle", "quarantine") else "workspace")


@router.get("/api/files")
async def list_files(path: str = Query("", max_length=400), limit: PageLimit = DEFAULT_PAGE, cursor: FolderCursor = None, session=Depends(api_user)):
    try:
        return await ws.list_folder(path, limit, cursor)
    except (ws.WorkspaceError, SandboxViolation) as exc:
        raise _http(exc) from exc


@router.post("/api/files/upload")
async def upload(folder: str = Query("", max_length=400), files: list[UploadFile] = File(...), session=Depends(api_user)):
    limit = get_settings().max_upload_mb * 1024 * 1024
    staging = get_paths().tmp / "uploads"
    staging.mkdir(parents=True, exist_ok=True)
    results = []
    for upload_file in files[:25]:
        staged = staging / uuid.uuid4().hex
        size = 0
        too_big = False
        async with aiofiles.open(staged, "wb") as handle:
            while True:
                chunk = await upload_file.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    too_big = True
                    break
                await handle.write(chunk)
        await upload_file.close()
        name = upload_file.filename or "upload"
        if too_big or size == 0:
            try:
                os.unlink(staged)
            except FileNotFoundError:
                pass
            message = f"larger than the {get_settings().max_upload_mb} MB limit" if too_big else "empty file"
            results.append({"name": name, "status": "rejected", "message": message, "rel_path": None, "file_id": None, "verdict": "", "findings": []})
            continue
        try:
            outcome = await ws.store_upload(staged, name, folder)
        except (ws.WorkspaceError, SandboxViolation) as exc:
            raise _http(exc) from exc
        results.append(outcome.as_dict())
    stored = sum(1 for r in results if r["status"] == "stored")
    status = 200 if stored == len(results) else 207 if stored else 422
    return JSONResponse({"results": results, "stored": stored}, status_code=status)


class PathIn(BaseModel):
    path: str = Field(min_length=1, max_length=400)


class RenameIn(PathIn):
    new_name: str = Field(min_length=1, max_length=120)


class MoveIn(PathIn):
    to_folder: str = Field(default="", max_length=400)


@router.post("/api/files/mkdir")
async def mkdir(body: PathIn, session=Depends(api_user)):
    try:
        return {"path": await ws.mkdir(body.path)}
    except (ws.WorkspaceError, SandboxViolation) as exc:
        raise _http(exc) from exc


@router.post("/api/files/rename")
async def rename(body: RenameIn, session=Depends(api_user)):
    try:
        return {"path": await ws.rename(body.path, body.new_name)}
    except (ws.WorkspaceError, SandboxViolation, FileExistsError, FileNotFoundError) as exc:
        raise _http(exc) from exc


@router.post("/api/files/move")
async def move(body: MoveIn, session=Depends(api_user)):
    try:
        return {"path": await ws.move(body.path, body.to_folder)}
    except (ws.WorkspaceError, SandboxViolation, FileExistsError, FileNotFoundError) as exc:
        raise _http(exc) from exc


@router.post("/api/files/delete")
async def delete(body: PathIn, session=Depends(api_user)):
    """Moves the file or folder to the recycle bin (never a permanent delete)."""
    try:
        return await ws.trash(body.path)
    except (ws.WorkspaceError, SandboxViolation, RecycleError) as exc:
        raise _http(exc) from exc


@router.post("/api/files/scan")
async def scan(body: PathIn, session=Depends(api_user)):
    try:
        return await ws.rescan(body.path)
    except (ws.WorkspaceError, SandboxViolation) as exc:
        raise _http(exc) from exc


def _disposition(kind: Literal["attachment", "inline"], name: str) -> str:
    ascii_name = "".join(ch if ch.isascii() and ch.isprintable() and ch not in '"\\;' else "_" for ch in name)
    return f'{kind}; filename="{ascii_name}"'


@router.get("/api/files/download")
async def download(path: str = Query(min_length=1, max_length=400), session=Depends(api_user)):
    try:
        target = workspace().resolve(path)
    except SandboxViolation as exc:
        raise _http(exc) from exc
    if not target.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(target, media_type="application/octet-stream", headers={"content-disposition": _disposition("attachment", target.name)})


@router.get("/api/files/preview")
async def preview(path: str = Query(min_length=1, max_length=400), session=Depends(api_user)):
    try:
        result = await ws.preview(path)
    except (ws.WorkspaceError, SandboxViolation) as exc:
        raise _http(exc) from exc
    if isinstance(result, tuple):
        data, mime = result
        return Response(data, media_type=mime, headers={"content-disposition": _disposition("inline", path.rsplit("/", 1)[-1]),
                                                        "cache-control": "private, max-age=60"})
    return result


# --------------------------------------------------------------- quarantine
@router.get("/api/files/quarantine")
async def quarantine(limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    return await ws.list_quarantine(limit, cursor)


class ConfirmIn(BaseModel):
    confirm: str = Field(default="", max_length=20)


@router.post("/api/files/quarantine/{report_id}/release")
async def release(report_id: int, body: ConfirmIn, session=Depends(api_user)):
    if body.confirm != "RELEASE":
        raise HTTPException(400, 'type RELEASE to confirm you accept the risk')
    try:
        return {"file": await ws.release(report_id)}
    except ws.WorkspaceError as exc:
        raise _http(exc) from exc


@router.post("/api/files/quarantine/{report_id}/delete")
async def delete_quarantined(report_id: int, body: ConfirmIn, session=Depends(api_user)):
    if body.confirm != "DELETE":
        raise HTTPException(400, "type DELETE to permanently delete this file")
    try:
        await ws.delete_quarantined(report_id)
    except ws.WorkspaceError as exc:
        raise _http(exc) from exc
    return {"ok": True}
