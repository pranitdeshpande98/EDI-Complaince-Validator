"""Database security as tests (Phase 6c): row-level security coverage, a reviewed snapshot of every grant,
role attributes, SECURITY DEFINER functions, and tamper detection on the audit chain.

A grant change makes test_grants_match_the_reviewed_snapshot fail on purpose: review the difference, then
accept it with  UPDATE_GRANTS=1 DATABASE_URL=... uv run pytest tests/test_db_security.py -k grants
"""
import json
import os
import subprocess
from pathlib import Path

import psycopg
import pytest

pytestmark = pytest.mark.db
REPO = Path(__file__).resolve().parents[1]
SNAPSHOT = REPO / "tests" / "fixtures" / "db_grants.json"
APP_ROLES = r"^(app_|svc_|agent_)"

# Tables that carry customer_id but are not filtered by row-level security, and why.
NO_RLS_BY_DESIGN = {
    "iam.user_customers": "the access table itself; only app_api (admin screens) and svc_notify read it",
    "ingest.files": "file register; only svc_ingest, which works before a customer is known",
    "master.customers": "the name directory the cross-customer guard needs (names of every other customer)",
    "master.customer_config": "no app role has any grant on it",
    "master.customer_materials": "no app role has any grant on it",
    "master.edpar": "no app role has any grant on it",
    "ops.agent_runs": "insert-only for app roles; nobody but the owner reads it",
    "ops.audit_log": "insert-only through ops.append_audit; append-only and hash-chained",
    "ops.dead_letters": "no app role reads it",
}


@pytest.fixture(scope="module")
def db(database_url):
    subprocess.run(["alembic", "upgrade", "head"], cwd=REPO, check=True, env={**os.environ, "DATABASE_URL": database_url})
    with psycopg.connect(database_url.replace("+psycopg", ""), autocommit=True) as c:
        yield c


def test_every_customer_table_has_row_level_security(db):
    rows = db.execute(
        "SELECT n.nspname || '.' || c.relname, c.relrowsecurity, c.relforcerowsecurity, "
        "(SELECT count(*) FROM pg_policy p WHERE p.polrelid = c.oid) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind IN ('r', 'p') AND EXISTS (SELECT 1 FROM "
        "pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'customer_id' AND NOT a.attisdropped)").fetchall()
    missing = [t for t, rls, force, policies in rows if t not in NO_RLS_BY_DESIGN and not (rls and force and policies)]
    assert missing == [], f"customer tables without forced row-level security and a policy: {missing}"


def test_tables_without_rls_are_not_readable_by_agents(db):
    for table in NO_RLS_BY_DESIGN:
        readers = {r[0] for r in db.execute(
            "SELECT grantee FROM information_schema.role_table_grants WHERE table_schema || '.' || table_name = %s "
            "AND privilege_type = 'SELECT' AND grantee ~ '^agent_'", (table,)).fetchall()}
        allowed = {"agent_chat"} if table == "master.customers" else set()
        assert readers <= allowed, (table, readers)


def _grants(db) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for grantee, obj, priv in db.execute(
            "SELECT grantee, table_schema || '.' || table_name, privilege_type FROM information_schema.role_table_grants "
            "WHERE grantee ~ %s UNION ALL SELECT grantee, routine_schema || '.' || routine_name, 'EXECUTE' FROM "
            "information_schema.role_routine_grants WHERE grantee ~ %s ORDER BY 1, 2, 3", (APP_ROLES, APP_ROLES)):
        out.setdefault(grantee, []).append(f"{obj}:{priv}")
    return out


def test_grants_match_the_reviewed_snapshot(db):
    now = _grants(db)
    if os.environ.get("UPDATE_GRANTS") == "1":
        SNAPSHOT.write_text(json.dumps(now, indent=1) + "\n")
    before = json.loads(SNAPSHOT.read_text())
    added = {r: sorted(set(now.get(r, [])) - set(before.get(r, []))) for r in now}
    removed = {r: sorted(set(before.get(r, [])) - set(now.get(r, []))) for r in before}
    added, removed = {r: v for r, v in added.items() if v}, {r: v for r, v in removed.items() if v}
    assert not added and not removed, (f"grants changed; review, then accept with UPDATE_GRANTS=1. "
                                       f"Added: {added} Removed: {removed}")


def test_agents_cannot_write_decisions_approvals_or_the_outbox(db):
    writes = {(g, t) for g, t in db.execute(
        "SELECT grantee, table_schema || '.' || table_name FROM information_schema.role_table_grants "
        "WHERE grantee ~ '^agent_' AND privilege_type IN ('INSERT', 'UPDATE', 'DELETE')").fetchall()}
    forbidden = {"cases.decisions", "hitl.approvals", "hitl.approval_tokens", "outbound.email_outbox",
                 "memory.memory_items", "pricing.price_rows", "iam.users", "iam.user_customers"}
    assert not {(g, t) for g, t in writes if t in forbidden}


def test_only_the_audit_function_writes_the_audit_log(db):
    writers = db.execute("SELECT DISTINCT grantee FROM information_schema.role_table_grants WHERE table_schema = 'ops' "
                         "AND table_name = 'audit_log' AND privilege_type <> 'SELECT' AND grantee ~ %s",
                         (APP_ROLES,)).fetchall()
    assert writers == []


def test_app_roles_have_no_special_powers(db):
    rows = db.execute("SELECT rolname FROM pg_roles WHERE rolname ~ %s AND (rolsuper OR rolbypassrls OR "
                      "rolcreaterole OR rolcreatedb OR rolcanlogin OR rolreplication)", (APP_ROLES,)).fetchall()
    assert rows == []
    assert not db.execute("SELECT has_schema_privilege('public', 'public', 'CREATE')").fetchone()[0]


def test_security_definer_functions_pin_their_search_path(db):
    rows = db.execute("SELECT n.nspname || '.' || p.proname, p.proconfig FROM pg_proc p JOIN pg_namespace n "
                      "ON n.oid = p.pronamespace WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', "
                      "'information_schema')").fetchall()
    assert rows and all(cfg and any(c.startswith("search_path=") for c in cfg) for _, cfg in rows), rows


def test_a_tampered_audit_row_is_found(db):
    """Someone with owner rights edits history: the chain check names the first row that no longer matches.
    Runs in a transaction that is rolled back, so the real log is untouched."""
    with db.transaction(force_rollback=True):
        db.execute("ALTER TABLE ops.audit_log DISABLE TRIGGER USER")             # the owner's way around append-only
        db.execute("DELETE FROM ops.audit_log")
        ids = []
        for i in range(3):
            db.execute("SELECT ops.append_audit('USER', 'pat@x.example', %s, 'case', '1', NULL, '{}'::jsonb)",
                       (f"STEP_{i}",))
            ids.append(db.execute("SELECT max(id) FROM ops.audit_log").fetchone()[0])
        assert db.execute("SELECT ops.verify_audit()").fetchone()[0] is None
        db.execute("UPDATE ops.audit_log SET actor_id = 'someone-else@x.example' WHERE id = %s", (ids[1],))
        assert db.execute("SELECT ops.verify_audit()").fetchone()[0] == ids[1]
        db.execute("UPDATE ops.audit_log SET actor_id = 'pat@x.example' WHERE id = %s", (ids[1],))
        db.execute("DELETE FROM ops.audit_log WHERE id = %s", (ids[1],))      # removing a row breaks the next one
        assert db.execute("SELECT ops.verify_audit()").fetchone()[0] == ids[2]
