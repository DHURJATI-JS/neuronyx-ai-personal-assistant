"""Office suite: Word / Excel / PowerPoint sub-apps, versions, AI generation, AI edits and pandas analysis."""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from ..core import jobs as jobs_core
from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
from ..core.paths import workspace
from ..core.text import first_line
from ..core.versions import VersionError, read_version, restore_version
from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import office_jobs
from ..services.office import OpError, appearance
from ..services.workspace import WorkspaceError, file_json, get_record, read_file, recent_files, validator_for
from ..templating import render

router = APIRouter()

async def _throttle() -> None:
    """LLM-backed office jobs are expensive: at most 30 per minute."""
    limit = await hit("office-ai", limit=30, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "Too many AI office jobs - give the models a moment.", headers={"Retry-After": str(limit.reset_in)})


PAGES = {"word": ("office_word.html", "docx"), "excel": ("office_excel.html", "xlsx"), "slides": ("office_slides.html", "pptx")}


def _http(exc: Exception) -> HTTPException:
    if isinstance(exc, WorkspaceError):
        return HTTPException(exc.status, str(exc))
    if isinstance(exc, OpError):
        return HTTPException(422, {"message": "the edit batch was rejected as a whole - nothing changed", "problems": exc.problems})
    if isinstance(exc, VersionError):
        return HTTPException(409, str(exc))
    return HTTPException(400, str(exc))


# ------------------------------------------------------------------- pages
@router.get("/office")
async def office_hub(request: Request, session=Depends(page_user)):
    return render(request, "office.html", page="office", title="office")


@router.get("/office/{app}")
async def office_app(app: str, request: Request, session=Depends(page_user)):
    if app not in PAGES:
        raise HTTPException(404, "unknown office app")
    template, kind = PAGES[app]
    return render(request, template, page=app, title=app, file_id=None, kind=kind)


@router.get("/office/{app}/{file_id}")
async def office_app_file(app: str, file_id: int, request: Request, session=Depends(page_user)):
    if app not in PAGES:
        raise HTTPException(404, "unknown office app")
    template, kind = PAGES[app]
    return render(request, template, page=app, title=app, file_id=file_id, kind=kind)


# --------------------------------------------------------------------- api
@router.get("/api/office/recent")
async def recent(kind: Literal["docx", "xlsx", "pptx", "csv", "all", "image"] = "all", limit: PageLimit = DEFAULT_PAGE,
                 cursor: PageCursor = None, session=Depends(api_user)):
    """``image``: the pictures for the design dialog's "attach image"."""
    kinds = ("docx", "xlsx", "pptx", "csv") if kind == "all" else (("xlsx", "csv") if kind == "xlsx" else (kind,))
    return await recent_files(kinds, limit, cursor)


@router.get("/api/office/themes")
async def themes(session=Depends(api_user)):
    return {"themes": appearance.themes_payload(), "defaults": appearance.DEFAULT_THEME, "fade": appearance.DEFAULT_FADE}


def _with_picture_url(record, preview: dict[str, Any]) -> dict[str, Any]:
    look = preview.get("appearance") if isinstance(preview, dict) else None
    if look and look.get("image"):
        look["image_url"] = f"/api/office/files/{record.id}/background?v={record.current_version}"
    return preview


@router.get("/api/office/files/{file_id}")
async def office_file(file_id: int, session=Depends(api_user)):
    try:
        record = await get_record(file_id)
        data = await read_file(record)
        preview = await office_jobs.preview_for(record, data)
    except (WorkspaceError, OpError) as exc:
        raise _http(exc) from exc
    except Exception as exc:  # corrupt document
        raise HTTPException(422, f"could not open the document: {exc}") from exc
    newest = await office_jobs.versions_for(record.id)  # older ones: /versions?cursor=
    return {"file": file_json(record), "app": office_jobs.APP_FOR_KIND.get(record.kind), "preview": _with_picture_url(record, preview),
            "versions": newest["versions"], "versions_next_cursor": newest["next_cursor"]}


class AppearanceIn(BaseModel):
    theme: str | None = Field(default=None, max_length=40)
    background: str | None = Field(default=None, max_length=9)  # "#RRGGBB"; "" = the theme's own colour
    accent: str | None = Field(default=None, max_length=9)
    fade: float | None = Field(default=None, ge=0, le=0.9)
    scope: Literal["all", "title"] | None = None
    prompt: str | None = Field(default=None, max_length=600)
    image_token: str | None = Field(default=None, max_length=60)  # a FLUX candidate "<job>:<index>"
    image_file_id: int | None = None  # an attached / workspace picture
    remove_image: bool = False
    expect_version: int | None = None


@router.post("/api/office/files/{file_id}/appearance")
async def set_appearance(file_id: int, body: AppearanceIn, session=Depends(api_user)):
    changes = body.model_dump(include={"theme", "background", "accent", "fade", "scope", "prompt"}, exclude_none=True)
    if body.image_token and body.image_file_id is not None:
        raise HTTPException(400, "pick either a FLUX picture or an attached picture, not both")
    try:
        record = await get_record(file_id)
        saved, look = await office_jobs.set_appearance(record, changes, image_token=body.image_token, image_file_id=body.image_file_id,
                                                       remove_image=body.remove_image, expect_version=body.expect_version)
    except (WorkspaceError, OpError, VersionError) as exc:
        raise _http(exc) from exc
    if look.get("image"):
        look["image_url"] = f"/api/office/files/{saved.id}/background?v={saved.current_version}"
    return {"file": file_json(saved), "version": saved.current_version, "appearance": look}


@router.get("/api/office/files/{file_id}/background")
async def background(file_id: int, session=Depends(api_user)):
    """The document's background picture: slides -> the original (the page lays the fade over it), Word -> the page."""
    try:
        record = await get_record(file_id)
        if record.kind not in appearance.KINDS:
            raise WorkspaceError("only Word and PowerPoint documents have a background picture", 415)
        data = await read_file(record)
    except WorkspaceError as exc:
        raise _http(exc) from exc
    blob = await asyncio.to_thread(appearance.background_picture, record.kind, data, original=record.kind == "pptx")
    if blob is None:
        raise HTTPException(404, "this document has no background picture")
    return Response(blob, media_type=appearance.picture_mime(blob), headers={"cache-control": "private, max-age=86400"})


@router.get("/api/office/files/{file_id}/versions")
async def versions(file_id: int, limit: PageLimit = DEFAULT_PAGE, cursor: PageCursor = None, session=Depends(api_user)):
    try:
        await get_record(file_id)
    except WorkspaceError as exc:
        raise _http(exc) from exc
    return await office_jobs.versions_for(file_id, limit, cursor)


def _attachment(name: str) -> str:
    ascii_name = "".join(ch if ch.isascii() and ch.isprintable() and ch not in '"\\;' else "_" for ch in name)
    return f'attachment; filename="{ascii_name}"'


@router.get("/api/office/files/{file_id}/download")
async def download(file_id: int, session=Depends(api_user)):
    try:
        record = await get_record(file_id)
        path = workspace().resolve(record.rel_path)
    except WorkspaceError as exc:
        raise _http(exc) from exc
    if not path.is_file():
        raise HTTPException(404, "file is missing on disk")
    name = record.rel_path.rsplit("/", 1)[-1]
    return FileResponse(path, media_type="application/octet-stream", headers={"content-disposition": _attachment(name)})


@router.get("/api/office/files/{file_id}/versions/{version_no}/download")
async def download_version(file_id: int, version_no: int, session=Depends(api_user)):
    try:
        rel, content = await read_version(file_id, version_no)
    except VersionError as exc:
        raise HTTPException(404, str(exc)) from exc
    name = rel.rsplit("/", 1)[-1]
    stem, dot, ext = name.rpartition(".")
    versioned = f"{stem} (v{version_no}).{ext}" if dot else f"{name} (v{version_no})"
    return Response(content, media_type="application/octet-stream", headers={"content-disposition": _attachment(versioned)})


@router.post("/api/office/files/{file_id}/versions/{version_no}/restore")
async def restore(file_id: int, version_no: int, session=Depends(api_user)):
    try:
        record = await get_record(file_id)
        saved = await restore_version(file_id, version_no, validate=validator_for(record.kind))
    except (WorkspaceError, VersionError) as exc:
        raise _http(exc) from exc
    return {"file": file_json(saved), "version": saved.current_version}


class OpsIn(BaseModel):
    ops: list[dict[str, Any]] = Field(min_length=1, max_length=200)
    note: str = Field(default="", max_length=300)
    expect_version: int | None = None


@router.post("/api/office/files/{file_id}/ops")
async def apply_ops(file_id: int, body: OpsIn, session=Depends(api_user)):
    """Apply a batch of structured edits. All-or-nothing: any invalid op -> 422 and the file is untouched."""
    try:
        record = await get_record(file_id)
        if body.expect_version is not None and body.expect_version != record.current_version:
            raise VersionError("the document changed since you opened it - reload first")
        saved, changes = await office_jobs.apply_ops(record, body.ops, author="user", note=body.note or f"{len(body.ops)} edit(s)")
    except (WorkspaceError, OpError, VersionError) as exc:
        raise _http(exc) from exc
    return {"file": file_json(saved), "version": saved.current_version, "changes": changes}


class MarkdownIn(BaseModel):
    markdown: str = Field(min_length=1, max_length=400_000)
    expect_version: int | None = None


@router.post("/api/office/files/{file_id}/markdown")
async def save_markdown(file_id: int, body: MarkdownIn, session=Depends(api_user)):
    try:
        record = await get_record(file_id)
        if body.expect_version is not None and body.expect_version != record.current_version:
            raise VersionError("the document changed since you opened it - reload first")
        saved = await office_jobs.save_markdown(record, body.markdown)
    except (WorkspaceError, VersionError) as exc:
        raise _http(exc) from exc
    return {"file": file_json(saved), "version": saved.current_version}


class NewIn(BaseModel):
    kind: Literal["docx", "xlsx", "pptx"]
    filename: str = Field(min_length=1, max_length=120)
    folder: str = Field(default="", max_length=300)


@router.post("/api/office/new")
async def new_document(body: NewIn, session=Depends(api_user)):
    try:
        record = await office_jobs.create_blank(body.kind, body.filename, body.folder)
    except (WorkspaceError, VersionError, ValueError) as exc:
        raise _http(exc) from exc
    return {"file": file_json(record), "link": office_jobs.link_for(record)}


class GenerateIn(BaseModel):
    kind: Literal["docx", "xlsx", "pptx"]
    request: str = Field(min_length=3, max_length=6000)
    filename: str | None = Field(default=None, max_length=120)
    folder: str = Field(default=office_jobs.AI_FOLDER, max_length=300)
    slides: int | None = Field(default=None, ge=2, le=20)


@router.post("/api/office/generate")
async def generate(body: GenerateIn, session=Depends(api_user)):
    if body.folder:
        try:
            workspace().clean_parts(body.folder)
        except Exception as exc:
            raise HTTPException(400, f"invalid folder: {exc}") from exc
    await _throttle()
    label = {"docx": "Word document", "xlsx": "spreadsheet", "pptx": "presentation"}[body.kind]
    job_id = await jobs_core.enqueue(
        "office.generate",
        {"kind": body.kind, "request": body.request, "filename": body.filename, "folder": body.folder, "slides": body.slides},
        title=f"Generate {label}: {first_line(body.request, 60)}",
    )
    return {"job_id": job_id}


class InstructionIn(BaseModel):
    instruction: str = Field(min_length=2, max_length=4000)


@router.post("/api/office/files/{file_id}/modify")
async def modify(file_id: int, body: InstructionIn, session=Depends(api_user)):
    try:
        record = await get_record(file_id, ai=True)
    except WorkspaceError as exc:
        raise _http(exc) from exc
    if record.kind not in ("docx", "xlsx", "csv", "pptx"):
        raise HTTPException(415, "only office documents can be edited by the AI")
    await _throttle()
    job_id = await jobs_core.enqueue(
        "office.modify", {"file_id": file_id, "instruction": body.instruction},
        title=f"AI edit {record.rel_path.rsplit('/', 1)[-1]}: {first_line(body.instruction, 50)}",
    )
    return {"job_id": job_id}


class AnalyzeIn(BaseModel):
    sheet: str | None = Field(default=None, max_length=120)


@router.post("/api/office/files/{file_id}/analyze")
async def analyze(file_id: int, body: AnalyzeIn, session=Depends(api_user)):
    try:
        record = await get_record(file_id, ai=True)
    except WorkspaceError as exc:
        raise _http(exc) from exc
    if record.kind not in ("xlsx", "csv"):
        raise HTTPException(415, "only spreadsheets can be analysed")
    await _throttle()
    job_id = await jobs_core.enqueue(
        "office.analyze", {"file_id": file_id, "sheet": body.sheet},
        title=f"Analyse {record.rel_path.rsplit('/', 1)[-1]}", notify=True,
    )
    return {"job_id": job_id}
