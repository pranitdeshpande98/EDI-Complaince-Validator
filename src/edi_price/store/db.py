"""Postgres access: every operation runs as its component's role, scoped to the customers it may touch.

`scoped(conn, role, customer_ids)` opens a transaction, switches to the role with SET LOCAL ROLE and sets
`app.customer_ids`, which row-level security checks on every read and write. The login user only needs
membership in the component roles; it never works on the data under its own name.
"""
from __future__ import annotations

import os
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

ROLES = {"svc_ingest", "svc_indexer", "svc_orchestrator", "svc_action", "app_api",
         "agent_root_cause", "agent_sheet_review", "agent_comms", "agent_judge", "agent_chat", "svc_notify"}


def dsn() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL is not set (see .env.example)")
    return url.replace("+psycopg", "")


def connect(url: str | None = None) -> psycopg.Connection:
    return psycopg.connect((url or dsn()).replace("+psycopg", ""), row_factory=dict_row)


@contextmanager
def scoped(conn: psycopg.Connection, role: str, customer_ids: Iterable[str]) -> Iterator[psycopg.Cursor]:
    """One transaction as `role`, limited by row-level security to `customer_ids`."""
    if role not in ROLES:
        raise ValueError(f"unknown role {role}")
    ids = ",".join(sorted({c for c in customer_ids if c}))
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        # a nested scope would reset role and customers for the rest of the outer transaction
        raise RuntimeError("scoped() cannot be nested or run inside an open transaction")
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(f"SET LOCAL ROLE {role}")
        cur.execute("SELECT set_config('app.customer_ids', %s, true)", (ids,))
        yield cur
