"""Evidence search: metadata filter → structured lookups → hybrid (keyword + vector) ranking.

The customer filter is mandatory and applied BEFORE ranking: a search without a customer raises.
Documents with no customer (tariff notices, pricing policy) are visible to every customer.
"""
from __future__ import annotations

import math
import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta

from edi_price.domain.state import EvidenceRef
from edi_price.domain.tools import EvidenceHit
from edi_price.evidence.documents import Chunk, Document
from edi_price.evidence.embeddings import Embedder

TOKEN = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
RRF_K = 60


class ScopeError(ValueError):
    pass


def tokens(text: str) -> list[str]:
    return TOKEN.findall(text.lower())


@dataclass
class _Indexed:
    chunk: Chunk
    vec: list[float]
    tf: Counter
    length: int


def to_ref(c: Chunk) -> EvidenceRef:
    return EvidenceRef(doc_id=c.doc_id, chunk_id=c.chunk_id, doc_type=c.doc_type, section_ref=c.section_ref,
                       effective_from=c.effective_from, effective_to=c.effective_to)


class EvidenceIndex:
    def __init__(self, docs: list[Document], embedder: Embedder):
        self.embedder = embedder
        self.docs = {d.doc_id: d for d in docs}
        chunks = [c for d in docs for c in d.chunks]
        vecs = embedder.embed([c.content for c in chunks]) if chunks else []
        self._items = [_Indexed(c, v, Counter(tokens(c.content)), len(tokens(c.content))) for c, v in zip(chunks, vecs, strict=True)]
        self._by_chunk = {i.chunk.chunk_id: i for i in self._items}
        self._df: Counter = Counter()
        for i in self._items:
            self._df.update(set(i.tf))
        self._avg = sum(i.length for i in self._items) / max(1, len(self._items))

    # ----------------------------------------------------------------- scope
    def _visible(self, c: Chunk, customer_id: str, as_of: date) -> bool:
        if c.customer_id not in (None, customer_id):
            return False
        return c.effective_from is None or c.effective_from <= as_of     # no documents from the future

    @staticmethod
    def _require(customer_id: str | None) -> str:
        if not customer_id:
            raise ScopeError("evidence search requires a customer_id (taken from the case, never from the LLM)")
        return customer_id

    def chunk(self, chunk_id: uuid.UUID) -> Chunk | None:
        i = self._by_chunk.get(chunk_id)
        return i.chunk if i else None

    # ---------------------------------------------------------------- search
    def _bm25(self, q: list[str], it: _Indexed, k1: float = 1.4, b: float = 0.75) -> float:
        n = len(self._items)
        s = 0.0
        for t in q:
            f = it.tf.get(t, 0)
            if not f:
                continue
            idf = math.log(1 + (n - self._df[t] + 0.5) / (self._df[t] + 0.5))
            s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * it.length / self._avg))
        return s

    def search(self, customer_id: str | None, query: str, as_of: date,
               doc_types: list[str] | None = None, k: int = 6) -> list[EvidenceHit]:
        customer_id = self._require(customer_id)
        k = min(k, 10)
        pool = [i for i in self._items if self._visible(i.chunk, customer_id, as_of)
                and (not doc_types or i.chunk.doc_type in doc_types)]
        if not pool:
            return []
        q = tokens(query)
        qv = self.embedder.embed([query])[0]
        kw = sorted(pool, key=lambda i: -self._bm25(q, i))
        vs = sorted(pool, key=lambda i: -sum(a * b for a, b in zip(qv, i.vec, strict=True)))
        score: dict[uuid.UUID, float] = {}
        for rank, i in enumerate(kw):
            if self._bm25(q, i) > 0:
                score[i.chunk.chunk_id] = score.get(i.chunk.chunk_id, 0) + 1 / (RRF_K + rank + 1)
        for rank, i in enumerate(vs):
            score[i.chunk.chunk_id] = score.get(i.chunk.chunk_id, 0) + 1 / (RRF_K + rank + 1)
        top = sorted(score.items(), key=lambda x: -x[1])[:k]
        return [EvidenceHit(ref=to_ref(self._by_chunk[cid].chunk), content=self._by_chunk[cid].chunk.content,
                            score=round(s, 5)) for cid, s in top]

    # ----------------------------------------------------- structured lookups
    def _docs(self, customer_id: str, as_of: date, doc_types: set[str]) -> list[Document]:
        return [d for d in self.docs.values() if d.doc_type in doc_types and d.customer_id in (None, customer_id)
                and (d.effective_from is None or d.effective_from <= as_of)]

    def _hits(self, docs: list[Document], must_contain: str | None) -> list[EvidenceHit]:
        out = []
        for d in docs:
            for c in d.chunks:
                if must_contain is None or must_contain in c.content:
                    out.append(EvidenceHit(ref=to_ref(c), content=c.content, score=1.0))
        return out

    def tariff_notices(self, customer_id: str | None, material: str, as_of: date) -> list[EvidenceHit]:
        cid = self._require(customer_id)
        docs = sorted(self._docs(cid, as_of, {"TARIFF_NOTICE"}), key=lambda d: d.effective_from or date.min,
                      reverse=True)
        return self._hits(docs, f"| {material} |")

    def deals(self, customer_id: str | None, material: str, condition: str, as_of: date,
              days_back: int = 30) -> list[EvidenceHit]:
        """Deal letters for this material and condition, active on `as_of` or ended in the last `days_back` days."""
        cid = self._require(customer_id)
        docs = [d for d in self._docs(cid, as_of, {"DEAL_LETTER"})
                if f"({condition})" in d.text
                and (d.effective_to is None or d.effective_to >= as_of - timedelta(days=days_back))]
        docs.sort(key=lambda d: d.effective_from or date.min, reverse=True)
        return self._hits(docs, f"| {material} |")

    def price_change_letters(self, customer_id: str | None, material: str, as_of: date,
                             days_back: int = 45) -> list[EvidenceHit]:
        cid = self._require(customer_id)
        docs = [d for d in self._docs(cid, as_of + timedelta(days=0), {"PRICE_CHANGE_LETTER"})
                if d.effective_from and d.effective_from >= as_of - timedelta(days=days_back)]
        docs.sort(key=lambda d: d.effective_from, reverse=True)
        return self._hits(docs, f"| {material} |")

    def customer_documents(self, customer_id: str | None, doc_types: list[str], as_of: date) -> list[EvidenceHit]:
        cid = self._require(customer_id)
        return self._hits(self._docs(cid, as_of, set(doc_types)), None)
