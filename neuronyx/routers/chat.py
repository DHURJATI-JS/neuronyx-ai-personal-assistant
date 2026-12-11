"""Chat pages and APIs."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Literal

import aiofiles
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete, select, update
from sqlalchemy.orm import load_only

from ..core import jobs as jobs_core
from ..db import session_scope
from ..models import Action, Character, Conversation, Message
from ..security.auth import api_user, page_user
from ..security.ratelimit import hit
from ..services import actions as actions_service
from ..services import chat as chat_service
from ..services import chat_images
from ..config import get_settings
from ..core.paths import get_paths
from ..services.workspace import WorkspaceError, get_record, read_file
from ..templating import render

router = APIRouter()


@router.get("/chat")
async def chat_page(request: Request, session=Depends(page_user)):
    return render(request, "chat.html", page="chat", title="chat", conversation_id=None)


@router.get("/chat/{conversation_id}")
async def chat_conversation_page(conversation_id: int, request: Request, session=Depends(page_user)):
    async with session_scope() as db:
        if await db.get(Conversation, conversation_id) is None:
            raise HTTPException(404, "conversation not found")
    return render(request, "chat.html", page="chat", title="chat", conversation_id=conversation_id)


@router.get("/api/conversations")
async def conversations(mode: str | None = None, limit: int = Query(100, ge=1, le=500), session=Depends(api_user)):
    return {"conversations": await chat_service.list_conversations(limit=limit, mode=mode)}


class ConversationIn(BaseModel):
    title: str = Field(default="New chat", max_length=200)
    character_id: int | None = None
    mode: Literal["chat", "live", "terminal"] = "chat"


@router.post("/api/conversations")
async def create_conversation(body: ConversationIn, session=Depends(api_user)):
    conversation_id = await chat_service.ensure_conversation(None, character_id=body.character_id, mode=body.mode, title_hint=body.title)
    return {"id": conversation_id}


class ConversationPatch(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    pinned: bool | None = None
    character_id: int | None = None


@router.patch("/api/conversations/{conversation_id}")
async def patch_conversation(conversation_id: int, body: ConversationPatch, session=Depends(api_user)):
    values = body.model_dump(exclude_none=True)
    if not values:
        return {"ok": True}
    async with session_scope() as db:
        result = await db.execute(update(Conversation).where(Conversation.id == conversation_id).values(**values).returning(Conversation.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "conversation not found")
    return {"ok": True}


@router.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        streaming = (
            await db.execute(select(Message.job_id).where(Message.conversation_id == conversation_id, Message.status == "streaming"))
        ).scalars().all()
        result = await db.execute(delete(Conversation).where(Conversation.id == conversation_id).returning(Conversation.id))
        if result.scalar_one_or_none() is None:
            raise HTTPException(404, "conversation not found")
    for job_id in streaming:
        if job_id:
            await jobs_core.cancel(job_id)
    return {"ok": True}


@router.get("/api/conversations/{conversation_id}/messages")
async def messages(
    conversation_id: int,
    before: int | None = None,
    limit: int = Query(80, ge=1, le=300),
    session=Depends(api_user),
):
    async with session_scope() as db:
        row = (
            await db.execute(
                select(Conversation, Character)
                .outerjoin(Character, Character.id == Conversation.character_id)
                .where(Conversation.id == conversation_id)
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "conversation not found")
        conversation, character = row
    items = await chat_service.history(conversation_id, limit=limit, before_id=before)
    action_ids = [aid for m in items for aid in (m.meta or {}).get("actions", [])]
    actions: dict[str, dict] = {}
    if action_ids:
        async with session_scope() as db:
            for action in (await db.execute(select(Action).where(Action.id.in_(action_ids)))).scalars():
                actions[action.id] = actions_service.serialize(action)
    return {
        "conversation": {
            "id": conversation.id,
            "title": conversation.title,
            "mode": conversation.mode,
            "pinned": conversation.pinned,
            "character": {
                "id": character.id,
                "name": character.name,
                "photo": f"/api/characters/{character.id}/photo" if character.photo_file else None,
                "accent": character.accent,
            } if character else None,
        },
        "messages": [chat_service.serialize_message(m) for m in items],
        "actions": actions,
    }


class SendIn(BaseModel):
    text: str = Field(default="", max_length=20000)
    conversation_id: int | None = None
    character_id: int | None = None
    route: Literal["auto", "general", "code"] = "auto"
    provider: Literal["auto", "gemma", "qwen", "claude", "openai", "gemini"] = "auto"
    images: list[int] = Field(default_factory=list, max_length=12)  # file ids from POST /api/chat/images

    @model_validator(mode="after")
    def _something(self) -> "SendIn":
        if not self.text.strip() and not self.images:
            raise ValueError("write a message or attach a picture")
        return self


@router.post("/api/chat/send")
async def send(body: SendIn, session=Depends(api_user)):
    limit = await hit("chat-send", limit=40, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "Too many messages - give the models a moment.", headers={"Retry-After": str(limit.reset_in)})
    try:
        return await chat_service.send(
            body.text,
            conversation_id=body.conversation_id,
            character_id=body.character_id,
            route=None if body.route == "auto" else body.route,
            prefer=None if body.provider == "auto" else body.provider,
            images=body.images,
        )
    except chat_images.ImageRejected as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


# ----------------------------------------------------------------- pictures
UPLOAD_CHUNK = 1024 * 1024


@router.post("/api/chat/images")
async def upload_images(files: list[UploadFile] = File(...), session=Depends(api_user)):
    """Attach pictures: each one is malware-scanned, cleaned (metadata stripped) and stored in workspace/chat-images."""
    settings = get_settings()
    limit = await hit("chat-images", limit=60, window_s=60)
    if not limit.allowed:
        raise HTTPException(429, "Too many pictures at once - wait a moment.", headers={"Retry-After": str(limit.reset_in)})
    if len(files) > settings.chat_images_per_message:
        raise HTTPException(400, f"at most {settings.chat_images_per_message} pictures per message")
    staging = get_paths().tmp / "uploads"
    staging.mkdir(parents=True, exist_ok=True)
    cap = settings.chat_image_max_mb * 1024 * 1024
    results = []
    for upload in files:
        name = upload.filename or "picture"
        staged = staging / uuid.uuid4().hex
        size = 0
        too_big = False
        async with aiofiles.open(staged, "wb") as handle:
            while chunk := await upload.read(UPLOAD_CHUNK):
                size += len(chunk)
                if size > cap:
                    too_big = True
                    break
                await handle.write(chunk)
        await upload.close()
        try:
            if too_big:
                raise chat_images.ImageRejected(f"pictures can be at most {settings.chat_image_max_mb} MB", 413)
            results.append({"status": "stored", **await chat_images.store_chat_image(staged, name)})
        except chat_images.ImageRejected as exc:
            staged.unlink(missing_ok=True)
            results.append({"status": "rejected", "name": name, "message": str(exc), "code": exc.status})
    stored = sum(1 for r in results if r["status"] == "stored")
    return JSONResponse({"results": results, "stored": stored},
                        status_code=200 if stored == len(results) else 207 if stored else 422)


@router.get("/api/chat/images/{file_id}")
async def image(file_id: int, w: int | None = Query(default=None), session=Depends(api_user)):
    try:
        record = await get_record(file_id)
        if record.kind != "image":
            raise WorkspaceError("not a picture", 415)
        if w is not None:
            width = min(chat_images.THUMB_WIDTHS, key=lambda size: abs(size - w))
            data, mime = await chat_images.thumb_for(record, width)
        else:
            data, mime = await read_file(record), record.mime or "image/jpeg"
    except WorkspaceError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    except Exception as exc:  # a damaged picture: say so instead of a 500
        raise HTTPException(422, f"that picture could not be read ({type(exc).__name__})") from exc
    if not mime.startswith("image/") or mime == "image/svg+xml":
        mime = "application/octet-stream"
    return Response(data, media_type=mime, headers={"cache-control": "private, max-age=86400", "content-disposition": "inline"})


@router.get("/api/chat/vision")
async def vision(session=Depends(api_user)):
    """Which configured models can look at pictures right now (cached capability checks)."""
    from ..state import state

    models = await state().router.vision_status()
    return {"available": any(models.values()), "models": models, "max_images": get_settings().chat_images_per_message,
            "max_mb": get_settings().chat_image_max_mb}


@router.post("/api/chat/messages/{message_id}/regenerate")
async def regenerate(message_id: int, session=Depends(api_user)):
    try:
        return await chat_service.regenerate(message_id)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/api/chat/messages/{message_id}/stop")
async def stop(message_id: int, session=Depends(api_user)):
    async with session_scope() as db:
        message = await db.get(Message, message_id)
        if message is None or not message.job_id:
            raise HTTPException(404, "message not found")
        job_id = message.job_id
    await jobs_core.cancel(job_id)
    return {"ok": True}


# ------------------------------------------------------------------ export
EXPORT_TYPES = {
    "md": ("text/markdown; charset=utf-8", "md"),
    "txt": ("text/plain; charset=utf-8", "txt"),
    "json": ("application/json", "json"),
}
EXPORT_LIMIT = 20000
EXPORT_DISCLAIMER = "AI output may be inaccurate. Provided \"AS IS\", without warranty of any kind and without liability. Exported from NEURONYX."


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _stamp(value: datetime | None) -> str:
    moment = _utc(value)
    return moment.strftime("%Y-%m-%d %H:%M UTC") if moment else "-"


def export_filename(title: str, conversation_id: int, ext: str) -> str:
    """ASCII-only, header-safe file name: "plan-a-kyoto-trip-12.md"."""
    out: list[str] = []
    for ch in title.strip().lower():
        if ch.isascii() and ch.isalnum():
            out.append(ch)
        elif ch in " -_.":
            out.append("-")
    slug = "-".join(part for part in "".join(out).split("-") if part)[:60].strip("-") or "chat"
    return f"{slug}-{conversation_id}.{ext}"


def _speaker(message: Message, assistant_name: str) -> str:
    return {"user": "You", "assistant": assistant_name, "system": "System"}.get(message.role, message.role)


def _details(message: Message) -> list[str]:
    parts = [_stamp(message.created_at)]
    if message.role == "assistant":
        engine = " / ".join(part for part in (message.provider, message.model) if part)
        if engine:
            parts.append(engine)
        if message.route:
            parts.append(f"route {message.route}")
    if message.status and message.status != "done":
        parts.append(message.status)
    return parts


def _pictures(message: Message) -> list[dict]:
    return [p for p in ((message.meta or {}).get("images") or []) if isinstance(p, dict)]


def render_export(conversation: Conversation, character: Character | None, items: list[Message], fmt: str) -> str:
    assistant_name = character.name if character else "NYX"
    exported = datetime.now(UTC)
    if fmt == "json":
        payload = {
            "app": "NEURONYX",
            "exported_at": exported.isoformat(),
            "conversation": {
                "id": conversation.id,
                "title": conversation.title,
                "mode": conversation.mode,
                "pinned": conversation.pinned,
                "character": {"id": character.id, "name": character.name} if character else None,
                "created_at": _utc(conversation.created_at).isoformat() if conversation.created_at else None,
                "last_message_at": _utc(conversation.last_message_at).isoformat() if conversation.last_message_at else None,
            },
            "messages": [
                {
                    "id": m.id,
                    "role": m.role,
                    "speaker": _speaker(m, assistant_name),
                    "content": m.content or "",
                    "status": m.status,
                    "provider": m.provider,
                    "model": m.model,
                    "route": m.route,
                    "created_at": _utc(m.created_at).isoformat() if m.created_at else None,
                    "images": [{"name": p.get("name"), "workspace_path": p.get("rel_path")} for p in _pictures(m)],
                }
                for m in items
            ],
            "disclaimer": EXPORT_DISCLAIMER,
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    header = [f"session #{conversation.id}", f"mode: {conversation.mode}"]
    if character:
        header.append(f"character: {character.name}")
    if fmt == "md":
        lines = [f"# {conversation.title}", "", f"- exported: {_stamp(exported)}", f"- {' · '.join(header)}",
                 f"- messages: {len(items)}", "", "---", ""]
        for m in items:
            pictures = [f"![{p.get('name', 'picture')}]({p.get('rel_path', '')})" for p in _pictures(m)]
            body = (m.content or "").rstrip() or ("" if pictures else "_(empty)_")
            lines += [f"### {_speaker(m, assistant_name)} · {' · '.join(_details(m))}", "", *pictures, *([body] if body else []), ""]
        lines += ["---", "", f"_{EXPORT_DISCLAIMER}_", ""]
        return "\n".join(lines)
    title = conversation.title
    lines = [title, "=" * max(3, min(len(title), 80)), f"exported: {_stamp(exported)}", " | ".join(header),
             f"messages: {len(items)}", ""]
    for m in items:
        pictures = [f"[picture: workspace/{p.get('rel_path', '')}]" for p in _pictures(m)]
        body = (m.content or "").rstrip() or ("" if pictures else "(empty)")
        lines += [f"[{' | '.join(_details(m))}] {_speaker(m, assistant_name)}:", *pictures, *([body] if body else []), ""]
    lines += ["-" * 40, EXPORT_DISCLAIMER, ""]
    return "\n".join(lines)


@router.get("/api/conversations/{conversation_id}/export")
async def export_conversation(conversation_id: int, format: Literal["md", "txt", "json"] = "md", session=Depends(api_user)):  # noqa: A002 - query name
    """Download a whole conversation. Two queries however long it is: the conversation (+ character), then its messages."""
    async with session_scope() as db:
        row = (
            await db.execute(
                select(Conversation, Character)
                .outerjoin(Character, Character.id == Conversation.character_id)
                .where(Conversation.id == conversation_id)
            )
        ).one_or_none()
        if row is None:
            raise HTTPException(404, "conversation not found")
        conversation, character = row
        items = list(
            (
                await db.execute(
                    select(Message)
                    .options(load_only(Message.id, Message.role, Message.content, Message.status, Message.provider,
                                       Message.model, Message.route, Message.created_at, Message.meta))
                    .where(Message.conversation_id == conversation_id)
                    .order_by(Message.id)
                    .limit(EXPORT_LIMIT)
                )
            ).scalars()
        )
    media_type, ext = EXPORT_TYPES[format]
    body = render_export(conversation, character, items, format)
    name = export_filename(conversation.title or "chat", conversation.id, ext)
    return Response(body, media_type=media_type, headers={
        "content-disposition": f'attachment; filename="{name}"',
        "cache-control": "no-store",
    })
