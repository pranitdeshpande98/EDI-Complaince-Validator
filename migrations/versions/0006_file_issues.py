"""Phase 6a: files a person must decide on (routing and document problems).

The router and the document loader write each problem to quarantine/<issue>.json; the loader copies it here
(svc_ingest) so the dashboard can show it. A person with EDI_IT or ADMIN decides (app_api); the loader carries
out the decision on its next run (svc_ingest) and records the result. No customer column: these are files
whose customer is unknown or in question, so access is by role, and the dashboard never shows file contents.

Revision ID: 0006_file_issues
Revises: 0005_digest_chat_tracing
Create Date: 2026-12-13
"""
from alembic import op

revision = "0006_file_issues"
down_revision = "0005_digest_chat_tracing"
branch_labels = None
depends_on = None

AUDIT_FN = "ops.append_audit(text,text,text,text,text,text,jsonb)"


def upgrade() -> None:
    op.execute(f"""
    CREATE TABLE ops.file_issues (
      issue_id          text PRIMARY KEY,
      kind              text NOT NULL CHECK (kind IN ('EDI','DOCUMENT')),
      file_name         text NOT NULL,
      sha256            text NOT NULL,
      received_at       timestamptz,
      reason_code       text NOT NULL,
      reason            text NOT NULL,
      detail            text,
      partner_id        text,
      partner_name      text,
      po_number         text,
      bill_to_duns      text,
      ship_to_duns      text,
      candidates        jsonb NOT NULL DEFAULT '[]'::jsonb,
      options           text[] NOT NULL,
      status            text NOT NULL DEFAULT 'OPEN' CHECK (status IN
                          ('OPEN','DECIDED','WAITING_FOR_RESEND','ASSIGNED','RETRIED','REJECTED')),
      decision          text CHECK (decision IN ('ASSIGN_CUSTOMER','RETRY','RESEND_REQUESTED','REJECT')),
      decision_customer text,
      note              text,
      decided_by        uuid REFERENCES iam.users,
      decided_at        timestamptz,
      applied_at        timestamptz,
      created_at        timestamptz NOT NULL DEFAULT now(),
      updated_at        timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX ix_file_issues_status ON ops.file_issues (status, created_at);

    GRANT USAGE ON SCHEMA ops TO svc_ingest, app_api;
    GRANT SELECT, INSERT, UPDATE ON ops.file_issues TO svc_ingest;
    GRANT SELECT ON ops.file_issues TO app_api;
    GRANT UPDATE (status, decision, decision_customer, note, decided_by, decided_at, applied_at, updated_at)
      ON ops.file_issues TO app_api;
    GRANT EXECUTE ON FUNCTION {AUDIT_FN} TO svc_ingest;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE ops.file_issues;")
