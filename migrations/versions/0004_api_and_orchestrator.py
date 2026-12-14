"""Phase 5: dashboard API and workflow roles, reviewer decisions, memory embedding size, checkpointer schema.

- svc_orchestrator: runs the case workflow (writes cases, lines, diagnoses, questions, checkpoints)
- app_api: the dashboard API (reads cases for the user's customers; records answers and decisions)
- cases.decisions: what the reviewer chose, versus what the agent recommended, and why
- email drafts keep their policy checks and what the agent left out of the reviewer's note
- memory embeddings use the 384-dimension embedder
- graph schema: LangGraph Postgres checkpointer tables (one thread per case)

Revision ID: 0004_api_and_orchestrator
Revises: 0003_action_grants
Create Date: 2026-12-13
"""
from alembic import op

revision = "0004_api_and_orchestrator"
down_revision = "0003_action_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    DO $$ BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'svc_orchestrator') THEN
        CREATE ROLE svc_orchestrator NOLOGIN;
      END IF;
    END $$;
    """)
    op.execute("""
    INSERT INTO iam.roles VALUES
      ('SALES_REP','Sales representative'), ('PRICING_MGR','Pricing manager'), ('AR_ANALYST','AR analyst'),
      ('EDI_IT','EDI / IT'), ('ADMIN','Administrator')
    ON CONFLICT DO NOTHING;
    -- $ approval limits (NULL = unlimited); the action service enforces the same table
    INSERT INTO iam.role_limits VALUES
      ('SALES_REP','SEND_EMAIL',5000), ('SALES_REP','PRICE_CONCLUSION',5000), ('SALES_REP','CLEAR_INVOICE',1000),
      ('PRICING_MGR','SEND_EMAIL',NULL), ('PRICING_MGR','PRICE_CONCLUSION',NULL), ('PRICING_MGR','APPROVE_SHEET',NULL),
      ('PRICING_MGR','CLEAR_INVOICE',NULL), ('PRICING_MGR','WRITE_MEMORY',NULL),
      ('PRICING_MGR','MARK_MAPPING_ERROR',NULL),
      ('AR_ANALYST','CLEAR_INVOICE',25000), ('AR_ANALYST','PRICE_CONCLUSION',25000),
      ('EDI_IT','MARK_MAPPING_ERROR',NULL), ('EDI_IT','WRITE_MEMORY',NULL),
      ('ADMIN','WRITE_MEMORY',NULL)
    ON CONFLICT DO NOTHING;
    """)
    op.execute("""
    CREATE TABLE cases.decisions (
      decision_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      case_id            uuid NOT NULL REFERENCES cases.cases,
      customer_id        text NOT NULL,
      user_id            uuid NOT NULL REFERENCES iam.users,
      decision           text NOT NULL CHECK (decision IN ('CONTACT_CUSTOMER','RELEASE_AS_IS','FIX_PRICE_SHEET',
                                                           'FIX_CLEO_MAP','REPRICE_ORDER','NO_ACTION')),
      recommended_action text,
      reason             text,
      remember           boolean NOT NULL DEFAULT false,
      decided_at         timestamptz NOT NULL DEFAULT now()
    );
    ALTER TABLE cases.decisions ENABLE ROW LEVEL SECURITY;
    ALTER TABLE cases.decisions FORCE ROW LEVEL SECURITY;
    CREATE POLICY p_customer ON cases.decisions USING (iam.allowed(customer_id));
    """)
    op.execute("""
    ALTER TABLE outbound.email_drafts ADD COLUMN policy_checks jsonb NOT NULL DEFAULT '[]'::jsonb;
    ALTER TABLE outbound.email_drafts ADD COLUMN left_out jsonb NOT NULL DEFAULT '[]'::jsonb;
    ALTER TABLE outbound.email_drafts ADD COLUMN reviewer_note text;
    ALTER TABLE cases.diagnoses ADD COLUMN detail jsonb NOT NULL DEFAULT '{}'::jsonb;  -- evidence, numbers, runs
    -- everything the root-cause agent needs for this line (built by the loader, so the API never re-parses
    -- files); Comms cannot read it: its view exposes only approved fields
    ALTER TABLE cases.case_lines ADD COLUMN agent_input jsonb;
    ALTER TABLE cases.case_lines ADD COLUMN line_no int;
    ALTER TABLE cases.cases ADD COLUMN po_date date;
    -- Comms still sees no cost and no reasoning; it gains the names it needs to write a polite email
    CREATE OR REPLACE VIEW outbound.v_comms_case WITH (security_barrier) AS
    SELECT c.case_id, c.customer_id, c.case_ref, c.po_number, c.ship_to_id, c.requested_ship_date,
           cl.material, cl.qty, cl.uom, cl.customer_net, cl.expected_net,
           d.recommended_action, d.categories,
           c.po_date, cu.name AS customer_name, cu.partner_id, m.description AS material_description, cl.case_line_id
    FROM cases.cases c
    JOIN cases.case_lines cl ON cl.case_id = c.case_id
    JOIN cases.diagnoses  d  ON d.case_line_id = cl.case_line_id AND d.status = 'APPROVED'
    JOIN master.customers cu ON cu.customer_id = c.customer_id
    LEFT JOIN master.materials m ON m.material = cl.material
    -- the view runs with its owner's rights, and a superuser owner bypasses row-level security, so the
    -- customer filter is explicit here (evaluated against the caller's app.customer_ids)
    WHERE iam.allowed(c.customer_id);
    """)
    op.execute("""
    DROP INDEX IF EXISTS memory.ix_memory_hnsw;
    ALTER TABLE memory.memory_items ALTER COLUMN embedding TYPE vector(384) USING NULL;
    CREATE INDEX ix_memory_hnsw ON memory.memory_items USING hnsw (embedding vector_cosine_ops);
    CREATE SCHEMA IF NOT EXISTS graph;
    ALTER TABLE hitl.approvals ADD COLUMN approver_roles text[];
    """)
    # Audit appends and checks run inside the database: roles may call these functions but cannot read the
    # log (it has no customer filter). The hash covers the previous hash and the row's content.
    op.execute("""
    CREATE FUNCTION ops.audit_digest(prev text, a_type text, a_id text, act text, e_type text, e_id text,
                                     cust text, det jsonb) RETURNS text LANGUAGE sql IMMUTABLE AS $$
      SELECT encode(sha256(convert_to(concat_ws('|', coalesce(prev,''), a_type, a_id, act, e_type, e_id,
                                                coalesce(cust,''), det::text), 'UTF8')), 'hex')
    $$;
    CREATE FUNCTION ops.append_audit(a_type text, a_id text, act text, e_type text, e_id text, cust text,
                                     det jsonb) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = ops, pg_temp AS $$
    DECLARE prev text; h text;
    BEGIN
      PERFORM pg_advisory_xact_lock(7204431);
      SELECT hash INTO prev FROM ops.audit_log ORDER BY id DESC LIMIT 1;
      h := ops.audit_digest(prev, a_type, a_id, act, e_type, e_id, cust, det);
      INSERT INTO ops.audit_log (actor_type, actor_id, action, entity_type, entity_id, customer_id, details,
                                 prev_hash, hash)
      VALUES (a_type, a_id, act, e_type, e_id, cust, det, prev, h);
      RETURN h;
    END $$;
    CREATE FUNCTION ops.verify_audit() RETURNS bigint
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = ops, pg_temp AS $$
    DECLARE r record; prev text := NULL;
    BEGIN
      FOR r IN SELECT * FROM ops.audit_log ORDER BY id LOOP
        IF r.prev_hash IS DISTINCT FROM prev OR r.hash <> ops.audit_digest(prev, r.actor_type, r.actor_id, r.action,
             r.entity_type, r.entity_id, r.customer_id, r.details) THEN
          RETURN r.id;
        END IF;
        prev := r.hash;
      END LOOP;
      RETURN NULL;
    END $$;
    REVOKE ALL ON FUNCTION ops.append_audit(text,text,text,text,text,text,jsonb), ops.verify_audit() FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ops.append_audit(text,text,text,text,text,text,jsonb)
      TO svc_ingest, svc_indexer, svc_orchestrator, svc_action, app_api, agent_root_cause, agent_sheet_review,
         agent_comms, agent_judge;
    GRANT EXECUTE ON FUNCTION ops.verify_audit() TO app_api;
    """)
    op.execute("""
    GRANT USAGE, CREATE ON SCHEMA graph TO svc_orchestrator;
    GRANT USAGE ON SCHEMA ingest, master, pricing, kb, cases, memory, outbound, hitl, ops, iam
      TO svc_orchestrator, app_api, svc_ingest;
    GRANT USAGE ON SCHEMA iam TO svc_action;

    -- master-data sync (from SAP exports) runs as svc_ingest
    GRANT SELECT, INSERT, UPDATE ON master.partners, master.customers, master.ship_tos, master.materials,
                                    master.customer_contacts, ingest.files, pricing.price_sheets
      TO svc_ingest;

    -- the workflow
    GRANT SELECT, INSERT, UPDATE ON cases.cases, cases.case_lines, cases.diagnoses, cases.judge_verdicts,
                                    cases.sheet_findings, hitl.questions
      TO svc_orchestrator;
    GRANT SELECT, INSERT ON cases.case_transitions, cases.evidence_links TO svc_orchestrator;
    GRANT SELECT ON master.customers, master.ship_tos, master.materials, master.customer_contacts,
                    pricing.price_sheets, memory.memory_items, hitl.answers, cases.decisions
      TO svc_orchestrator;
    GRANT SELECT, INSERT, UPDATE ON outbound.email_drafts TO agent_comms;
    GRANT SELECT ON outbound.v_comms_case TO agent_comms;

    -- the dashboard API (row-level security limits every read to the user's customers)
    GRANT SELECT ON cases.cases, cases.case_lines, cases.diagnoses, cases.evidence_links, cases.judge_verdicts,
                    cases.sheet_findings, cases.case_transitions, cases.decisions,
                    hitl.questions, hitl.answers, hitl.approvals,
                    outbound.email_drafts, outbound.email_outbox, memory.memory_items,
                    master.customers, master.ship_tos, master.materials, master.customer_contacts, master.partners,
                    pricing.price_sheets, kb.documents,
                    iam.users, iam.user_roles, iam.user_customers, iam.roles, iam.role_limits
      TO app_api;
    GRANT INSERT ON hitl.answers, cases.decisions, cases.case_transitions, memory.memory_items, iam.users
      TO app_api;
    GRANT UPDATE (external_sub, display_name) ON iam.users TO app_api;   -- first login claims a pending user
    GRANT UPDATE (status, case_type, assigned_user, updated_at, lock_version, closed_at, waiting_since)
      ON cases.cases TO app_api;
    GRANT UPDATE (status) ON hitl.questions, cases.sheet_findings, outbound.email_drafts TO app_api;
    GRANT UPDATE (status, valid_to) ON memory.memory_items TO app_api;
    GRANT SELECT, UPDATE ON memory.memory_items TO svc_action;
    -- the action service carries out approved decisions
    GRANT SELECT ON cases.cases, cases.case_lines, cases.diagnoses, master.customer_contacts, master.customers
      TO svc_action;
    GRANT UPDATE (status, updated_at, closed_at) ON cases.cases TO svc_action;
    GRANT UPDATE (status) ON cases.diagnoses TO svc_action;
    GRANT INSERT ON cases.case_transitions TO svc_action;
    GRANT UPDATE (status, approved_by, approved_at) ON pricing.price_sheets TO svc_action;
    GRANT INSERT ON ops.audit_log, ops.agent_runs, ops.tool_calls TO svc_orchestrator;
    GRANT USAGE ON ALL SEQUENCES IN SCHEMA ops, cases TO svc_orchestrator, app_api, svc_action, svc_ingest,
      agent_root_cause, agent_sheet_review, agent_comms, agent_judge;
    """)


def downgrade() -> None:
    op.execute("""
    REVOKE ALL ON ALL TABLES IN SCHEMA cases, hitl, outbound, memory, master, pricing, kb, iam, ops, ingest
      FROM svc_orchestrator;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops, cases FROM svc_orchestrator;
    REVOKE ALL ON SCHEMA graph, ingest, master, pricing, kb, cases, memory, outbound, hitl, ops, iam
      FROM svc_orchestrator;
    DROP SCHEMA IF EXISTS graph CASCADE;
    DROP FUNCTION ops.verify_audit();
    DROP FUNCTION ops.append_audit(text,text,text,text,text,text,jsonb);
    DROP FUNCTION ops.audit_digest(text,text,text,text,text,text,text,jsonb);
    ALTER TABLE hitl.approvals DROP COLUMN approver_roles;
    DROP TABLE cases.decisions;
    ALTER TABLE outbound.email_drafts DROP COLUMN policy_checks, DROP COLUMN left_out, DROP COLUMN reviewer_note;
    ALTER TABLE cases.diagnoses DROP COLUMN detail;
    DROP VIEW outbound.v_comms_case;
    CREATE VIEW outbound.v_comms_case WITH (security_barrier) AS
    SELECT c.case_id, c.customer_id, c.case_ref, c.po_number, c.ship_to_id, c.requested_ship_date,
           cl.material, cl.qty, cl.uom, cl.customer_net, cl.expected_net, d.recommended_action, d.categories
    FROM cases.cases c
    JOIN cases.case_lines cl ON cl.case_id = c.case_id
    JOIN cases.diagnoses  d  ON d.case_line_id = cl.case_line_id AND d.status = 'APPROVED';
    GRANT SELECT ON outbound.v_comms_case TO agent_comms;
    ALTER TABLE cases.cases DROP COLUMN po_date;
    ALTER TABLE cases.case_lines DROP COLUMN agent_input, DROP COLUMN line_no;
    REVOKE ALL ON cases.cases, cases.case_lines, cases.diagnoses, cases.case_transitions, master.customer_contacts,
                  master.customers FROM svc_action;
    DROP INDEX IF EXISTS memory.ix_memory_hnsw;
    ALTER TABLE memory.memory_items ALTER COLUMN embedding TYPE vector(1024) USING NULL;
    CREATE INDEX ix_memory_hnsw ON memory.memory_items USING hnsw (embedding vector_cosine_ops);
    DO $$ BEGIN DROP ROLE IF EXISTS svc_orchestrator; EXCEPTION WHEN dependent_objects_still_exist THEN RAISE NOTICE 'role svc_orchestrator kept: another database on this server still uses it'; END $$;
    DELETE FROM iam.role_limits;
    -- back to the 0003 grants for app_api
    REVOKE ALL ON ALL TABLES IN SCHEMA cases, hitl, outbound, memory, master, pricing, kb, iam, ops FROM app_api;
    REVOKE ALL ON ALL SEQUENCES IN SCHEMA ops, cases FROM app_api;
    REVOKE USAGE ON SCHEMA iam FROM app_api, svc_action;
    GRANT SELECT, INSERT ON hitl.approvals, hitl.approval_tokens TO app_api;
    GRANT INSERT ON ops.audit_log, ops.agent_runs, ops.tool_calls TO app_api;
    REVOKE UPDATE ON memory.memory_items FROM svc_action;
    REVOKE SELECT ON memory.memory_items, ops.audit_log FROM svc_action;
    REVOKE UPDATE ON pricing.price_sheets FROM svc_action;
    REVOKE SELECT, UPDATE ON outbound.email_drafts FROM agent_comms;
    GRANT INSERT ON outbound.email_drafts TO agent_comms;

    REVOKE ALL ON master.partners, master.customers, master.ship_tos, master.materials, master.customer_contacts,
                  ingest.files, pricing.price_sheets FROM svc_ingest;
    """)
