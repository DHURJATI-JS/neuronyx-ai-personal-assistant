"""Music & video library: rights-confirmed uploads, Range streaming, AI DJ picks."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
from ..core.ranges import ranged_file_response
from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import media as media_service
from ..services.media import MediaError
from ..templating import render

router = APIRouter()


def _fail(exc: MediaError) -> HTTPException:
    return HTTPException(exc.status, str(exc))


@router.get("/media")
async def media_page(request: Request, tab: str = "audio", session=Depends(page_user)):
    tab = tab if tab in ("audio", "video") else "audio"
    return render(request, "media.html", page="media", title="media", data={"tab": tab, "presets": media_service.PRESET_MOODS})


@router.get("/api/media")
async def list_media(
    kind: Literal["audio", "video"] | None = None,
    category: str | None = Query(default=None, max_length=80),
    mood: str | None = Query(default=None, max_length=32),
    q: str | None = Query(default=None, max_length=100),
    limit: PageLimit = DEFAULT_PAGE,
    cursor: PageCursor = None,
    session=Depends(api_user),
):
    return await media_service.list_media(kind, category, mood, q, limit, cursor)


@router.get("/api/media/facets")
async def facets(kind: Literal["audio", "video"] | None = None, session=Depends(api_user)):
    return await media_service.facets(kind)


class UploadIn(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=1)
    kind: Literal["audio", "video"] | None = None
    title: str = Field(default="", max_length=200)
    artist: str = Field(default="", max_length=200)
    category: str = Field(default="", max_length=80)
    moods: list[str] = Field(default_factory=list, max_length=16)
    tags: list[str] | str = Field(default_factory=list)
    description: str = Field(default="", max_length=4000)
    rights_confirmed: bool = False


@router.post("/api/media/uploads")
async def create_upload(body: UploadIn, session=Depends(api_user)):
    try:
        return await media_service.create_upload(body.model_dump())
    except MediaError as exc:
        raise _fail(exc) from exc


@router.put("/api/media/uploads/{upload_id}")
async def finish_upload(upload_id: str, request: Request, session=Depends(api_user)):
    if not upload_id.isalnum() or len(upload_id) != 32:
        raise HTTPException(404, "upload not found")
    try:
        return await media_service.finish_upload(upload_id, request.stream())
    except MediaError as exc:
        raise _fail(exc) from exc


class PickIn(BaseModel):
    text: str = Field(default="", max_length=500)
    kind: Literal["audio", "video"] | None = None
    moods: list[str] = Field(default_factory=list, max_length=8)
    exclude: list[int] = Field(default_factory=list, max_length=50)


@router.post("/api/media/pick")
async def pick(body: PickIn, session=Depends(api_user)):
    if not (await hit("media-pick", limit=60, window_s=60)).allowed:
        raise HTTPException(429, "Slow down a little.")
    return await media_service.pick(body.text, kind=body.kind, moods=body.moods or None, exclude=body.exclude or None)


@router.get("/api/media/{media_id}")
async def get_media(media_id: int, session=Depends(api_user)):
    item = await media_service.get_item(media_id)
    if item is None:
        raise HTTPException(404, "media not found")
    return media_service.serialize(item)


class MediaPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    artist: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=80)
    moods: list[str] | None = Field(default=None, max_length=16)
    tags: list[str] | str | None = None
    description: str | None = Field(default=None, max_length=4000)


@router.patch("/api/media/{media_id}")
async def patch_media(media_id: int, body: MediaPatch, session=Depends(api_user)):
    try:
        return await media_service.update_item(media_id, body.model_dump(exclude_none=True))
    except MediaError as exc:
        raise _fail(exc) from exc


@router.get("/api/media/{media_id}/stream")
async def stream(media_id: int, request: Request, session=Depends(api_user)):
    item = await media_service.get_item(media_id)
    if item is None or item.scan_status != "clean":
        raise HTTPException(404, "media not found")
    path = media_service.media_path(item)
    if not path.is_file():
        raise HTTPException(404, "media file is missing on disk")
    filename = item.file_name.split("__", 1)[-1]
    return ranged_file_response(request, path, item.mime, filename=filename, inline=True)


@router.post("/api/media/{media_id}/played")
async def played(media_id: int, session=Depends(api_user)):
    if not await media_service.mark_played(media_id):
        raise HTTPException(404, "media not found")
    return {"ok": True}


@router.delete("/api/media/{media_id}")
async def trash(media_id: int, session=Depends(api_user)):
    try:
        return {"ok": True, **(await media_service.trash_item(media_id))}
    except MediaError as exc:
        raise _fail(exc) from exc


@router.post("/api/media/{media_id}/restore")
async def restore(media_id: int, session=Depends(api_user)):
    try:
        return await media_service.restore_item(media_id)
    except MediaError as exc:
        raise _fail(exc) from exc
