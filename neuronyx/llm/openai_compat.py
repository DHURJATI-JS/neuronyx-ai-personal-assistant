"""OpenAI-compatible chat provider (LAN gateway/Gemma, llama.cpp Qwen Coder, OpenAI, Gemini)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx

from .base import ChatMessage, Provider, ProviderError


class OpenAICompatProvider(Provider):
    def __init__(
        self,
        *,
        name: str,
        label: str,
        base_url: str,
        api_key: str,
        model: str,
        context_tokens: int,
        max_output_tokens: int,
        local: bool,
        http: httpx.AsyncClient,
        timeout_s: float,
        connect_timeout_s: float,
        token_param: str = "max_tokens",
        send_temperature: bool = True,
        require_key: bool = False,
        vision: bool | None = None,
    ) -> None:
        self.name = name
        self.label = label
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.context_tokens = context_tokens
        self.max_output_tokens = max_output_tokens
        self.local = local
        self.http = http
        self.timeout = httpx.Timeout(timeout_s, connect=connect_timeout_s)
        self.token_param = token_param
        self.send_temperature = send_temperature
        self.require_key = require_key
        self.vision = vision

    def configured(self) -> bool:
        if not self.base_url:
            return False
        return bool(self.api_key) or not self.require_key

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    async def stream(self, messages: list[ChatMessage], *, max_tokens: int, temperature: float | None) -> AsyncIterator[str]:
        body: dict = {
            "model": self.model,
            "messages": [m.as_dict() for m in messages],
            "stream": True,
            self.token_param: max_tokens,
        }
        if temperature is not None and self.send_temperature:
            body["temperature"] = temperature
        url = f"{self.base_url}/chat/completions"
        try:
            async with self.http.stream("POST", url, json=body, headers=self._headers(), timeout=self.timeout) as resp:
                if resp.status_code >= 400:
                    detail = (await resp.aread())[:400].decode("utf-8", "replace")
                    raise ProviderError(
                        self.name,
                        f"HTTP {resp.status_code}: {detail}",
                        retryable=resp.status_code >= 500 or resp.status_code in (408, 429),
                        status=resp.status_code,
                    )
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(chunk, dict) and chunk.get("error"):
                        raise ProviderError(self.name, str(chunk["error"])[:300], retryable=True)
                    for choice in chunk.get("choices") or []:
                        content = (choice.get("delta") or {}).get("content")
                        if content:
                            yield content
        except ProviderError:
            raise
        except httpx.TimeoutException as exc:
            raise ProviderError(self.name, f"timeout ({type(exc).__name__})", retryable=True) from exc
        except (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError) as exc:
            raise ProviderError(self.name, f"connection failed ({type(exc).__name__})", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"HTTP error ({type(exc).__name__})", retryable=True) from exc

    async def detect_vision(self) -> bool | None:
        """Ask the server whether our model takes pictures (llama.cpp / gateways list capabilities or input
        modalities in /models). None = could not tell (then we simply try)."""
        if not self.configured():
            return None
        try:
            resp = await self.http.get(f"{self.base_url}/models", headers=self._headers(), timeout=httpx.Timeout(4.0, connect=2.0))
            data = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        entries = [e for e in list(data.get("data") or []) + list(data.get("models") or []) if isinstance(e, dict)]
        named = [e for e in entries if self.model in {e.get("id"), e.get("name"), e.get("model"), *(e.get("aliases") or [])}]
        # llama.cpp lists its single model under the file name, whatever name we ask for: then judge what it lists
        for entry in named or entries:
            arch = entry.get("architecture") if isinstance(entry.get("architecture"), dict) else {}
            modalities = [str(m).lower() for m in (arch.get("input_modalities") or entry.get("modalities") or [])]
            capabilities = [str(c).lower() for c in (entry.get("capabilities") or [])]
            if "image" in modalities or "vision" in capabilities or "multimodal" in capabilities:
                return True
        return False if (named or entries) else None

    async def ping(self) -> bool:
        if not self.configured():
            return False
        try:
            resp = await self.http.get(f"{self.base_url}/models", headers=self._headers(), timeout=httpx.Timeout(4.0, connect=2.0))
        except httpx.HTTPError:
            return False
        return resp.status_code == 200
