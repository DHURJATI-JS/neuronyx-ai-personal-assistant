"""The smart gateway: classify -> pick a chain -> stream with automatic fallback.

General chain (default): gemma -> claude -> openai -> gemini
Coding chain  (default): qwen  -> gemma  -> claude -> openai -> gemini
Vision chain  (default): gemma -> claude -> openai -> gemini   (messages with pictures; only models that can see)

* Providers without credentials are skipped.
* A provider that fails with a connection/5xx/timeout error trips a circuit
  breaker in Redis (exponential cool-down), so the next request skips it fast.
* If a provider fails *before* producing output, the next one is tried. If it
  fails mid-answer, the partial answer is kept and the caller is told.
* Local backends have few parallel slots (llama.cpp ``-np``), so each provider
  has its own semaphore - parallel jobs queue instead of overloading the GPU.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx

from ..config import Settings
from ..core.text import estimate_tokens, extract_json_block, truncate_chars
from ..redisx import get_redis, key
from .anthropic_provider import AnthropicProvider
from .base import AllProvidersFailed, ChatMessage, Completion, Provider, ProviderError, RouterEvent
from .classify import ROUTER_SYSTEM, cache_key, classify_text
from .openai_compat import OpenAICompatProvider

log = logging.getLogger("neuronyx.router")

MODEL_ALIASES = {
    "neuronyx-auto": None,
    "neuronyx-agent": None,
    "auto": None,
    "gemma": "gemma",
    "qwen": "qwen",
    "qwen-coder": "qwen",
    "claude": "claude",
    "openai": "openai",
    "gpt": "openai",
    "gemini": "gemini",
}


IMAGE_TOKENS = 300  # rough prompt cost of one picture (Gemma 3: 256 soft tokens)
PICTURE_WORDS = ("image", "mmproj", "multimodal", "vision", "picture")


def _refused_pictures(message: str) -> bool:
    low = message.lower()
    return any(word in low for word in PICTURE_WORDS)


class Router:
    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self.settings = settings
        timeout, connect = settings.llm_timeout_s, settings.llm_connect_timeout_s
        self.providers: dict[str, Provider] = {
            "gemma": OpenAICompatProvider(
                name="gemma", label="Gemma (LAN gateway)", base_url=settings.gateway_base_url,
                api_key=settings.gateway_api_key.get_secret_value(), model=settings.gateway_model,
                context_tokens=settings.gateway_context_tokens, max_output_tokens=settings.gateway_max_output_tokens,
                local=True, http=http, timeout_s=timeout, connect_timeout_s=connect,
            ),
            "qwen": OpenAICompatProvider(
                name="qwen", label="Qwen3 Coder (local)", base_url=settings.qwen_base_url,
                api_key=settings.qwen_api_key.get_secret_value(), model=settings.qwen_model,
                context_tokens=settings.qwen_context_tokens, max_output_tokens=settings.qwen_max_output_tokens,
                local=True, http=http, timeout_s=timeout, connect_timeout_s=connect,
            ),
            "claude": AnthropicProvider(settings),
            "openai": OpenAICompatProvider(
                name="openai", label="OpenAI", base_url=settings.openai_base_url,
                api_key=settings.openai_api_key.get_secret_value(), model=settings.openai_model,
                context_tokens=settings.cloud_context_tokens, max_output_tokens=settings.cloud_max_output_tokens,
                local=False, http=http, timeout_s=timeout, connect_timeout_s=connect,
                token_param="max_completion_tokens", send_temperature=False, require_key=True, vision=True,
            ),
            "gemini": OpenAICompatProvider(
                name="gemini", label="Gemini", base_url=settings.gemini_base_url,
                api_key=settings.gemini_api_key.get_secret_value(), model=settings.gemini_model,
                context_tokens=settings.cloud_context_tokens, max_output_tokens=settings.cloud_max_output_tokens,
                local=False, http=http, timeout_s=timeout, connect_timeout_s=connect, require_key=True, vision=True,
            ),
        }
        self._vision: dict[str, tuple[bool | None, float]] = {}
        slots = {"gemma": settings.llm_max_concurrency, "qwen": 1}
        self._sems = {name: asyncio.Semaphore(slots.get(name, 8)) for name in self.providers}

    # ------------------------------------------------------------ circuit breaker
    async def is_open(self, name: str) -> bool:
        return bool(await get_redis().exists(key("cb", name)))

    async def trip(self, name: str, reason: str) -> None:
        redis = get_redis()
        failures = await redis.incr(key("cbfail", name))
        await redis.expire(key("cbfail", name), 600)
        cooldown = min(300, self.settings.circuit_cooldown_s * (2 ** min(4, failures - 1)))
        await redis.set(key("cb", name), reason[:200].encode(), ex=int(cooldown))
        log.warning("circuit open for %s (%ss): %s", name, cooldown, reason)

    async def reset(self, name: str) -> None:
        await get_redis().delete(key("cb", name), key("cbfail", name))

    # ------------------------------------------------------------------ routing
    def chain_for(self, route: str, prefer: str | None = None) -> list[str]:
        if route == "vision":
            chain = list(self.settings.vision_chain)
        else:
            chain = list(self.settings.coding_chain if route == "code" else self.settings.general_chain)
        if prefer and prefer in self.providers:
            chain = [prefer] + [name for name in chain if name != prefer]
        return chain

    async def can_see(self, name: str) -> bool:
        """Does this provider accept pictures? Fixed for the cloud APIs; asked (and cached 10 min) for local
        servers. Unknown counts as yes: the request is tried and a refusal demotes the provider."""
        provider = self.providers.get(name)
        if provider is None:
            return False
        if provider.vision is not None:
            return provider.vision
        cached = self._vision.get(name)
        if cached and cached[1] > time.monotonic():
            return cached[0] is not False
        detect = getattr(provider, "detect_vision", None)
        verdict = await detect() if detect else None
        self._vision[name] = (verdict, time.monotonic() + (600 if verdict is not None else 30))
        return verdict is not False

    def _mark_blind(self, name: str) -> None:
        self._vision[name] = (False, time.monotonic() + 600)

    async def vision_status(self) -> dict[str, bool]:
        names = [n for n in self.settings.vision_chain if n in self.providers and self.providers[n].configured()]
        return {name: await self.can_see(name) for name in names}

    async def classify(self, messages: list[ChatMessage]) -> str:
        if any(m.images for m in messages):
            return "vision"
        users = [m.content for m in messages if m.role == "user"]
        if not users:
            return "general"
        text = users[-1] if len(users) == 1 else users[-2][-600:] + "\n" + users[-1]
        verdict = classify_text(text)
        if verdict.confident or not self.settings.router_llm_classifier:
            return verdict.route
        cache = key("route", cache_key(text))
        redis = get_redis()
        cached = await redis.get(cache)
        if cached:
            return cached.decode()
        provider = self.providers["gemma"]
        if not provider.configured() or await self.is_open("gemma"):
            return verdict.route
        answer = ""
        try:
            async with asyncio.timeout(12):
                async with self._sems["gemma"]:
                    async for chunk in provider.stream(
                        [ChatMessage("system", ROUTER_SYSTEM), ChatMessage("user", truncate_chars(text, 1500))],
                        max_tokens=4, temperature=0.0,
                    ):
                        answer += chunk
        except (ProviderError, TimeoutError):
            return verdict.route
        route = "code" if "code" in answer.strip().lower() else "general"
        await redis.set(cache, route.encode(), ex=86400)
        return route

    @staticmethod
    def fit(messages: list[ChatMessage], context_tokens: int, max_output: int) -> list[ChatMessage]:
        """Keep system prompt + newest turns that fit the provider's context window."""
        budget = max(512, context_tokens - max_output - 192)
        systems = [m for m in messages if m.role == "system"]
        turns = [m for m in messages if m.role != "system"]
        system_text = "\n\n".join(m.content for m in systems)
        if estimate_tokens(system_text) > budget // 2:
            system_text = truncate_chars(system_text, int(budget // 2 * 3.6))
        remaining = budget - estimate_tokens(system_text)
        kept: list[ChatMessage] = []
        for message in reversed(turns):
            cost = estimate_tokens(message.content) + 4 + IMAGE_TOKENS * len(message.images)
            if cost > remaining:
                if not kept:  # always keep (a trimmed copy of) the latest message, with its pictures
                    room = max(200, remaining - IMAGE_TOKENS * len(message.images))
                    kept.append(ChatMessage(message.role, truncate_chars(message.content, int(room * 3.6)), message.images))
                break
            kept.append(message)
            remaining -= cost
        kept.reverse()
        result = [ChatMessage("system", system_text)] if system_text else []
        return result + kept

    async def stream(
        self,
        messages: list[ChatMessage],
        *,
        route: str | None = None,
        prefer: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = 0.7,
        only: list[str] | None = None,
    ) -> AsyncIterator[RouterEvent]:
        route = route or await self.classify(messages)
        pictures = any(m.images for m in messages)
        if pictures and not only:
            route = "vision"
        chain = only or self.chain_for(route, prefer)
        errors: list[tuple[str, str]] = []
        for name in chain:
            provider = self.providers.get(name)
            if provider is None or not provider.configured():
                continue
            if pictures and not await self.can_see(name):
                errors.append((name, "this model cannot see pictures"))
                continue
            if await self.is_open(name):
                errors.append((name, "temporarily skipped after recent failures"))
                continue
            produced = False
            out_tokens = min(max_tokens or provider.max_output_tokens, provider.max_output_tokens)
            fitted = self.fit(messages, provider.context_tokens, out_tokens)
            try:
                async with self._sems[name]:
                    yield RouterEvent("provider", {"provider": name, "label": provider.label, "model": provider.model, "route": route})
                    async for chunk in provider.stream(fitted, max_tokens=out_tokens, temperature=temperature):
                        produced = True
                        yield RouterEvent("delta", chunk)
            except ProviderError as exc:
                errors.append((name, str(exc)))
                if pictures and not produced and exc.status in (400, 415, 422, 500, 501) and _refused_pictures(str(exc)):
                    self._mark_blind(name)  # e.g. llama.cpp without --mmproj: try the next model that can see
                elif exc.retryable:
                    await self.trip(name, str(exc))
                if produced:
                    yield RouterEvent("interrupted", {"provider": name, "reason": str(exc)})
                    return
                yield RouterEvent("fallback", {"from": name, "reason": str(exc)})
                continue
            await self.reset(name)
            yield RouterEvent("done", {"provider": name, "model": provider.model, "route": route})
            return
        raise AllProvidersFailed(errors)

    async def complete(self, messages: list[ChatMessage], **kwargs: Any) -> Completion:
        parts: list[str] = []
        info: dict[str, Any] = {}
        fallbacks: list[dict[str, str]] = []
        async with contextlib.aclosing(self.stream(messages, **kwargs)) as events:
            async for event in events:
                if event.type == "delta":
                    parts.append(event.data)
                elif event.type in ("provider", "done"):
                    info.update(event.data)
                elif event.type == "fallback":
                    fallbacks.append(event.data)
        return Completion(
            text="".join(parts).strip(),
            provider=info.get("provider", ""),
            model=info.get("model", ""),
            route=info.get("route", ""),
            fallbacks=fallbacks,
        )

    async def complete_json(self, messages: list[ChatMessage], **kwargs: Any) -> tuple[Any, Completion]:
        """Ask for JSON; tolerate prose/fences around it; one repair attempt."""
        kwargs.setdefault("temperature", 0.3)
        completion = await self.complete(messages, **kwargs)
        for attempt in range(2):
            block = extract_json_block(completion.text)
            if block is not None:
                try:
                    return json.loads(block), completion
                except ValueError:
                    pass
            if attempt == 0:
                repair = messages + [
                    ChatMessage("assistant", completion.text[:4000]),
                    ChatMessage("user", "That was not valid JSON. Reply again with ONLY the corrected JSON value, no prose, no code fences."),
                ]
                completion = await self.complete(repair, **kwargs)
        raise ValueError("model did not return valid JSON")

    async def status(self) -> list[dict[str, Any]]:
        async def one(name: str, provider: Provider) -> dict[str, Any]:
            info = provider.describe()
            info["circuit_open"] = await self.is_open(name)
            info["online"] = await provider.ping() if provider.configured() else False
            return info

        return list(await asyncio.gather(*(one(n, p) for n, p in self.providers.items())))
