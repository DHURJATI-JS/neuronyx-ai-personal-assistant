"""E-mail pages and APIs (drafts, send with confirmation, reply threading, IMAP sync, AI writing help)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, update

from ..config import get_settings
from ..core.jobs import enqueue
from ..db import session_scope
from ..models import Email
from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import mail as mail_service
from ..services.mail import MailError, RateLimited
from ..templating import render

router = APIRouter()


def _fail(exc: MailError) -> HTTPException:
    if isinstance(exc, RateLimited):
        return HTTPException(429, str(exc), headers={"Retry-After": str(exc.reset_in)})
    return HTTPException(422, str(exc))


@router.get("/mail")
async def mail_page(request: Request, folder: str = "inbox", draft: int | None = None, email: int | None = None, session=Depends(page_user)):
    folder = folder if folder in mail_service.FOLDERS else "inbox"
    return render(request, "mail.html", page="mail", title="mail", data={"folder": folder, "draft": draft, "email": email})


@router.get("/api/mail/status")
async def status(session=Depends(api_user)):
    return await mail_service.status()


@router.get("/api/mail")
async def list_mail(
    folder: Literal["inbox", "draft", "sent", "trash"] = "inbox",
    q: str | None = Query(default=None, max_length=200),
    limit: int = Query(100, ge=1, le=500),
    session=Depends(api_user),
):
    stmt = select(Email).where(Email.folder == folder)
    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(or_(Email.subject.ilike(pattern), Email.from_addr.ilike(pattern), Email.to_addrs.ilike(pattern), Email.body_text.ilike(pattern)))
    order = func.coalesce(Email.received_at, Email.sent_at, Email.updated_at, Email.created_at)
    async with session_scope() as db:
        rows = (await db.execute(stmt.order_by(order.desc()).limit(limit))).scalars().all()
    return {"folder": folder, "emails": [mail_service.serialize_email(row, full=False) for row in rows]}


@router.get("/api/mail/{email_id}")
async def get_mail(email_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        item = await db.get(Email, email_id)
        if item is None:
            raise HTTPException(404, "email not found")
        if not item.seen:
            item.seen = True
        return mail_service.serialize_email(item)


class DraftIn(BaseModel):
    to: list[str] | str = Field(default_factory=list)
    cc: list[str] | str = Field(default_factory=list)
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=200_000)


@router.post("/api/mail/drafts")
async def create_draft(body: DraftIn, session=Depends(api_user)):
    return await mail_service.save_draft(body.model_dump())


@router.put("/api/mail/drafts/{draft_id}")
async def update_draft(draft_id: int, body: DraftIn, session=Depends(api_user)):
    try:
        return await mail_service.save_draft(body.model_dump(), draft_id)
    except MailError as exc:
        raise HTTPException(404, str(exc)) from exc


class SendIn(BaseModel):
    draft_id: int | None = None
    to: list[str] | str | None = None
    cc: list[str] | str | None = None
    subject: str | None = Field(default=None, max_length=500)
    body: str | None = Field(default=None, max_length=200_000)
    confirm: bool = False


@router.post("/api/mail/send")
async def send(body: SendIn, session=Depends(api_user)):
    if not body.confirm:
        raise HTTPException(400, "Sending needs an explicit confirmation (confirm: true).")
    if not get_settings().smtp_configured:
        raise HTTPException(409, "SMTP is not configured - the message stays in Drafts.")
    fields = {name: value for name, value in body.model_dump(exclude={"draft_id", "confirm"}).items() if value is not None}
    try:
        mail_service.parse_recipients(fields.get("to"))
        mail_service.parse_recipients(fields.get("cc"))
        draft = await mail_service.save_draft(fields, body.draft_id)
        return await mail_service.send_email_record(draft["id"])
    except MailError as exc:
        if str(exc) == "draft not found":
            raise HTTPException(404, str(exc)) from exc
        raise _fail(exc) from exc


@router.post("/api/mail/{email_id}/reply")
async def reply(email_id: int, all: bool = False, session=Depends(api_user)):
    try:
        return await mail_service.create_reply_draft(email_id, reply_all=all)
    except MailError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/api/mail/{email_id}/trash")
async def trash(email_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        result = await db.execute(update(Email).where(Email.id == email_id, Email.folder != "trash").values(folder="trash").returning(Email.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "email not found")
    return {"ok": True}


@router.post("/api/mail/{email_id}/restore")
async def restore(email_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        item = await db.get(Email, email_id)
        if item is None or item.folder != "trash":
            raise HTTPException(404, "email is not in the trash")
        item.folder = "inbox" if (item.imap_uid or item.received_at) else "sent" if item.sent_at else "draft"
        return mail_service.serialize_email(item)


@router.delete("/api/mail/{email_id}")
async def delete_forever(email_id: int, confirm: bool = False, session=Depends(api_user)):
    if not confirm:
        raise HTTPException(400, "Permanent deletion needs confirm=true.")
    async with session_scope() as db:
        result = await db.execute(delete(Email).where(Email.id == email_id, Email.folder == "trash").returning(Email.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "only e-mails in the trash can be deleted permanently")
    return {"ok": True}


class AiIn(BaseModel):
    mode: Literal["draft", "rewrite", "reply", "smart_replies"]
    prompt: str = Field(default="", max_length=4000)
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=50_000)
    tone: Literal["", "formal", "friendly", "shorter", "longer", "grammar", "polite", "confident"] = ""
    email_id: int | None = None
    draft_id: int | None = None
    to_name: str = Field(default="", max_length=120)


@router.post("/api/mail/ai")
async def ai(body: AiIn, session=Depends(api_user)):
    if body.mode in ("reply", "smart_replies") and body.email_id is None and not body.body.strip():
        raise HTTPException(422, "pick the e-mail to reply to")
    if body.mode == "rewrite" and not body.body.strip():
        raise HTTPException(422, "write something first, then let the AI rewrite it")
    limit = await hit("mail-ai", limit=30, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "Too many AI requests - give the model a moment.", headers={"Retry-After": str(limit.reset_in)})
    payload: dict[str, Any] = body.model_dump()
    job_id = await mail_service.start_compose(payload)
    return {"job_id": job_id}


@router.post("/api/mail/sync")
async def sync(session=Depends(api_user)):
    if not get_settings().imap_configured:
        raise HTTPException(409, "IMAP is not configured (NYX_IMAP_HOST / NYX_IMAP_USERNAME / NYX_IMAP_PASSWORD).")
    job_id = await enqueue("mail.sync", {"limit": 50}, title="sync inbox", notify=False, max_attempts=2)
    return {"job_id": job_id}
