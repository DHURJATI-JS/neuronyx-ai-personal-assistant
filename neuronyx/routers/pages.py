"""Dashboard and legal pages."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from ..security.auth import api_user, optional_user, page_user
from ..security.sessions import Session
from ..services.settings_store import LEGAL_VERSION, set_setting, sync_legal_cache
from ..templating import render

router = APIRouter()


@router.get("/")
async def dashboard(request: Request, session: Session = Depends(page_user)):
    return render(request, "dashboard.html", page="dashboard", title="dashboard")


@router.get("/legal")
async def legal(request: Request, session: Session | None = Depends(optional_user)):
    return render(request, "legal.html", page="legal", title="legal", legal_version=LEGAL_VERSION, accept_mode=False)


@router.get("/legal/accept")
async def legal_accept_page(request: Request, session: Session = Depends(page_user)):
    return render(request, "legal.html", page="legal", title="terms", legal_version=LEGAL_VERSION, accept_mode=True)


class AcceptIn(BaseModel):
    accept: bool


@router.post("/api/legal/accept")
async def legal_accept(body: AcceptIn, session: Session = Depends(api_user)):
    if not body.accept:
        return {"ok": False}
    await set_setting("legal_accepted", {"version": LEGAL_VERSION, "at": datetime.now(UTC).isoformat(), "user": session.user})
    await sync_legal_cache()
    return {"ok": True, "next": "/"}


@router.get("/favicon.ico")
async def favicon():
    return RedirectResponse("/static/img/logo.svg", status_code=308)
