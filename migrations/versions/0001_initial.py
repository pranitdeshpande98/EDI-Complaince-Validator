"""Initial schema: 10 schemas, RLS policies, least-privilege roles.

The DDL lives in db/schema.sql so it can be read and reviewed as one file.

Revision ID: 0001_initial
Revises:
Create Date: 2026-12-12
"""
from pathlib import Path

from alembic import op

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA_SQL = Path(__file__).resolve().parents[2] / "db" / "schema.sql"
APP_SCHEMAS = ["ops", "memory", "outbound", "hitl", "cases", "kb", "pricing", "ingest", "master", "iam"]


def _raw_execute(sql: str) -> None:
    # Multi-statement script with DO $$ blocks: run on the DBAPI cursor without parameters.
    dbapi = op.get_bind().connection.dbapi_connection
    with dbapi.cursor() as cur:
        cur.execute(sql)


def upgrade() -> None:
    _raw_execute(SCHEMA_SQL.read_text(encoding="utf-8"))


def downgrade() -> None:
    _raw_execute("\n".join(f"DROP SCHEMA IF EXISTS {s} CASCADE;" for s in APP_SCHEMAS))
