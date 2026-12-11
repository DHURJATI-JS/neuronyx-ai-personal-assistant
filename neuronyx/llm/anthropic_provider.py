"""Claude fallback provider, via the official ``anthropic`` async SDK.

Defaults follow current API guidance for ``claude-opus-5-5``: adaptive thinking is
always on (so no ``thinking``/``temperature`` params are sent), depth is set with
``output_config.effort``, and the server-side refusal fallback is enabled with
``fallbacks="default"`` (beta ``server-side-fallback-2026-07-01``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import anthropic

from ..config import Settings
from .base import ChatMessage, Provider, ProviderError

FALLBACK_BETA = "server-side-fallback-2026-07-01"


def _blocks(message: ChatMessage) -> list[dict[str, Any]]:
    """Content blocks for one turn: pictures first (Claude reads them before the question), then the text."""
    blocks: list[dict[str, Any]] = [
        {"type": "image", "source": {"type": "base64", "media_type": image.mime, "data": image.b64()}} for image in message.images
    ]
    if message.content.strip():
        blocks.append({"type": "text", "text": message.content})
    return blocks


def to_claude_messages(messages: list[ChatMessage]) -> tuple[str, list[dict[str, Any]]]:
    """Split out the system prompt and merge consecutive same-role turns (API requires alternation).

    Plain-text turns stay strings; a turn with pictures becomes a list of image + text blocks."""
    system_parts = [m.content for m in messages if m.role == "system" and m.content.strip()]
    convo: list[dict[str, Any]] = []
    for message in messages:
        if message.role not in ("user", "assistant") or not (message.content.strip() or message.images):
            continue
        content: Any = _blocks(message) if message.images else message.content
        if convo and convo[-1]["role"] == message.role:
            previous = convo[-1]["content"]
            if isinstance(previous, str) and isinstance(content, str):
                convo[-1]["content"] = previous + "\n\n" + content
            else:
                as_list = previous if isinstance(previous, list) else [{"type": "text", "text": previous}]
                convo[-1]["content"] = as_list + (content if isinstance(content, list) else [{"type": "text", "text": content}])
        else:
            convo.append({"role": message.role, "content": content})
    if convo and convo[0]["role"] == "assistant":
        convo.insert(0, {"role": "user", "content": "(continuing our conversation)"})
    if not convo or convo[-1]["role"] != "user":
        convo.append({"role": "user", "content": "Please continue."})
    return "\n\n".join(system_parts), convo


class AnthropicProvider(Provider):
    name = "claude"
    label = "Claude"
    local = False
    vision = True

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.model = settings.anthropic_model
        self.context_tokens = settings.cloud_context_tokens
        self.max_output_tokens = settings.anthropic_max_tokens
        self._client: anthropic.AsyncAnthropic | None = None

    def configured(self) -> bool:
        return self.settings.provider_configured("claude")

    def client(self) -> anthropic.AsyncAnthropic:
        if self._client is None:
            key = self.settings.anthropic_api_key.get_secret_value()
            timeout = anthropic.Timeout(self.settings.llm_timeout_s, connect=self.settings.llm_connect_timeout_s)
            extra = {"base_url": self.settings.anthropic_base_url} if self.settings.anthropic_base_url else {}
            if key:
                self._client = anthropic.AsyncAnthropic(api_key=key, timeout=timeout, max_retries=1, **extra)
            else:  # resolves ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / an `ant auth login` profile
                self._client = anthropic.AsyncAnthropic(timeout=timeout, max_retries=1, **extra)
        return self._client

    async def stream(self, messages: list[ChatMessage], *, max_tokens: int, temperature: float | None) -> AsyncIterator[str]:
        system, convo = to_claude_messages(messages)
        params: dict = {
            "model": self.model,
            "max_tokens": max(max_tokens, self.settings.anthropic_max_tokens),
            "messages": convo,
            "output_config": {"effort": self.settings.anthropic_effort},
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
        }
        if system:
            params["system"] = system
        try:
            async with self.client().beta.messages.stream(**params) as stream:
                async for text in stream.text_stream:
                    if text:
                        yield text
                final = await stream.get_final_message()
            if final.stop_reason == "refusal":
                raise ProviderError(self.name, "the request was declined by the model's safety system", retryable=False)
        except ProviderError:
            raise
        except anthropic.AuthenticationError as exc:
            raise ProviderError(self.name, "invalid Anthropic credentials", retryable=False, status=401) from exc
        except anthropic.PermissionDeniedError as exc:
            raise ProviderError(self.name, "API key lacks permission", retryable=False, status=403) from exc
        except anthropic.NotFoundError as exc:
            raise ProviderError(self.name, f"model {self.model} not found", retryable=False, status=404) from exc
        except anthropic.RateLimitError as exc:
            raise ProviderError(self.name, "rate limited", retryable=True, status=429) from exc
        except anthropic.BadRequestError as exc:
            raise ProviderError(self.name, f"bad request: {exc.message}", retryable=False, status=400) from exc
        except anthropic.APIStatusError as exc:
            raise ProviderError(self.name, f"API error {exc.status_code}", retryable=exc.status_code >= 500, status=exc.status_code) from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError(self.name, "network error", retryable=True) from exc

    async def ping(self) -> bool:
        if not self.configured():
            return False
        try:
            await self.client().with_options(timeout=6.0, max_retries=0).models.retrieve(self.model)
            return True
        except anthropic.APIError:
            return False
