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
    from edi_price.evidence.documents import load_layout_documents
    from edi_price.evidence.embeddings import HashingEmbedder
    from edi_price.evidence.pg_store import PgEvidenceStore
    from edi_price.ingest.db_loader import load_master
    from edi_price.ingest.sap_exports import MasterData
    from edi_price.paths import Layout

    out, _ = dataset
    load_master(database_url, load_partner_configs(REPO / "config" / "partners"), MasterData(out / "inbox" / "sap_exports"))
    docs = load_layout_documents(Layout(out)).documents
    store = PgEvidenceStore(database_url, HashingEmbedder())
    store.load(docs)
    owner = {d.doc_id: d.customer_id for d in docs}
    cid = sorted({d.customer_id for d in docs if d.customer_id})[0]
    hits = store.search(cid, "deal letter allowance freight agreement", date(2026, 12, 1), k=10)
    assert hits and all(owner[h.ref.doc_id] in (None, cid) for h in hits)
    from edi_price.evidence.index import ScopeError
    with pytest.raises(ScopeError):
        store.search("", "tariff", date(2026, 12, 1))


def test_action_tokens_are_single_use_and_outbox_is_idempotent(conn):
    """Approvals as app_api, the action as svc_action, both under row-level security for the case customer."""
    from datetime import UTC, datetime, timedelta

    from edi_price.actions.pg_store import PgActionStore
    from edi_price.actions.service import ActionError, Approval, OutboxRow, TokenRow, token_hash
    c, a, b = conn
    uid, case_id, contact, draft = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with c.cursor() as cur:                                   # fixtures as the owner
        cur.execute("INSERT INTO iam.users (user_id, external_sub, email, display_name) VALUES (%s,%s,%s,'R')",
                    (uid, f"sub-{uid}", f"{uid}@x.example"))
        cur.execute("INSERT INTO cases.cases (case_id, case_ref, customer_id, case_type, status) "
                    "VALUES (%s,%s,%s,'BLOCKED_ORDER','APPROVED')", (case_id, f"C-{case_id.hex[:8]}", a))
        cur.execute("INSERT INTO master.customer_contacts (contact_id, customer_id, name, email, contact_role, "
                    "is_approved) VALUES (%s,%s,'Buyer','buyer@x.example','BUYER',true)", (contact, a))
        cur.execute("INSERT INTO outbound.email_drafts (draft_id, case_id, customer_id, contact_id, template_id, "
                    "subject, body, status) VALUES (%s,%s,%s,%s,'PRICE_DISCREPANCY','s','b','APPROVED')",
                    (draft, case_id, a, contact))
    now = datetime.now(UTC)
    appr = Approval(uuid.uuid4(), "SEND_EMAIL", draft, a, None, "rev", None, now)
    good, old = "tok-good-" + uuid.uuid4().hex, "tok-old-" + uuid.uuid4().hex
    cur = _as_role(c, "app_api", [a])
    store = PgActionStore(c, {"rev": uid})
    store.add_approval(appr, TokenRow(token_hash(good), appr.approval_id, "SEND_EMAIL", draft, now + timedelta(minutes=15)))
    appr2 = Approval(uuid.uuid4(), "SEND_EMAIL", draft, a, None, "rev", None, now)
    store.add_approval(appr2, TokenRow(token_hash(old), appr2.approval_id, "SEND_EMAIL", draft, now - timedelta(minutes=1)))
    cur.execute("COMMIT")

    cur = _as_role(c, "svc_action", [a])
    assert store.use_token(token_hash(good), "SEND_EMAIL", draft, now).customer_id == a
    with pytest.raises(ActionError, match="already used"):
        store.use_token(token_hash(good), "SEND_EMAIL", draft, now)
    with pytest.raises(ActionError, match="expired"):
        store.use_token(token_hash(old), "SEND_EMAIL", draft, now)
    with pytest.raises(ActionError, match="unknown"):
        store.use_token(token_hash("never-issued"), "SEND_EMAIL", draft, now)
    row = OutboxRow(uuid.uuid4(), draft, a, f"idem-{draft}", "buyer@x.example", "QUEUED")
    first = store.outbox_add(row)
    again = store.outbox_add(OutboxRow(uuid.uuid4(), draft, a, f"idem-{draft}", "buyer@x.example", "QUEUED"))
    assert first.outbox_id == again.outbox_id                 # same key: no second outbox row
    first.status, first.provider_msg_id, first.sent_at = "SENT", "m1", now
    store.outbox_mark_sent(first)
    assert store.outbox_get(f"idem-{draft}").status == "SENT"
    cur.execute("COMMIT")

    cur = _as_role(c, "svc_action", [b])                      # another customer's context sees nothing
    assert store.outbox_get(f"idem-{draft}") is None
    cur.execute("ROLLBACK")


def test_comms_view_is_scoped_to_the_callers_customers(conn):
    """v_comms_case runs as its owner; its explicit filter must still hide other customers' cases."""
    c, a, b = conn
    with c.cursor() as cur:
        for cust in (a, b):
            cid = uuid.uuid4()
            cur.execute("INSERT INTO cases.cases (case_id, case_ref, customer_id, case_type, status, po_number) "
                        "VALUES (%s,%s,%s,'BLOCKED_ORDER','APPROVED',%s)", (cid, f"V-{cid.hex[:8]}", cust, f"PO{cid.hex[:6]}"))
            lid = uuid.uuid4()
            cur.execute("INSERT INTO cases.case_lines (case_line_id, case_id, customer_id, qty, customer_net, "
                        "expected_net) VALUES (%s,%s,%s,10,1,2)", (lid, cid, cust))
            cur.execute("INSERT INTO cases.diagnoses (case_id, case_line_id, customer_id, categories, explanation, "
                        "recommended_action, confidence, status) VALUES (%s,%s,%s,'{CUSTOMER_ERROR}','x',"
                        "'CONTACT_CUSTOMER',0.9,'APPROVED')", (cid, lid, cust))
    cur = _as_role(c, "agent_comms", [a])
    cur.execute("SELECT DISTINCT customer_id FROM outbound.v_comms_case")
    assert [r[0] for r in cur.fetchall()] == [a]
    cur.execute("ROLLBACK")
    cur = _as_role(c, "agent_comms", [])
    cur.execute("SELECT count(*) FROM outbound.v_comms_case")
    assert cur.fetchone()[0] == 0
    cur.execute("ROLLBACK")
