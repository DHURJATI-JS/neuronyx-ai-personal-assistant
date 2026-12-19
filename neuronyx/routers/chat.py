"""Chat pages and APIs."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Literal

import aiofiles
from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import load_only

from ..core import jobs as jobs_core
from ..core.paging import DEFAULT_PAGE, PageCursor, PageLimit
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
async def conversations(
    mode: str | None = Query(None, max_length=16),
    q: str = Query("", max_length=200),
    limit: PageLimit = DEFAULT_PAGE,
    cursor: PageCursor = None,
    session=Depends(api_user),
):
    page = await chat_service.list_conversations(limit, mode, query=q, cursor=cursor)
    return {"conversations": page.items, "next_cursor": page.next_cursor}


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


def _action_chip(action: Action) -> dict[str, Any]:
    """What the button under a message shows. The proposal itself (a whole document, a mail) is read when it is opened:
    GET /api/actions/{id}."""
    spec = actions_service.REGISTRY.get(action.kind)
    return {
        "id": action.id,
        "kind": action.kind,
        "status": action.status,
        "title": action.title,
        "job_id": action.job_id,
        "label": spec.label if spec else action.kind,
        "icon": spec.icon if spec else "sparkling",
        "app": spec.app if spec else "",
    }


@router.get("/api/conversations/{conversation_id}/messages")
async def messages(
    conversation_id: int,
    before: int | None = None,
    limit: PageLimit = DEFAULT_PAGE,
    cursor: PageCursor = None,
    session=Depends(api_user),
):
    """The newest messages, oldest of them first; ``next_cursor`` loads the ones before them."""
    actions: dict[str, dict] = {}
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
        page = await chat_service.message_page(db, conversation_id, limit=limit, cursor=cursor, before_id=before)
        action_ids = [aid for m in page.items for aid in (m.meta or {}).get("actions", [])]
        if action_ids:
            chips = select(Action).options(load_only(Action.kind, Action.status, Action.title, Action.job_id))
            for action in (await db.execute(chips.where(Action.id.in_(action_ids)))).scalars():
                actions[action.id] = _action_chip(action)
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
        "messages": [chat_service.serialize_message(m) for m in page.items],
        "next_cursor": page.next_cursor,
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
EXPORT_BATCH = 200  # messages per query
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


def _export_head(conversation: Conversation, character: Character | None, total: int, fmt: str) -> str:
    exported = datetime.now(UTC)
    if fmt == "json":
        head = {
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
        }
        return json.dumps(head, ensure_ascii=False, indent=2).removesuffix("\n}") + ',\n  "messages": ['  # _export_tail closes it
    facts = [f"session #{conversation.id}", f"mode: {conversation.mode}"]
    if character:
        facts.append(f"character: {character.name}")
    title = conversation.title
    if fmt == "md":
        lines = [f"# {title}", "", f"- exported: {_stamp(exported)}", f"- {' · '.join(facts)}", f"- messages: {total}", "", "---", ""]
    else:
        lines = [title, "=" * max(3, min(len(title), 80)), f"exported: {_stamp(exported)}", " | ".join(facts), f"messages: {total}", ""]
    return "\n".join(lines) + "\n"


def _export_message(m: Message, speaker: str, fmt: str) -> str:
    if fmt == "json":
        item = {
            "id": m.id,
            "role": m.role,
            "speaker": speaker,
            "content": m.content or "",
            "status": m.status,
            "provider": m.provider,
            "model": m.model,
            "route": m.route,
            "created_at": _utc(m.created_at).isoformat() if m.created_at else None,
            "images": [{"name": p.get("name"), "workspace_path": p.get("rel_path")} for p in _pictures(m)],
        }
        return "\n" + json.dumps(item, ensure_ascii=False, indent=2)
    if fmt == "md":
        pictures = [f"![{p.get('name', 'picture')}]({p.get('rel_path', '')})" for p in _pictures(m)]
        lines = [f"### {speaker} · {' · '.join(_details(m))}", ""]
    else:
        pictures = [f"[picture: workspace/{p.get('rel_path', '')}]" for p in _pictures(m)]
        lines = [f"[{' | '.join(_details(m))}] {speaker}:"]
    body = (m.content or "").rstrip() or ("" if pictures else "_(empty)_" if fmt == "md" else "(empty)")
    return "\n".join([*lines, *pictures, *([body] if body else []), ""]) + "\n"


def _export_tail(fmt: str) -> str:
    if fmt == "json":
        return f'\n  ],\n  "disclaimer": {json.dumps(EXPORT_DISCLAIMER, ensure_ascii=False)}\n}}\n'
    return f"---\n\n_{EXPORT_DISCLAIMER}_\n" if fmt == "md" else f"{'-' * 40}\n{EXPORT_DISCLAIMER}\n"


async def _all_messages(conversation_id: int, last_id: int) -> AsyncIterator[list[Message]]:
    """Every message up to ``last_id``, oldest first. Each batch is a short query of its own, so a slow download
    neither holds a database connection nor the whole conversation in memory."""
    after = 0
    while after < last_id:
        async with session_scope() as db:
            batch = list(
                (
                    await db.execute(
                        select(Message)
                        .options(load_only(Message.id, Message.role, Message.content, Message.status, Message.provider,
                                           Message.model, Message.route, Message.created_at, Message.meta))
                        .where(Message.conversation_id == conversation_id, Message.id > after, Message.id <= last_id)
                        .order_by(Message.id)
                        .limit(EXPORT_BATCH)
                    )
                ).scalars()
            )
        if not batch:
            return
        yield batch
        after = batch[-1].id


@router.get("/api/conversations/{conversation_id}/export")
async def export_conversation(conversation_id: int, format: Literal["md", "txt", "json"] = "md", session=Depends(api_user)):  # noqa: A002 - query name
    """Download a whole conversation, however long: it is read and sent in batches. Messages written meanwhile are left out."""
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
        total, last_id = (
            await db.execute(select(func.count(Message.id), func.max(Message.id)).where(Message.conversation_id == conversation_id))
        ).one()
    assistant_name = character.name if character else "NYX"

    async def content() -> AsyncIterator[str]:
        yield _export_head(conversation, character, total, format)
        comma = ""
        async for batch in _all_messages(conversation_id, last_id or 0):
            parts = [_export_message(m, _speaker(m, assistant_name), format) for m in batch]
            if format == "json":
                yield comma + ",".join(parts).replace("\n", "\n    ")  # line breaks inside a JSON string are escaped: this only indents
                comma = ","
            else:
                yield "".join(parts)
        yield _export_tail(format)

    media_type, ext = EXPORT_TYPES[format]
    name = export_filename(conversation.title or "chat", conversation.id, ext)
    return StreamingResponse(content(), media_type=media_type, headers={
        "content-disposition": f'attachment; filename="{name}"',
        "cache-control": "no-store",
    })
