"""EmbeddingGemma client (OpenAI-compatible ``/v1/embeddings``, e.g. llama.cpp ``--embedding``).

EmbeddingGemma expects task prompts: queries are prefixed with
``task: search result | query:`` and documents with ``title: none | text:``.
Vectors are L2-normalised so pgvector cosine distance == 1 - dot product.
Query embeddings are cached in Redis.
"""

from __future__ import annotations

import array
import hashlib
import math

import httpx

from ..config import Settings
from ..core.text import truncate_chars
from ..redisx import get_redis, key


class EmbeddingUnavailable(RuntimeError):
    pass


def _normalize(vector: list[float], dim: int) -> list[float]:
    if len(vector) < dim:
        raise EmbeddingUnavailable(f"embedding has {len(vector)} dims, expected {dim}")
    vector = vector[:dim]  # Matryoshka truncation is valid for EmbeddingGemma
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


class Embedder:
    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self.settings = settings
        self.http = http
        self.url = settings.embed_base_url.rstrip("/") + "/embeddings"
        self.dim = settings.embed_dim

    def _headers(self) -> dict[str, str]:
        token = self.settings.embed_api_key.get_secret_value()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def embed(self, texts: list[str], kind: str = "doc") -> list[list[float]]:
        if not texts:
            return []
        prefix = self.settings.embed_query_prefix if kind == "query" else self.settings.embed_doc_prefix
        prepared = [prefix + truncate_chars(text.strip() or "(empty)", self.settings.embed_max_chars) for text in texts]
        vectors: list[list[float]] = []
        batch = max(1, self.settings.embed_batch)
        for start in range(0, len(prepared), batch):
            chunk = prepared[start : start + batch]
            try:
                resp = await self.http.post(
                    self.url,
                    json={"model": self.settings.embed_model, "input": chunk},
                    headers=self._headers(),
                    timeout=httpx.Timeout(60.0, connect=3.0),
                )
            except httpx.HTTPError as exc:
                raise EmbeddingUnavailable(f"embedding server unreachable ({type(exc).__name__})") from exc
            if resp.status_code != 200:
                raise EmbeddingUnavailable(f"embedding server returned HTTP {resp.status_code}")
            data = resp.json().get("data") or []
            if len(data) != len(chunk):
                raise EmbeddingUnavailable("embedding server returned the wrong number of vectors")
            for item in sorted(data, key=lambda row: row.get("index", 0)):
                vectors.append(_normalize([float(v) for v in item["embedding"]], self.dim))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        digest = hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()
        cache = key("emb", "q", self.dim, digest)
        redis = get_redis()
        raw = await redis.get(cache)
        if raw:
            values = array.array("f")
            values.frombytes(raw)
            return list(values)
        vector = (await self.embed([text], kind="query"))[0]
        await redis.set(cache, array.array("f", vector).tobytes(), ex=3600)
        return vector

    async def ping(self) -> bool:
        try:
            await self.embed(["ping"], kind="query")
            return True
        except EmbeddingUnavailable:
            return False
