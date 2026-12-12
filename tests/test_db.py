"""Database security tests: migrations, row-level security, per-agent roles, append-only audit.

Run with a Postgres 16 + pgvector database:  DATABASE_URL=... uv run pytest -m db
"""
import subprocess
import uuid
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.db
REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def conn(database_url):
    subprocess.run(["alembic", "upgrade", "head"], cwd=REPO, check=True,
                   env={**__import__("os").environ, "DATABASE_URL": database_url})
    c = psycopg.connect(database_url.replace("+psycopg", ""), autocommit=True)
    tag = uuid.uuid4().hex[:6]
    a, b = f"9{tag[:5]}"[:6], f"8{tag[:5]}"[:6]
    with c.cursor() as cur:
        cur.execute("INSERT INTO master.partners VALUES (%s,'Test','ZZ',%s,NULL,'850','004010',true)",
                    (f"p{tag}", f"T{tag}"))
        for cust in (a, b):
            cur.execute("INSERT INTO master.customers VALUES (%s,%s,%s,true)", (cust, f"p{tag}", f"C{cust}"))
        fid = uuid.uuid4()
        cur.execute("INSERT INTO ingest.files (file_id,storage_uri,sha256,file_type,status) "
                    "VALUES (%s,'file:///x',%s,'EDI_850','PARSED')", (fid, uuid.uuid4().hex))
        for cust in (a, b):
            cur.execute("INSERT INTO ingest.edi_po_headers (file_id,partner_id,customer_id,po_number,po_date,"
                        "partner_config_version,received_at) VALUES (%s,%s,%s,%s,'2026-06-01',1,now())",
                        (fid, f"p{tag}", cust, f"PO{cust}"))
    yield c, a, b
    c.close()


def _as_role(c, role, customers):
    cur = c.cursor()
    cur.execute("BEGIN")
    cur.execute(f"SET LOCAL ROLE {role}")
    cur.execute("SELECT set_config('app.customer_ids', %s, true)", (",".join(customers),))
    return cur


def test_rls_limits_rows_to_the_case_customer(conn):
    c, a, b = conn
    cur = _as_role(c, "agent_root_cause", [a])
    cur.execute("SELECT DISTINCT customer_id FROM ingest.edi_po_headers WHERE customer_id IN (%s,%s)", (a, b))
    assert [r[0] for r in cur.fetchall()] == [a]
    cur.execute("ROLLBACK")


def test_no_customer_context_sees_nothing(conn):
    c, a, b = conn
    cur = _as_role(c, "agent_root_cause", [])
    cur.execute("SELECT count(*) FROM ingest.edi_po_headers WHERE customer_id IN (%s,%s)", (a, b))
    assert cur.fetchone()[0] == 0
    cur.execute("ROLLBACK")


def test_comms_role_cannot_read_cost_tables(conn):
    c, a, _ = conn
    cur = _as_role(c, "agent_comms", [a])
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute("SELECT * FROM pricing.price_row_conditions LIMIT 1")
    cur.execute("ROLLBACK")


def test_comms_role_cannot_read_case_lines(conn):
    c, a, _ = conn
    cur = _as_role(c, "agent_comms", [a])
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        cur.execute("SELECT * FROM cases.case_lines LIMIT 1")
    cur.execute("ROLLBACK")


def test_agents_cannot_write_memory_or_outbox(conn):
    c, a, _ = conn
    for role, table in [("agent_root_cause", "memory.memory_items"), ("agent_comms", "outbound.email_outbox")]:
        cur = _as_role(c, role, [a])
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute(f"INSERT INTO {table} DEFAULT VALUES")
        cur.execute("ROLLBACK")


def test_audit_log_is_append_only(conn):
    c, _, _ = conn
    with c.cursor() as cur:
        cur.execute("INSERT INTO ops.audit_log (actor_type,actor_id,action,entity_type,entity_id,hash) "
                    "VALUES ('SERVICE','test','TEST','x','1','h') RETURNING id")
        rid = cur.fetchone()[0]
        with pytest.raises(psycopg.errors.RaiseException):
            cur.execute("UPDATE ops.audit_log SET action='X' WHERE id=%s", (rid,))
        with pytest.raises(psycopg.errors.RaiseException):
            cur.execute("DELETE FROM ops.audit_log WHERE id=%s", (rid,))


def test_active_memory_requires_approver(conn):
    c, a, _ = conn
    with c.cursor() as cur, pytest.raises(psycopg.errors.CheckViolation):
        cur.execute("INSERT INTO memory.memory_items (customer_id,memory_type,content,status) "
                    "VALUES (%s,'SEMANTIC','x','ACTIVE')", (a,))


def test_pg_evidence_search_is_scoped_by_rls(conn, dataset, database_url):
    from datetime import date

    from edi_price.config.models import load_partner_configs
    from edi_price.evidence.documents import load_documents
    from edi_price.evidence.embeddings import HashingEmbedder
    from edi_price.evidence.pg_store import PgEvidenceStore
    from edi_price.ingest.db_loader import load_master
    from edi_price.ingest.sap_exports import MasterData

    out, _ = dataset
    load_master(database_url, load_partner_configs(REPO / "config" / "partners"), MasterData(out / "inbox" / "sap_exports"))
    docs, _ = load_documents(out / "documents")
    store = PgEvidenceStore(database_url, HashingEmbedder())
    store.load(docs)
    owner = {d.doc_id: d.customer_id for d in docs}
    cid = sorted({d.customer_id for d in docs if d.customer_id})[0]
    hits = store.search(cid, "deal letter allowance freight agreement", date(2026, 12, 1), k=10)
    assert hits and all(owner[h.ref.doc_id] in (None, cid) for h in hits)
    from edi_price.evidence.index import ScopeError
    with pytest.raises(ScopeError):
        store.search("", "tariff", date(2026, 12, 1))
