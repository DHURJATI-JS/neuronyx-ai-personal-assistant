"""OpenAI-compatible API (``/v1/models``, ``/v1/chat/completions``) secured by NEURONYX API keys.

Models:
  neuronyx-agent  - the companion: active character persona + long-term memory + smart routing;
                    the exchange is stored (mode "api") so it is searchable like any chat.
  neuronyx-auto   - smart gateway only: coding -> Qwen Coder, everything else -> Gemma, with fallbacks.
  gemma | qwen-coder | claude | openai | gemini - prefer that backend (still falls back if it is down).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from ..config import get_settings
from ..core.text import estimate_tokens
from ..db import session_scope
from ..core.scanner import scan_bytes
from ..core.sniff import sniff
from ..llm.base import AllProvidersFailed, ChatMessage, ImagePart
from ..llm.router import MODEL_ALIASES
from ..models import Conversation, Message
from ..security.auth import api_key_user
from ..services.chat import build_system_prompt, load_character
from ..state import state

router = APIRouter()

PUBLIC_MODELS = ["neuronyx-agent", "neuronyx-auto", "gemma", "qwen-coder", "claude", "openai", "gemini"]


def _error(status: int, message: str, kind: str = "invalid_request_error", code: str | None = None) -> JSONResponse:
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status_code=status)


@router.get("/v1/models")
async def models(identity: dict = Depends(api_key_user)):
    settings = get_settings()
    created = int(time.time())
    data = []
    for name in PUBLIC_MODELS:
        provider = MODEL_ALIASES.get(name)
        if provider and not settings.provider_configured(provider):
            continue
        data.append({"id": name, "object": "model", "created": created, "owned_by": "neuronyx"})
    return {"object": "list", "data": data}


class InMessage(BaseModel):
    role: str = Field(max_length=20)
    content: Any = ""
    name: str | None = None


class CompletionIn(BaseModel):
    model: str = Field(default="neuronyx-auto", max_length=80)
    messages: list[InMessage] = Field(min_length=1, max_length=400)
    stream: bool = False
    max_tokens: int | None = Field(default=None, ge=1, le=64000)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=64000)
    temperature: float | None = Field(default=None, ge=0, le=2)
    user: str | None = None


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # [{"type": "text", "text": "..."}, ...]
        parts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                parts.append(str(part.get("text", "")))
        return "\n".join(parts)
    return "" if content is None else str(content)


class BadImage(ValueError):
    pass


def _image_urls(content: Any) -> list[str]:
    urls: list[str] = []
    if isinstance(content, list):
        for part in content:
            if not isinstance(part, dict) or part.get("type") not in ("image_url", "input_image"):
                continue
            value = part.get("image_url")
            urls.append(str(value.get("url", "")) if isinstance(value, dict) else str(value or ""))
    return urls


async def _image(url: str) -> ImagePart:
    """data: URLs only - the server never fetches remote pictures (privacy, SSRF). Scanned, then re-encoded."""
    from ..services import chat_images

    settings = get_settings()
    if not url.startswith("data:"):
        raise BadImage("remote image URLs are not fetched - send the picture inline as a data: URL (base64)")
    header, sep, payload = url.partition(",")
    if not sep or ";base64" not in header:
        raise BadImage("image data URLs must be base64 encoded")
    if len(payload) > settings.chat_image_max_mb * 1024 * 1024 * 4 // 3 + 16:
        raise BadImage(f"pictures can be at most {settings.chat_image_max_mb} MB")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BadImage("the picture is not valid base64") from exc
    if sniff(data[:64 * 1024]).kind not in chat_images.ACCEPTED:
        raise BadImage("only PNG, JPEG, WebP, GIF or BMP pictures are accepted")
    if (await scan_bytes(data, "api-picture")).verdict != "clean":
        raise BadImage("the picture was refused by the malware scanner")
    try:
        prepared = await asyncio.to_thread(chat_images.for_model, data, settings.chat_image_model_px)
    except Exception as exc:
        raise BadImage(f"the picture could not be read ({type(exc).__name__})") from exc
    return ImagePart("image/jpeg", prepared, "api-picture")


async def _log_exchange(identity: dict, user_text: str, reply: str, provider: str, model: str, route: str) -> None:
    title = f"API · {identity['name']}"
    now = datetime.now(UTC)
    async with session_scope() as db:
        from sqlalchemy import select

        conversation = (
            await db.execute(select(Conversation).where(Conversation.mode == "api", Conversation.title == title).limit(1))
        ).scalar_one_or_none()
        if conversation is None:
            conversation = Conversation(title=title, mode="api")
            db.add(conversation)
            await db.flush()
        conversation.last_message_at = now
        db.add_all([
            Message(conversation_id=conversation.id, role="user", content=user_text[:20000], status="done", meta={"api_key": identity["prefix"]}),
            Message(conversation_id=conversation.id, role="assistant", content=reply, status="done", provider=provider, model=model, route=route),
        ])


@router.post("/v1/chat/completions")
async def chat_completions(body: CompletionIn, identity: dict = Depends(api_key_user)):
    requested = body.model.strip().lower()
    if requested not in MODEL_ALIASES:
        return _error(404, f"The model '{body.model}' does not exist. Try one of: {', '.join(PUBLIC_MODELS)}", code="model_not_found")
    prefer = MODEL_ALIASES[requested]
    messages: list[ChatMessage] = []
    pictures = 0
    for item in body.messages:
        role = item.role if item.role in ("system", "user", "assistant") else "user"
        text = _text(item.content)
        urls = _image_urls(item.content) if role == "user" else []
        pictures += len(urls)
        if pictures > get_settings().chat_images_per_message:
            return _error(400, f"at most {get_settings().chat_images_per_message} pictures per request")
        try:
            images = tuple([await _image(url) for url in urls])
        except BadImage as exc:
            return _error(400, str(exc), code="invalid_image")
        if text.strip() or images:
            messages.append(ChatMessage(role, text, images))
    if not any(m.role == "user" for m in messages):
        return _error(400, "messages must contain at least one user message")
    if sum(len(m.content) for m in messages) > 400_000:
        return _error(400, "messages are too long")

    router_ = state().router
    route = await router_.classify(messages)
    agent = requested == "neuronyx-agent"
    if agent:
        character = await load_character(None)
        last_user = next(m.content for m in reversed(messages) if m.role == "user")
        system = await build_system_prompt(character, mode="chat", query=last_user, conversation_id=None, route=route)
        messages = [ChatMessage("system", system)] + [m for m in messages if m.role != "system"]
    max_tokens = body.max_completion_tokens or body.max_tokens
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    events = router_.stream(messages, route=route, prefer=prefer, max_tokens=max_tokens,
                            temperature=body.temperature if body.temperature is not None else 0.7)

    # Pull events until a provider actually produced output (or everything failed), so the response
    # headers name the real backend after any fallback and a total outage can still be a proper 503.
    buffered: list[Any] = []
    provider_info: dict[str, Any] = {}
    try:
        async for event in events:
            if event.type == "provider":
                provider_info = event.data
            buffered.append(event)
            if event.type in ("delta", "done"):
                break
    except AllProvidersFailed as exc:
        await events.aclose()
        return _error(503, str(exc), kind="server_error", code="all_backends_unavailable")
    headers = {
        "x-neuronyx-provider": str(provider_info.get("provider", "")),
        "x-neuronyx-route": route,
        "x-neuronyx-model": str(provider_info.get("model", "")),
    }

    if not body.stream:
        parts: list[str] = [event.data for event in buffered if event.type == "delta"]
        info = dict(provider_info)
        try:
            async with contextlib.aclosing(events) as rest:
                async for event in rest:
                    if event.type == "delta":
                        parts.append(event.data)
                    elif event.type in ("provider", "done"):
                        info.update(event.data)
        except AllProvidersFailed as exc:
            return _error(503, str(exc), kind="server_error", code="all_backends_unavailable")
        text = "".join(parts)
        headers["x-neuronyx-provider"] = str(info.get("provider", ""))
        if agent:
            await _log_exchange(identity, messages[-1].content, text, info.get("provider", ""), info.get("model", ""), route)
        prompt_tokens = sum(estimate_tokens(m.content) for m in messages)
        completion_tokens = estimate_tokens(text)
        return JSONResponse(
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": requested,
                "system_fingerprint": f"nyx-{info.get('provider', 'unknown')}",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens, "total_tokens": prompt_tokens + completion_tokens},
            },
            headers=headers,
        )

    def chunk(delta: dict, finish: str | None = None) -> str:
        payload = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": requested,
            "system_fingerprint": f"nyx-{provider_info.get('provider', 'unknown')}",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return "data: " + json.dumps(payload, separators=(",", ":")) + "\n\n"

    async def stream():
        parts: list[str] = []
        info = dict(provider_info)
        yield chunk({"role": "assistant", "content": ""})
        for event in buffered:
            if event.type == "delta":
                parts.append(event.data)
                yield chunk({"content": event.data})
        try:
            async with contextlib.aclosing(events) as rest:
                async for event in rest:
                    if event.type == "delta":
                        parts.append(event.data)
                        yield chunk({"content": event.data})
                    elif event.type in ("provider", "done"):
                        info.update(event.data)
        except AllProvidersFailed as exc:
            yield "data: " + json.dumps({"error": {"message": str(exc), "type": "server_error"}}) + "\n\n"
        yield chunk({}, "stop")
        yield "data: [DONE]\n\n"
        if agent:
            await _log_exchange(identity, messages[-1].content, "".join(parts), info.get("provider", ""), info.get("model", ""), route)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={**headers, "cache-control": "no-store"})
