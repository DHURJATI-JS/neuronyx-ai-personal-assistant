"""nyxsh terminal: page, command execution and Tab completion."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import terminal as terminal_service
from ..templating import render

router = APIRouter()


@router.get("/terminal")
async def terminal_page(request: Request, session=Depends(page_user)):
    return render(request, "terminal.html", page="terminal", title="nyxsh", commands=terminal_service.command_catalog())


class ExecIn(BaseModel):
    line: str = Field(default="", max_length=8000)
    cwd: str = Field(default="", max_length=400)
    conversation_id: int | None = None
    tz_offset: int | None = Field(default=None, ge=-840, le=840)


@router.post("/api/terminal/exec")
async def exec_line(body: ExecIn, session=Depends(api_user)):
    limit = await hit("terminal", limit=180, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "slow down - too many commands", headers={"Retry-After": str(limit.reset_in)})
    return await terminal_service.execute(
        body.line,
        user=session.user,
        cwd=body.cwd,
        conversation_id=body.conversation_id,
        tz_offset=body.tz_offset,
    )


@router.get("/api/terminal/complete")
async def complete(
    line: str = Query(default="", max_length=2000),
    cwd: str = Query(default="", max_length=400),
    session=Depends(api_user),
):
    return await terminal_service.complete(line, cwd)


@router.get("/api/terminal/commands")
async def commands(session=Depends(api_user)):
    return {"commands": terminal_service.command_catalog()}
