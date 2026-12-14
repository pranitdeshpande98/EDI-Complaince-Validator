"""Phase 5c: daily digest, per-case chat, trace ids.

- iam.user_roles is filled from the token at each sign-in, so a batch job (the digest) knows a person's roles
  as of their last sign-in. Keycloak stays the source of truth.
- ops.digests: one digest per person per day (rerunning the job sends nothing twice).
- cases.chat_messages: questions about a case and the answers, visible to everyone who may see the case.
- agent_chat: the chat agent's tools read one case under this role, limited by row-level security.
- svc_notify: the digest job reads the user list and records what it sent.

Revision ID: 0005_digest_chat_tracing
Revises: 0004_api_and_orchestrator
Create Date: 2026-12-13
"""
from alembic import op

revision = "0005_digest_chat_tracing"
down_revision = "0004_api_and_orchestrator"
branch_labels = None
depends_on = None

AUDIT_FN = "ops.append_audit(text,text,text,text,text,text,jsonb)"


def upgrade() -> None:
    op.execute("""
    DO $$
    DECLARE r text;
    BEGIN
      FOREACH r IN ARRAY ARRAY['agent_chat','svc_notify'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
          EXECUTE format('CREATE ROLE %I NOLOGIN', r);
        END IF;
      END LOOP;
    END $$;
    """)
    op.execute(f"""
    -- roles as of the last sign-in
    GRANT INSERT, DELETE ON iam.user_roles TO app_api;

    -- chat
    CREATE TABLE cases.chat_messages (
      message_id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      case_id       uuid NOT NULL REFERENCES cases.cases ON DELETE CASCADE,
      customer_id   text NOT NULL,
      user_id       uuid NOT NULL REFERENCES iam.users,
      role          text NOT NULL CHECK (role IN ('USER','ASSISTANT')),
      content       text NOT NULL,
      numbers_ok    boolean,
      sources       jsonb NOT NULL DEFAULT '[]'::jsonb,
      agent_run_id  uuid,
      created_at    timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX ix_chat_case ON cases.chat_messages (case_id, created_at);
    ALTER TABLE cases.chat_messages ENABLE ROW LEVEL SECURITY;
    ALTER TABLE cases.chat_messages FORCE ROW LEVEL SECURITY;
    CREATE POLICY p_customer ON cases.chat_messages USING (iam.allowed(customer_id));
    GRANT SELECT, INSERT ON cases.chat_messages TO app_api;

    ALTER TABLE ops.agent_runs DROP CONSTRAINT agent_runs_agent_check;
    ALTER TABLE ops.agent_runs ADD CONSTRAINT agent_runs_agent_check
      CHECK (agent IN ('ROOT_CAUSE','SHEET_REVIEW','COMMS','JUDGE','CHAT'));

    GRANT USAGE ON SCHEMA cases, hitl, master, iam TO agent_chat;
    GRANT SELECT ON cases.cases, cases.case_lines, cases.diagnoses, cases.case_transitions, cases.decisions,
                    hitl.questions, hitl.answers, master.materials, master.customers
      TO agent_chat;
    GRANT SELECT (user_id, display_name) ON iam.users TO agent_chat;   -- names on decisions, never e-mails

    -- digest
    CREATE TABLE ops.digests (
      user_id      uuid NOT NULL REFERENCES iam.users,
      digest_date  date NOT NULL,
      sent_at      timestamptz NOT NULL DEFAULT now(),
      summary      jsonb NOT NULL,
      PRIMARY KEY (user_id, digest_date)
    );
    GRANT USAGE ON SCHEMA iam, ops TO svc_notify;
    GRANT SELECT ON iam.users, iam.user_roles, iam.user_customers TO svc_notify;
    GRANT SELECT, INSERT ON ops.digests TO svc_notify;

    GRANT EXECUTE ON FUNCTION {AUDIT_FN} TO agent_chat, svc_notify;
    GRANT USAGE ON ALL SEQUENCES IN SCHEMA ops TO svc_notify;
    """)


def downgrade() -> None:
    op.execute(f"""
    REVOKE EXECUTE ON FUNCTION {AUDIT_FN} FROM agent_chat, svc_notify;
    DROP TABLE ops.digests;
    DROP TABLE cases.chat_messages;
    DELETE FROM ops.agent_runs WHERE agent = 'CHAT';
    ALTER TABLE ops.agent_runs DROP CONSTRAINT agent_runs_agent_check;
    ALTER TABLE ops.agent_runs ADD CONSTRAINT agent_runs_agent_check
      CHECK (agent IN ('ROOT_CAUSE','SHEET_REVIEW','COMMS','JUDGE'));
    REVOKE INSERT, DELETE ON iam.user_roles FROM app_api;
    REVOKE ALL ON ALL TABLES IN SCHEMA cases, hitl, master, iam, ops FROM agent_chat, svc_notify;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops FROM svc_notify;
    REVOKE ALL ON SCHEMA cases, hitl, master, iam, ops FROM agent_chat, svc_notify;
    -- roles belong to the whole server: keep one another database still uses
    DO $$ BEGIN DROP ROLE IF EXISTS agent_chat; EXCEPTION WHEN dependent_objects_still_exist THEN RAISE NOTICE 'role agent_chat kept: another database on this server still uses it'; END $$;
    DO $$ BEGIN DROP ROLE IF EXISTS svc_notify; EXCEPTION WHEN dependent_objects_still_exist THEN RAISE NOTICE 'role svc_notify kept: another database on this server still uses it'; END $$;
    """)
