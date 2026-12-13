"""Grants the action service needs: read approvals, mark outbox rows sent; dashboard API records approvals.

Revision ID: 0003_action_grants
Revises: 0002_embeddings_384
Create Date: 2026-12-13
"""
from alembic import op

revision = "0003_action_grants"
down_revision = "0002_embeddings_384"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT SELECT ON hitl.approvals TO svc_action")
    op.execute("GRANT SELECT, UPDATE ON outbound.email_outbox TO svc_action")
    op.execute("GRANT SELECT, INSERT ON hitl.approvals, hitl.approval_tokens TO app_api")


def downgrade() -> None:
    op.execute("REVOKE SELECT, INSERT ON hitl.approvals, hitl.approval_tokens FROM app_api")
    op.execute("REVOKE SELECT, UPDATE ON outbound.email_outbox FROM svc_action")
    op.execute("REVOKE SELECT ON hitl.approvals FROM svc_action")
