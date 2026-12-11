"""Shared LLM types."""

from __future__ import annotations

import base64
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class ImagePart:
    """A picture for a vision model, already cleaned and downscaled (see services/chat_images)."""

    mime: str  # image/jpeg | image/png | image/webp | image/gif
    data: bytes
    name: str = ""

    def b64(self) -> str:
        return base64.b64encode(self.data).decode("ascii")

    def data_url(self) -> str:
        return f"data:{self.mime};base64,{self.b64()}"


@dataclass(slots=True)
class ChatMessage:
    role: str  # system | user | assistant
    content: str
    images: tuple[ImagePart, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        if not self.images:
            return {"role": self.role, "content": self.content}
        # OpenAI-style multimodal content: pictures first, then the question about them
        parts: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": image.data_url()}} for image in self.images]
        if self.content:
            parts.append({"type": "text", "text": self.content})
        return {"role": self.role, "content": parts}


class ProviderError(Exception):
    def __init__(self, provider: str, message: str, *, retryable: bool = True, status: int | None = None) -> None:
        super().__init__(f"{provider}: {message}")
        self.provider = provider
        self.retryable = retryable
        self.status = status


class AllProvidersFailed(Exception):
    def __init__(self, errors: list[tuple[str, str]]) -> None:
        detail = "; ".join(f"{name}: {reason}" for name, reason in errors) or "no provider configured"
        super().__init__(f"every model in the chain failed ({detail})")
        self.errors = errors


@dataclass(slots=True)
class RouterEvent:
    type: str  # provider | delta | fallback | done
    data: Any = None


@dataclass(slots=True)
class Completion:
    text: str
    provider: str
    model: str
    route: str
    fallbacks: list[dict[str, str]] = field(default_factory=list)


class Provider(ABC):
    name: str
    label: str
    model: str
    local: bool
    context_tokens: int
    max_output_tokens: int
    vision: bool | None = None  # True / False when known; None = ask the server (see Router.can_see)

    @abstractmethod
    def configured(self) -> bool: ...

    @abstractmethod
    def stream(self, messages: list[ChatMessage], *, max_tokens: int, temperature: float | None) -> AsyncIterator[str]: ...

    @abstractmethod
    async def ping(self) -> bool: ...

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "model": self.model,
            "local": self.local,
            "configured": self.configured(),
            "context_tokens": self.context_tokens,
        }
