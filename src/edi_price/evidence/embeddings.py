"""Embedding models. Default: local bge-small (384 dims): documents never leave the machine."""
from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Protocol

DIM = 384
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")   # harmless Windows cache warning


class Embedder(Protocol):
    name: str
    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class BgeSmallEmbedder:
    name, dim = "BAAI/bge-small-en-v1.5", DIM

    def __init__(self):
        from fastembed import TextEmbedding
        self._model = TextEmbedding(self.name)

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [list(map(float, v)) for v in self._model.embed(texts)]


class HashingEmbedder:
    """Deterministic bag-of-words hashing. For fast unit tests only; retrieval quality is lower."""
    name, dim = "hashing-384", DIM

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for tok in re.findall(r"[a-z0-9]+", t.lower()):
                h = int(hashlib.md5(tok.encode(), usedforsecurity=False).hexdigest(), 16)      # a bucket, not security
                v[h % self.dim] += 1.0 if (h >> 8) % 2 else -1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


class CachedEmbedder:
    """Caches vectors on disk by model + text hash, so re-indexing unchanged documents is instant."""

    def __init__(self, inner: Embedder, path: str | os.PathLike):
        import json
        from pathlib import Path
        self.inner, self.name, self.dim = inner, inner.name, inner.dim
        self.path = Path(path)
        self._json = json
        self.cache: dict[str, list[float]] = json.loads(self.path.read_text()) if self.path.exists() else {}

    def _key(self, t: str) -> str:
        return hashlib.sha256(f"{self.name}|{t}".encode()).hexdigest()

    def embed(self, texts: list[str]) -> list[list[float]]:
        missing = [t for t in texts if self._key(t) not in self.cache]
        if missing:
            for t, v in zip(missing, self.inner.embed(missing), strict=True):
                self.cache[self._key(t)] = [round(x, 6) for x in v]
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(self._json.dumps(self.cache))
        return [self.cache[self._key(t)] for t in texts]


def default_embedder(cache_dir: str | os.PathLike | None = None) -> Embedder:
    inner: Embedder = HashingEmbedder() if os.environ.get("EMBEDDER") == "hash" else BgeSmallEmbedder()
    if cache_dir is None:
        return inner
    from pathlib import Path
    return CachedEmbedder(inner, Path(cache_dir) / f"embeddings-{inner.name.replace('/', '_')}.json")
