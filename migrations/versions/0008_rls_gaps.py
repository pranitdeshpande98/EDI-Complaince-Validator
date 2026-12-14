"""Row-level security on three customer tables that lacked it, and no direct writes to the audit log
(both found by the 6c database security tests).

cases.evidence_links (read by app_api and agent_judge), master.customer_condition_settings and master.ship_tos
(read by agent_root_cause) carried customer_id but no policy, so those roles could read every customer's rows.
Every reader and writer already runs scoped to one customer, so nothing else changes.

Every app role could also INSERT into ops.audit_log directly, bypassing ops.append_audit and its hash chain.
Only the SECURITY DEFINER function writes there, so the direct grants are revoked; a forged row would have been
caught by ops.verify_audit, now it cannot be written at all.

Tables with customer_id that stay without RLS, and why, are listed in tests/test_db_security.py.

Revision ID: 0008_rls_gaps
Revises: 0007_access
"""
from alembic import op

revision = "0008_rls_gaps"
down_revision = "0007_access"
branch_labels = None
depends_on = None

TABLES = ["cases.evidence_links", "master.customer_condition_settings", "master.ship_tos"]
ROLES = ("app_api, svc_orchestrator, svc_action, svc_ingest, svc_indexer, svc_notify, agent_root_cause, agent_judge, "
         "agent_comms, agent_sheet_review, agent_chat")


def upgrade() -> None:
    for t in TABLES:
        op.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} FORCE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY p_customer ON {t} USING (iam.allowed(customer_id))")
    op.execute(f"REVOKE INSERT, UPDATE, DELETE ON ops.audit_log FROM {ROLES}")


def downgrade() -> None:
    op.execute("GRANT INSERT ON ops.audit_log TO app_api, svc_orchestrator, svc_action, svc_ingest, svc_indexer, "
               "agent_root_cause, agent_judge, agent_comms, agent_sheet_review")
    for t in TABLES:
        op.execute(f"DROP POLICY IF EXISTS p_customer ON {t}")
        op.execute(f"ALTER TABLE {t} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {t} DISABLE ROW LEVEL SECURITY")
