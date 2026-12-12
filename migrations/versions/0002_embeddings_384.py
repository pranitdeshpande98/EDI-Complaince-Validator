"""Vectors are 384-dimensional (local bge-small); add a full-text index for hybrid search.

Revision ID: 0002_embeddings_384
Revises: 0001_initial
Create Date: 2026-12-12
"""
from alembic import op

revision = "0002_embeddings_384"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("DROP INDEX IF EXISTS kb.ix_chunks_hnsw")
    op.execute("DROP INDEX IF EXISTS memory.ix_memory_hnsw")
    op.execute("ALTER TABLE kb.doc_chunks ALTER COLUMN embedding TYPE vector(384)")
    op.execute("ALTER TABLE memory.memory_items ALTER COLUMN embedding TYPE vector(384)")
    op.execute("CREATE INDEX ix_chunks_hnsw ON kb.doc_chunks USING hnsw (embedding vector_cosine_ops)")
    op.execute("CREATE INDEX ix_memory_hnsw ON memory.memory_items USING hnsw (embedding vector_cosine_ops)")
    op.execute("ALTER TABLE kb.doc_chunks ADD COLUMN IF NOT EXISTS doc_key text")
    op.execute("ALTER TABLE kb.doc_chunks ADD COLUMN tsv tsvector "
               "GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED")
    op.execute("CREATE INDEX ix_chunks_tsv ON kb.doc_chunks USING gin (tsv)")
    op.execute("ALTER TABLE kb.documents ADD COLUMN IF NOT EXISTS doc_key text")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON kb.documents, kb.doc_chunks TO svc_indexer")
    op.execute("GRANT USAGE ON SCHEMA kb, master TO svc_indexer")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS kb.ix_chunks_tsv")
    op.execute("ALTER TABLE kb.doc_chunks DROP COLUMN IF EXISTS tsv")
    op.execute("ALTER TABLE kb.doc_chunks DROP COLUMN IF EXISTS doc_key")
    op.execute("ALTER TABLE kb.documents DROP COLUMN IF EXISTS doc_key")
    op.execute("DROP INDEX IF EXISTS kb.ix_chunks_hnsw")
    op.execute("DROP INDEX IF EXISTS memory.ix_memory_hnsw")
    op.execute("DELETE FROM kb.doc_chunks")
    op.execute("ALTER TABLE kb.doc_chunks ALTER COLUMN embedding TYPE vector(1024)")
    op.execute("ALTER TABLE memory.memory_items ALTER COLUMN embedding TYPE vector(1024)")
    op.execute("CREATE INDEX ix_chunks_hnsw ON kb.doc_chunks USING hnsw (embedding vector_cosine_ops)")
    op.execute("CREATE INDEX ix_memory_hnsw ON memory.memory_items USING hnsw (embedding vector_cosine_ops)")
