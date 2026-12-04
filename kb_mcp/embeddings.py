"""Embedding providers. Any OpenAI-compatible /embeddings endpoint works
(OpenAI, Azure, a LiteLLM gateway, vLLM, Ollama, TEI...). `hash` is a
dev-only stand-in with no semantic understanding: it hashes words and
character trigrams so the vector path can be tested offline."""
from __future__ import annotations

import hashlib
import math
import re

import httpx


class Embedder:
    name = "none"
    dim = 0

    async def embed(self, texts: list[str]) -> list[list[float]]:
        raise NotImplementedError


class HashEmbedder(Embedder):
    name = "hash-dev"

    def __init__(self, dim: int = 384):
        self.dim = dim

    def _one(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        t = text.lower()
        words = re.findall(r"\w+", t)
        feats = words + [f"#{w[i:i+3]}" for w in words for i in range(max(1, len(w) - 2))]
        for f in feats:
            h = hashlib.blake2b(f.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "little") % self.dim
            v[idx] += 1.0 if h[4] & 1 else -1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]


class OpenAICompatEmbedder(Embedder):
    def __init__(self, base_url: str, api_key: str, model: str, dim: int):
        self.base_url, self.api_key, self.model, self.dim = base_url, api_key, model, dim
        self.name = f"openai-compat:{model}"
        self._client = httpx.AsyncClient(timeout=60)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 64):
            r = await self._client.post(
                f"{self.base_url}/embeddings",
                headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                json={"model": self.model, "input": texts[i:i + 64]},
            )
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            out.extend(d["embedding"] for d in data)
        return out


def make_embedder(settings) -> Embedder | None:
    p = settings.embedding_provider
    if p == "none":
        return None
    if p == "hash":
        return HashEmbedder(settings.embedding_dim)
    if p == "openai":
        return OpenAICompatEmbedder(settings.embedding_base_url, settings.embedding_api_key,
                                    settings.embedding_model, settings.embedding_dim)
    raise ValueError(f"unknown EMBEDDING_PROVIDER {p}")
