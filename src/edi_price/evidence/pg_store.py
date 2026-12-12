"""Postgres + pgvector evidence store. Same contract as EvidenceIndex.search, enforced by RLS.

Indexing runs as `svc_indexer`; agent searches run as the agent's DB role with
`app.customer_ids` set to the ONE case customer, so another customer's chunks are invisible to SQL.
"""
from __future__ import annotations

from datetime import date

import psycopg

from edi_price.domain.state import EvidenceRef
from edi_price.domain.tools import EvidenceHit
from edi_price.evidence.documents import Document
from edi_price.evidence.embeddings import Embedder
from edi_price.evidence.index import ScopeError

SEARCH_SQL = """
WITH visible AS (
  SELECT c.chunk_id, c.doc_id, c.content, c.section_ref, c.effective_from, c.effective_to, d.doc_type,
         c.embedding, c.tsv
  FROM kb.doc_chunks c JOIN kb.documents d USING (doc_id)
  WHERE d.status = 'ACTIVE'
    AND (c.effective_from IS NULL OR c.effective_from <= %(as_of)s)
    AND (%(types)s::text[] IS NULL OR d.doc_type = ANY(%(types)s::text[]))
),
kw AS (
  SELECT chunk_id, row_number() OVER (ORDER BY ts_rank(tsv, q) DESC) AS r
  FROM visible, websearch_to_tsquery('simple', %(query_or)s) q WHERE tsv @@ q
),
vec AS (
  SELECT chunk_id, row_number() OVER (ORDER BY embedding <=> %(qvec)s::vector) AS r FROM visible
)
SELECT v.chunk_id, v.doc_id, v.doc_type, v.section_ref, v.effective_from, v.effective_to, v.content,
       COALESCE(1.0 / (60 + kw.r), 0) + COALESCE(1.0 / (60 + vec.r), 0) AS score
FROM visible v LEFT JOIN kw USING (chunk_id) LEFT JOIN vec USING (chunk_id)
ORDER BY score DESC LIMIT %(k)s
"""


def _vec(v: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in v) + "]"


class PgEvidenceStore:
    def __init__(self, dsn: str, embedder: Embedder):
        self.dsn, self.embedder = dsn.replace("+psycopg", ""), embedder

    def load(self, docs: list[Document]) -> int:
        chunks = [c for d in docs for c in d.chunks]
        vecs = self.embedder.embed([c.content for c in chunks])
        n = 0
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE svc_indexer")
            for d in docs:
                cur.execute("SELECT set_config('app.customer_ids', %s, true)", (d.customer_id or "",))
                cur.execute(
                    "INSERT INTO kb.documents (doc_id, doc_key, customer_id, doc_type, title, storage_uri, sha256, "
                    "effective_from, effective_to, status, injection_flag, indexed_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'ACTIVE',false,now()) ON CONFLICT (doc_id) DO NOTHING",
                    (d.doc_id, d.doc_key, d.customer_id, d.doc_type, d.title, d.path.as_uri(),
                     d.doc_id.hex + d.doc_key, d.effective_from, d.effective_to))
            for c, v in zip(chunks, vecs, strict=True):
                cur.execute("SELECT set_config('app.customer_ids', %s, true)", (c.customer_id or "",))
                cur.execute(
                    "INSERT INTO kb.doc_chunks (chunk_id, doc_id, doc_key, customer_id, chunk_index, section_ref, "
                    "content, embedding, effective_from, effective_to) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s::vector,%s,%s) ON CONFLICT (chunk_id) DO NOTHING",
                    (c.chunk_id, c.doc_id, c.doc_key, c.customer_id, c.index, c.section_ref, c.content, _vec(v),
                     c.effective_from, c.effective_to))
                n += cur.rowcount
        return n

    def search(self, customer_id: str | None, query: str, as_of: date, doc_types: list[str] | None = None,
               k: int = 6, role: str = "agent_root_cause") -> list[EvidenceHit]:
        if not customer_id:
            raise ScopeError("evidence search requires a customer_id")
        qv = self.embedder.embed([query])[0]
        words = [w for w in query.replace('"', " ").split() if w.isalnum()]
        with psycopg.connect(self.dsn) as conn, conn.cursor() as cur:
            cur.execute(f"SET LOCAL ROLE {role}")
            cur.execute("SELECT set_config('app.customer_ids', %s, true)", (customer_id,))
            cur.execute(SEARCH_SQL, {"as_of": as_of, "types": doc_types, "query_or": " or ".join(words) or "x",
                                     "qvec": _vec(qv), "k": min(k, 10)})
            rows = cur.fetchall()
        return [EvidenceHit(ref=EvidenceRef(doc_id=r[1], chunk_id=r[0], doc_type=r[2], section_ref=r[3],
                                            effective_from=r[4], effective_to=r[5]),
                            content=r[6], score=float(r[7])) for r in rows]
