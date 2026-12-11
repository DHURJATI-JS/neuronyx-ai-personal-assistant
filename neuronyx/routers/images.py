"""FLUX image generation API (background candidates for Word / PowerPoint)."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..core import jobs as jobs_core
from ..security.auth import api_user
from ..security.ratelimit import hit
from ..services import imagegen

router = APIRouter()


@router.get("/api/images/status")
async def image_status(session=Depends(api_user)):
    return await imagegen.status()


class GenerateIn(BaseModel):
    prompt: str = Field(min_length=3, max_length=600)
    count: int = Field(default=4, ge=1, le=4)
    aspect: Literal["slide", "page", "square", "wide"] = "slide"
    purpose: Literal["background", "picture"] = "background"


@router.post("/api/images/generate")
async def generate(body: GenerateIn, session=Depends(api_user)):
    ok, why = await imagegen.available()
    if not ok:
        raise HTTPException(503, why)
    limit = await hit("images", limit=12, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "Too many image requests - FLUX needs a moment.", headers={"Retry-After": str(limit.reset_in)})
    job_id = await jobs_core.enqueue(
        "image.generate", body.model_dump(), title=f"FLUX: {body.prompt[:60]}", notify=True, max_attempts=1,
    )
    return {"job_id": job_id}


@router.get("/api/images/{job_id}/{index}")
async def candidate(job_id: str, index: int, session=Depends(api_user)):
    try:
        path = imagegen.candidate_path(job_id, index)
    except ValueError as exc:
        raise HTTPException(404, "image not found") from exc
    if not path.is_file():
        raise HTTPException(404, "image not found (it may have expired)")
    return Response(path.read_bytes(), media_type="image/png", headers={"cache-control": "private, max-age=3600"})
