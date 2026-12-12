-- =====================================================================
-- EDI Price-Compliance System — Data Model (PostgreSQL 16 + pgvector)
-- v1 — applied by migrations/versions/0001_initial.py
-- =====================================================================
-- Conventions
--   * Every business table carries customer_id  -> Row-Level Security
--   * Money: numeric(14,4); qty: numeric(14,3)
--   * Timestamps: timestamptz (UTC); business dates: date
--   * Embedding dimension 1024 is a placeholder (depends on chosen model)
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SCHEMA iam;      -- users, roles, customer assignment
CREATE SCHEMA master;   -- partners, customers, ship-tos, EDPAR, materials, config
CREATE SCHEMA ingest;   -- files, parsed EDI, SAP exports
CREATE SCHEMA pricing;  -- price sheets (Excel)
CREATE SCHEMA kb;       -- documents + chunks for RAG
CREATE SCHEMA cases;    -- cases, diagnoses, evidence, verdicts, findings
CREATE SCHEMA hitl;     -- questions, answers, approvals, tokens
CREATE SCHEMA outbound; -- email drafts + outbox
CREATE SCHEMA memory;   -- long-term memory
CREATE SCHEMA ops;      -- jobs queue, agent runs, tool calls, audit

-- =====================================================================
-- IAM
-- =====================================================================
CREATE TABLE iam.users (
  user_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  external_sub  text UNIQUE NOT NULL,          -- Keycloak subject
  email         text UNIQUE NOT NULL,
  display_name  text NOT NULL,
  is_active     boolean NOT NULL DEFAULT true,
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE iam.roles (
  role_code   text PRIMARY KEY,   -- SALES_REP, PRICING_MGR, AR_ANALYST, EDI_IT, ADMIN
  description text NOT NULL
);

CREATE TABLE iam.user_roles (
  user_id   uuid REFERENCES iam.users ON DELETE CASCADE,
  role_code text REFERENCES iam.roles,
  PRIMARY KEY (user_id, role_code)
);

CREATE TABLE iam.role_limits (       -- $ approval limits per role
  role_code        text REFERENCES iam.roles,
  action_type      text NOT NULL,
  max_amount_usd   numeric(14,2),     -- NULL = unlimited
  PRIMARY KEY (role_code, action_type)
);

-- =====================================================================
-- MASTER DATA
-- =====================================================================
CREATE TABLE master.partners (                -- one per trading partner (ISA)
  partner_id    text PRIMARY KEY,
  name          text NOT NULL,
  isa_qualifier text NOT NULL,
  isa_id        text NOT NULL,
  gs_id         text,
  doc_type      text NOT NULL CHECK (doc_type IN ('850','875')),
  x12_version   text NOT NULL,
  is_active     boolean NOT NULL DEFAULT true,
  UNIQUE (isa_qualifier, isa_id)
);

CREATE TABLE master.customers (               -- SAP sold-to / bill-to (KNA1)
  customer_id   text PRIMARY KEY,             -- SAP KUNNR
  partner_id    text NOT NULL REFERENCES master.partners,
  name          text NOT NULL,
  is_active     boolean NOT NULL DEFAULT true
);

CREATE TABLE iam.user_customers (             -- ABAC: which customers a user sees
  user_id     uuid REFERENCES iam.users ON DELETE CASCADE,
  customer_id text REFERENCES master.customers,
  PRIMARY KEY (user_id, customer_id)
);

CREATE TABLE master.ship_tos (                -- KNVP / KNA1
  ship_to_id  text PRIMARY KEY,               -- SAP KUNNR (ship-to)
  customer_id text NOT NULL REFERENCES master.customers,
  name        text NOT NULL,
  city        text,
  state       text
);

CREATE TABLE master.edpar (                   -- DUNS -> SAP customer/ship-to
  external_id     text NOT NULL,              -- DUNS / DUNS+4
  id_qualifier    text NOT NULL,              -- '1' DUNS, '9' DUNS+4
  partner_function text NOT NULL CHECK (partner_function IN ('BT','ST','SO')),
  sap_number      text NOT NULL,
  customer_id     text NOT NULL REFERENCES master.customers,
  PRIMARY KEY (external_id, id_qualifier, partner_function)
);

CREATE TABLE master.materials (               -- MARA
  material   text PRIMARY KEY,
  description text NOT NULL,
  base_uom   text NOT NULL,
  gtin       text UNIQUE
);

CREATE TABLE master.uom_conversions (         -- MARM
  material   text REFERENCES master.materials,
  alt_uom    text NOT NULL,
  numerator  numeric(14,4) NOT NULL,          -- base units per alt unit
  denominator numeric(14,4) NOT NULL DEFAULT 1,
  PRIMARY KEY (material, alt_uom)
);

CREATE TABLE master.customer_materials (      -- KNMT
  customer_id   text REFERENCES master.customers,
  customer_item text NOT NULL,
  material      text NOT NULL REFERENCES master.materials,
  PRIMARY KEY (customer_id, customer_item)
);

CREATE TABLE master.customer_contacts (
  contact_id  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_id text NOT NULL REFERENCES master.customers,
  name        text NOT NULL,
  email       text NOT NULL,
  contact_role text NOT NULL,                 -- BUYER, AP, CATEGORY_MGR
  is_approved boolean NOT NULL DEFAULT false  -- only approved contacts can receive email
);

CREATE TABLE master.condition_types (         -- ZOKG, ZOKF, ZOKT, F340, C310, A260, D240
  condition_code text PRIMARY KEY,
  description    text NOT NULL,
  category       text NOT NULL CHECK (category IN ('BASE','FREIGHT','TARIFF','ALLOWANCE')),
  sign           smallint NOT NULL CHECK (sign IN (-1, 1)),
  keyed_by_ship_to boolean NOT NULL DEFAULT false,
  applicability  jsonb NOT NULL DEFAULT '{}'::jsonb  -- e.g. {"requires_pickup": true}
);

CREATE TABLE master.customer_condition_settings ( -- off-invoice vs bill-back override
  customer_id    text REFERENCES master.customers,
  condition_code text REFERENCES master.condition_types,
  settlement     text NOT NULL CHECK (settlement IN ('OFF_INVOICE','BILL_BACK')),
  PRIMARY KEY (customer_id, condition_code)
);

CREATE TABLE master.partner_configs (         -- versioned YAML-derived configs
  partner_id  text REFERENCES master.partners,
  version     int NOT NULL,
  config      jsonb NOT NULL,
  is_current  boolean NOT NULL DEFAULT false,
  created_by  uuid REFERENCES iam.users,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (partner_id, version)
);
CREATE UNIQUE INDEX ux_partner_config_current
  ON master.partner_configs (partner_id) WHERE is_current;

CREATE TABLE master.customer_config (         -- thresholds, timeouts, templates
  customer_id text REFERENCES master.customers,
  version     int NOT NULL,
  config      jsonb NOT NULL,
  is_current  boolean NOT NULL DEFAULT false,
  created_by  uuid REFERENCES iam.users,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (customer_id, version)
);
CREATE UNIQUE INDEX ux_customer_config_current
  ON master.customer_config (customer_id) WHERE is_current;

-- =====================================================================
-- INGEST: files, parsed EDI, SAP exports
-- =====================================================================
CREATE TABLE ingest.files (
  file_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  storage_uri text NOT NULL,                  -- local path now, s3:// later
  sha256      text NOT NULL UNIQUE,           -- idempotency: same file twice = ignored
  file_type   text NOT NULL CHECK (file_type IN
               ('EDI_850','EDI_875','SAP_BLOCKED','SAP_BILLING','SAP_MASTER','PRICE_SHEET')),
  customer_id text REFERENCES master.customers, -- NULL until resolved
  status      text NOT NULL CHECK (status IN
               ('RECEIVED','PARSED','QUARANTINED','FAILED')),
  error       text,
  received_at timestamptz NOT NULL DEFAULT now(),
  parsed_at   timestamptz
);

CREATE TABLE ingest.edi_po_headers (
  po_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  file_id        uuid NOT NULL REFERENCES ingest.files,
  partner_id     text NOT NULL REFERENCES master.partners,
  customer_id    text NOT NULL REFERENCES master.customers,
  ship_to_id     text REFERENCES master.ship_tos,   -- NULL = unknown DUNS -> escalate
  bill_to_duns   text,
  ship_to_duns   text,
  po_number      text NOT NULL,
  po_version     int  NOT NULL DEFAULT 1,
  po_date        date NOT NULL,
  is_pickup      boolean NOT NULL DEFAULT false,
  isa_control    text, gs_control text, st_control text,
  partner_config_version int NOT NULL,
  received_at    timestamptz NOT NULL,
  UNIQUE (customer_id, po_number, po_version)
);

CREATE TABLE ingest.edi_po_lines (
  po_line_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  po_id           uuid NOT NULL REFERENCES ingest.edi_po_headers ON DELETE CASCADE,
  customer_id     text NOT NULL REFERENCES master.customers,
  line_no         text NOT NULL,
  product_qualifier text,                     -- UP, UK, VN, IN ...
  product_id      text,
  material        text REFERENCES master.materials,  -- resolved via KNMT/GTIN
  qty             numeric(14,3) NOT NULL,
  partner_uom     text NOT NULL,
  sap_uom         text,                       -- mapped via partner config
  unit_price      numeric(14,4),
  price_basis     text,
  UNIQUE (po_id, line_no)
);

CREATE TABLE ingest.edi_allowances (
  allowance_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  po_id          uuid NOT NULL REFERENCES ingest.edi_po_headers ON DELETE CASCADE,
  po_line_id     uuid REFERENCES ingest.edi_po_lines ON DELETE CASCADE, -- NULL = header level
  customer_id    text NOT NULL REFERENCES master.customers,
  partner_code   text NOT NULL,               -- code as sent (SAC02 / G72)
  condition_code text REFERENCES master.condition_types,  -- mapped
  amount         numeric(14,4) NOT NULL,
  amount_type    text NOT NULL CHECK (amount_type IN ('RATE_PER_UOM','TOTAL')),
  uom            text
);

CREATE TABLE ingest.sap_blocked_lines (
  id                  bigserial PRIMARY KEY,
  file_id             uuid NOT NULL REFERENCES ingest.files,
  snapshot_at         timestamptz NOT NULL,
  customer_id         text NOT NULL REFERENCES master.customers,
  sales_order         text NOT NULL,
  item                text NOT NULL,
  customer_po         text NOT NULL,
  po_date             date,
  ship_to_id          text REFERENCES master.ship_tos,
  order_created_at    timestamptz NOT NULL,
  pricing_date        date NOT NULL,
  material            text NOT NULL REFERENCES master.materials,
  customer_material   text,
  gtin                text,
  order_qty           numeric(14,3) NOT NULL,
  sales_uom           text NOT NULL,
  net_price           numeric(14,4) NOT NULL,
  customer_expected_price numeric(14,4),      -- price the IDoc carried (EDI1), after the Cleo map
  price_unit          numeric(10,3) NOT NULL DEFAULT 1,
  price_uom           text NOT NULL,
  net_value           numeric(14,2) NOT NULL,
  currency            text NOT NULL,
  delivery_block      text NOT NULL,
  shipping_condition  text,                   -- VSBED: pickup vs delivered
  requested_ship_date date,
  idoc_number         text,
  manual_price_change boolean NOT NULL DEFAULT false,
  UNIQUE (file_id, sales_order, item)
);
CREATE INDEX ix_blocked_match ON ingest.sap_blocked_lines (customer_id, customer_po);

CREATE TABLE ingest.sap_billing_lines (
  id                bigserial PRIMARY KEY,
  file_id           uuid NOT NULL REFERENCES ingest.files,
  snapshot_at       timestamptz NOT NULL,
  customer_id       text NOT NULL REFERENCES master.customers,
  sales_order       text NOT NULL,
  item              text NOT NULL,
  customer_po       text NOT NULL,
  delivery          text NOT NULL,
  goods_issue_date  date,
  billing_doc       text,
  billing_date      date,
  billed_qty        numeric(14,3) NOT NULL,
  uom               text NOT NULL,
  billed_net_price  numeric(14,4) NOT NULL,
  billed_net_value  numeric(14,2) NOT NULL,
  was_blocked       boolean NOT NULL,
  block_released_at timestamptz,
  released_by       text,
  UNIQUE (file_id, sales_order, item, delivery)
);

-- =====================================================================
-- PRICING (Sales Excel) — long format: new condition = config, not code
-- =====================================================================
CREATE TABLE pricing.price_sheets (
  sheet_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  file_id      uuid NOT NULL REFERENCES ingest.files,
  version      int NOT NULL UNIQUE,
  received_at  timestamptz NOT NULL,
  status       text NOT NULL CHECK (status IN
                ('RECEIVED','IN_REVIEW','APPROVED','REJECTED','SUPERSEDED')),
  uploaded_by  text,
  approved_by  uuid REFERENCES iam.users,
  approved_at  timestamptz
);

CREATE TABLE pricing.price_rows (
  row_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  sheet_id      uuid NOT NULL REFERENCES pricing.price_sheets ON DELETE CASCADE,
  source_row_no int NOT NULL,                 -- Excel row, for findings
  customer_id   text NOT NULL REFERENCES master.customers,
  ship_to_id    text REFERENCES master.ship_tos,   -- NULL = all ship-tos
  material      text NOT NULL REFERENCES master.materials,
  price_uom     text NOT NULL,
  currency      text NOT NULL,
  valid_from    date NOT NULL,
  valid_to      date NOT NULL,
  maintained_on timestamptz NOT NULL,         -- column, else file arrival time
  maintained_by text,
  change_reason text CHECK (change_reason IN
                ('TARIFF','FREIGHT','COST','AGREEMENT','PROMO','CORRECTION')),
  agreement_ref text,
  CHECK (valid_to >= valid_from)
);
CREATE INDEX ix_price_lookup
  ON pricing.price_rows (customer_id, material, ship_to_id, valid_from, valid_to);

CREATE TABLE pricing.price_row_conditions (
  row_id         uuid REFERENCES pricing.price_rows ON DELETE CASCADE,
  condition_code text REFERENCES master.condition_types,
  amount         numeric(14,4) NOT NULL,      -- per price_uom, always positive; sign from config
  PRIMARY KEY (row_id, condition_code)
);

-- =====================================================================
-- KNOWLEDGE BASE (RAG)
-- =====================================================================
CREATE TABLE kb.documents (
  doc_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_id     text REFERENCES master.customers,  -- NULL = common doc (tariffs, policy)
  doc_type        text NOT NULL CHECK (doc_type IN
                   ('PARTNER_GUIDE','AGREEMENT','DEAL_LETTER','PRICE_CHANGE_LETTER',
                    'TARIFF_NOTICE','FREIGHT_TABLE','POLICY')),
  title           text NOT NULL,
  storage_uri     text NOT NULL,
  sha256          text NOT NULL UNIQUE,
  version         int NOT NULL DEFAULT 1,
  effective_from  date,
  effective_to    date,
  supersedes_doc_id uuid REFERENCES kb.documents,
  status          text NOT NULL CHECK (status IN
                   ('PENDING','ACTIVE','SUPERSEDED','QUARANTINED')),
  injection_flag  boolean NOT NULL DEFAULT false,
  indexed_at      timestamptz
);

CREATE TABLE kb.doc_chunks (
  chunk_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  doc_id         uuid NOT NULL REFERENCES kb.documents ON DELETE CASCADE,
  customer_id    text REFERENCES master.customers,   -- copied from document (RLS)
  chunk_index    int NOT NULL,
  section_ref    text,                        -- e.g. "G72", "Clause 4.2"
  content        text NOT NULL,
  embedding      vector(1024) NOT NULL,
  effective_from date,
  effective_to   date,
  metadata       jsonb NOT NULL DEFAULT '{}'::jsonb,
  UNIQUE (doc_id, chunk_index)
);
CREATE INDEX ix_chunks_hnsw ON kb.doc_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ix_chunks_customer ON kb.doc_chunks (customer_id);

-- =====================================================================
-- CASES
-- =====================================================================
CREATE TABLE cases.cases (
  case_id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_ref           text UNIQUE NOT NULL,    -- human-readable, e.g. C-2026-000123
  customer_id        text NOT NULL REFERENCES master.customers,
  case_type          text NOT NULL CHECK (case_type IN
                      ('EARLY_WARNING','BLOCKED_ORDER','PRICE_SHEET','BILLING_CHECK')),
  status             text NOT NULL CHECK (status IN
                      ('NEW','MATCHING','WAITING_FOR_PARTNER_FILE','ANALYZING','JUDGING',
                       'AWAITING_HUMAN','READY_FOR_REVIEW','APPROVED','SENT','CLOSED',
                       'SUPERSEDED','ESCALATED','ERROR','WAITING_FOR_LLM')),
  po_id              uuid REFERENCES ingest.edi_po_headers,
  po_number          text,
  po_version         int,
  sales_order        text,
  sheet_id           uuid REFERENCES pricing.price_sheets,
  ship_to_id         text REFERENCES master.ship_tos,
  requested_ship_date date,
  amount_at_stake    numeric(14,2),
  priority_score     numeric(8,3),            -- ship date + $ at stake
  assigned_user      uuid REFERENCES iam.users,
  superseded_by      uuid REFERENCES cases.cases,
  graph_thread_id    text,                    -- LangGraph checkpointer thread
  lock_version       int NOT NULL DEFAULT 1,  -- optimistic locking
  waiting_since      timestamptz,
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now(),
  closed_at          timestamptz
);
-- one active case per customer + PO + PO version; case_type = current stage
-- (EARLY_WARNING -> BLOCKED_ORDER -> BILLING_CHECK), changes logged in case_transitions
CREATE UNIQUE INDEX ux_active_case ON cases.cases (customer_id, po_number, po_version)
  WHERE status NOT IN ('CLOSED','SUPERSEDED') AND po_number IS NOT NULL;
ALTER TABLE cases.cases ADD COLUMN follow_up_of uuid REFERENCES cases.cases;  -- billing issue after close
CREATE INDEX ix_cases_queue ON cases.cases (status, priority_score DESC);

CREATE TABLE cases.case_transitions (         -- enforced state machine history
  id          bigserial PRIMARY KEY,
  case_id     uuid NOT NULL REFERENCES cases.cases,
  customer_id text NOT NULL,
  from_status text,
  to_status   text NOT NULL,
  actor_type  text NOT NULL CHECK (actor_type IN ('USER','AGENT','SERVICE')),
  actor_id    text NOT NULL,
  reason      text,
  at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE cases.case_lines (
  case_line_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id          uuid NOT NULL REFERENCES cases.cases ON DELETE CASCADE,
  customer_id      text NOT NULL,
  po_line_id       uuid REFERENCES ingest.edi_po_lines,
  sap_blocked_id   bigint REFERENCES ingest.sap_blocked_lines,
  sap_billing_id   bigint REFERENCES ingest.sap_billing_lines,
  price_row_id     uuid REFERENCES pricing.price_rows,  -- row used for expected price
  material         text REFERENCES master.materials,
  qty              numeric(14,3),
  uom              text,
  expected_net     numeric(14,4),             -- from calculator (Excel)
  customer_net     numeric(14,4),             -- from raw EDI
  sap_net          numeric(14,4),             -- from SAP export
  difference       numeric(14,4),
  amount_at_stake  numeric(14,2),
  waterfall        jsonb                      -- calculator output, per condition
);

CREATE TABLE cases.diagnoses (
  diagnosis_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id        uuid NOT NULL REFERENCES cases.cases ON DELETE CASCADE,
  case_line_id   uuid REFERENCES cases.case_lines,
  customer_id    text NOT NULL,
  attempt        int NOT NULL DEFAULT 1,
  categories     text[] NOT NULL,             -- from the fixed list of 9
  explanation    text NOT NULL,
  recommended_action text NOT NULL,
  confidence     numeric(4,3) NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  status         text NOT NULL CHECK (status IN
                  ('DRAFT','PASSED_JUDGE','REVISE','APPROVED','REJECTED')),
  agent_run_id   uuid,
  created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE cases.evidence_links (
  diagnosis_id uuid REFERENCES cases.diagnoses ON DELETE CASCADE,
  chunk_id     uuid REFERENCES kb.doc_chunks,
  doc_id       uuid NOT NULL REFERENCES kb.documents,
  customer_id  text,                          -- NULL only for common docs
  relevance    text,
  PRIMARY KEY (diagnosis_id, chunk_id)
);

CREATE TABLE cases.judge_verdicts (
  verdict_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_id  text NOT NULL,
  target_type  text NOT NULL CHECK (target_type IN ('DIAGNOSIS','EMAIL_DRAFT','SHEET_FINDING')),
  target_id    uuid NOT NULL,
  verdict      text NOT NULL CHECK (verdict IN ('PASS','REVISE','ESCALATE')),
  rule_checks  jsonb NOT NULL,                -- code checks: numbers, citations, leakage
  reasons      jsonb NOT NULL,
  agent_run_id uuid,
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE cases.sheet_findings (
  finding_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  sheet_id     uuid NOT NULL REFERENCES pricing.price_sheets,
  case_id      uuid REFERENCES cases.cases,
  customer_id  text NOT NULL,
  row_id       uuid REFERENCES pricing.price_rows,
  finding_type text NOT NULL,                 -- BIG_CHANGE, OVERLAP, AGREEMENT_CONFLICT, ...
  severity     text NOT NULL CHECK (severity IN ('INFO','WARN','HIGH')),
  explanation  text NOT NULL,
  status       text NOT NULL CHECK (status IN ('OPEN','ACCEPTED','DISMISSED')),
  agent_run_id uuid
);

-- =====================================================================
-- HUMAN IN THE LOOP
-- =====================================================================
CREATE TABLE hitl.questions (
  question_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id       uuid NOT NULL REFERENCES cases.cases,
  customer_id   text NOT NULL,
  asked_by      text NOT NULL,                -- agent name
  trigger       text NOT NULL,                -- LOW_CONFIDENCE, CONFLICT, HIGH_AMOUNT, ...
  question_text text NOT NULL,
  options       jsonb,
  required_role text NOT NULL REFERENCES iam.roles,
  status        text NOT NULL CHECK (status IN ('OPEN','ANSWERED','EXPIRED','ESCALATED')),
  due_at        timestamptz,
  created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE hitl.answers (
  answer_id   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  question_id uuid NOT NULL UNIQUE REFERENCES hitl.questions,  -- one answer per question
  customer_id text NOT NULL,
  user_id     uuid NOT NULL REFERENCES iam.users,
  choice      text,
  note        text,
  answered_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE hitl.approvals (
  approval_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id         uuid REFERENCES cases.cases,
  customer_id     text NOT NULL,
  action_type     text NOT NULL CHECK (action_type IN
                   ('PRICE_CONCLUSION','SEND_EMAIL','APPROVE_SHEET',
                    'CLEAR_INVOICE','WRITE_MEMORY','MARK_MAPPING_ERROR')),
  target_id       uuid NOT NULL,
  amount_usd      numeric(14,2),
  approved_by     uuid NOT NULL REFERENCES iam.users,
  second_approver uuid REFERENCES iam.users,  -- two-person rule when required
  approved_at     timestamptz NOT NULL DEFAULT now(),
  CHECK (second_approver IS NULL OR second_approver <> approved_by)
);

CREATE TABLE hitl.approval_tokens (           -- single-use, store hash only
  token_hash  text PRIMARY KEY,
  approval_id uuid NOT NULL REFERENCES hitl.approvals,
  action_type text NOT NULL,
  target_id   uuid NOT NULL,
  expires_at  timestamptz NOT NULL,
  used_at     timestamptz                     -- set atomically on use
);

-- =====================================================================
-- OUTBOUND EMAIL
-- =====================================================================
CREATE TABLE outbound.email_drafts (
  draft_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id      uuid NOT NULL REFERENCES cases.cases,
  customer_id  text NOT NULL,
  contact_id   uuid NOT NULL REFERENCES master.customer_contacts,
  template_id  text NOT NULL,
  subject      text NOT NULL,
  body         text NOT NULL,
  status       text NOT NULL CHECK (status IN
                ('DRAFT','PASSED_JUDGE','APPROVED','SENT','REJECTED')),
  agent_run_id uuid,
  created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE outbound.email_outbox (
  outbox_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  draft_id        uuid NOT NULL REFERENCES outbound.email_drafts,
  customer_id     text NOT NULL,
  idempotency_key text NOT NULL UNIQUE,       -- never send twice
  to_address      text NOT NULL,
  status          text NOT NULL CHECK (status IN ('QUEUED','SENT','FAILED')),
  provider_msg_id text,
  sent_at         timestamptz
);

-- =====================================================================
-- LONG-TERM MEMORY
-- =====================================================================
CREATE TABLE memory.memory_items (
  memory_id      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  customer_id    text NOT NULL REFERENCES master.customers,
  memory_type    text NOT NULL CHECK (memory_type IN ('EPISODIC','SEMANTIC','PROCEDURAL')),
  content        text NOT NULL,
  structured     jsonb NOT NULL DEFAULT '{}'::jsonb,
  embedding      vector(1024),
  source_case_id uuid REFERENCES cases.cases,
  valid_from     date,
  valid_to       date,
  version        int NOT NULL DEFAULT 1,
  supersedes_id  uuid REFERENCES memory.memory_items,
  status         text NOT NULL CHECK (status IN ('PROPOSED','ACTIVE','RETIRED')),
  approved_by    uuid REFERENCES iam.users,
  approved_at    timestamptz,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CHECK (status <> 'ACTIVE' OR approved_by IS NOT NULL)   -- no unapproved active memory
);
CREATE INDEX ix_memory_hnsw ON memory.memory_items USING hnsw (embedding vector_cosine_ops);

-- =====================================================================
-- OPS: job queue (no Kafka), runs, tool calls, dead letters, audit
-- =====================================================================
CREATE TABLE ops.jobs (
  job_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  job_type        text NOT NULL,              -- PARSE_FILE, INDEX_DOC, RUN_CASE, SEND_EMAIL ...
  payload         jsonb NOT NULL,
  idempotency_key text UNIQUE,
  status          text NOT NULL CHECK (status IN ('QUEUED','RUNNING','DONE','FAILED','DEAD')),
  attempts        int NOT NULL DEFAULT 0,
  max_attempts    int NOT NULL DEFAULT 3,
  run_after       timestamptz NOT NULL DEFAULT now(),
  locked_by       text,
  locked_at       timestamptz,
  last_error      text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_jobs_ready ON ops.jobs (run_after) WHERE status = 'QUEUED';
-- worker claim: SELECT ... WHERE status='QUEUED' AND run_after<=now()
--               ORDER BY run_after FOR UPDATE SKIP LOCKED LIMIT 1;

CREATE TABLE ops.agent_runs (
  run_id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  case_id         uuid REFERENCES cases.cases,
  customer_id     text,
  agent           text NOT NULL CHECK (agent IN ('ROOT_CAUSE','SHEET_REVIEW','COMMS','JUDGE')),
  provider        text NOT NULL,
  model           text NOT NULL,
  prompt_version  text NOT NULL,
  config_version  text,
  input_tokens    int, output_tokens int,
  cost_usd        numeric(10,5),
  latency_ms      int,
  status          text NOT NULL CHECK (status IN ('OK','INVALID_OUTPUT','ERROR','TIMEOUT')),
  trace_id        text,
  started_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.tool_calls (
  call_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id      uuid NOT NULL REFERENCES ops.agent_runs,
  tool        text NOT NULL,
  args_hash   text NOT NULL,
  result      jsonb,
  ok          boolean NOT NULL,
  latency_ms  int,
  at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ops.dead_letters (
  id          bigserial PRIMARY KEY,
  job_id      uuid REFERENCES ops.jobs,
  customer_id text,
  reason      text NOT NULL,
  payload     jsonb,
  at          timestamptz NOT NULL DEFAULT now(),
  resolved_at timestamptz
);

CREATE TABLE ops.audit_log (                  -- append-only, hash-chained
  id          bigserial PRIMARY KEY,
  at          timestamptz NOT NULL DEFAULT now(),
  actor_type  text NOT NULL CHECK (actor_type IN ('USER','AGENT','SERVICE')),
  actor_id    text NOT NULL,
  action      text NOT NULL,
  entity_type text NOT NULL,
  entity_id   text NOT NULL,
  customer_id text,
  details     jsonb NOT NULL DEFAULT '{}'::jsonb,
  prev_hash   text,
  hash        text NOT NULL
);
CREATE OR REPLACE FUNCTION ops.block_audit_change() RETURNS trigger AS $$
BEGIN RAISE EXCEPTION 'audit_log is append-only'; END; $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_audit_no_update BEFORE UPDATE OR DELETE ON ops.audit_log
  FOR EACH ROW EXECUTE FUNCTION ops.block_audit_change();

-- =====================================================================
-- ROW-LEVEL SECURITY
-- The API / worker sets per transaction:
--   SET LOCAL app.customer_ids = 'CUST1,CUST2';   -- user's customers, or the ONE case customer for agents
-- =====================================================================
CREATE OR REPLACE FUNCTION iam.allowed(cust text) RETURNS boolean
LANGUAGE sql STABLE AS $$
  SELECT cust = ANY (string_to_array(current_setting('app.customer_ids', true), ','))
$$;

DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY[
    'ingest.edi_po_headers','ingest.edi_po_lines','ingest.edi_allowances',
    'ingest.sap_blocked_lines','ingest.sap_billing_lines',
    'pricing.price_rows',
    'cases.cases','cases.case_transitions','cases.case_lines','cases.diagnoses',
    'cases.judge_verdicts','cases.sheet_findings',
    'hitl.questions','hitl.answers','hitl.approvals',
    'outbound.email_drafts','outbound.email_outbox',
    'memory.memory_items','master.customer_contacts']
  LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('CREATE POLICY p_customer ON %s USING (iam.allowed(customer_id))', t);
  END LOOP;
END $$;

-- documents/chunks: own customer OR common (customer_id IS NULL)
ALTER TABLE kb.documents  ENABLE ROW LEVEL SECURITY;  ALTER TABLE kb.documents  FORCE ROW LEVEL SECURITY;
ALTER TABLE kb.doc_chunks ENABLE ROW LEVEL SECURITY;  ALTER TABLE kb.doc_chunks FORCE ROW LEVEL SECURITY;
CREATE POLICY p_doc   ON kb.documents  USING (customer_id IS NULL OR iam.allowed(customer_id));
CREATE POLICY p_chunk ON kb.doc_chunks USING (customer_id IS NULL OR iam.allowed(customer_id));

-- =====================================================================
-- DATABASE ROLES (least privilege). Agents never run SQL themselves:
-- their TOOLS connect with the agent's role.
-- =====================================================================
-- svc_ingest: parse files · svc_indexer: index documents · agent_*: one per agent
-- svc_action: the only role that sends email / writes memory · app_api: dashboard API
DO $$
DECLARE r text;
BEGIN
  FOREACH r IN ARRAY ARRAY['svc_ingest','svc_indexer','agent_root_cause','agent_sheet_review',
                           'agent_comms','agent_judge','svc_action','app_api']
  LOOP
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
      EXECUTE format('CREATE ROLE %I NOLOGIN', r);
    END IF;
  END LOOP;
END $$;

-- Comms sees cases only through a narrow view: no cost components, no reasoning
CREATE VIEW outbound.v_comms_case WITH (security_barrier) AS
SELECT c.case_id, c.customer_id, c.case_ref, c.po_number, c.ship_to_id, c.requested_ship_date,
       cl.material, cl.qty, cl.uom, cl.customer_net, cl.expected_net,
       d.recommended_action, d.categories
FROM cases.cases c
JOIN cases.case_lines cl ON cl.case_id = c.case_id
JOIN cases.diagnoses  d  ON d.case_line_id = cl.case_line_id AND d.status = 'APPROVED';

-- Grant sketch (full matrix lives in docs/security.md)
GRANT USAGE ON SCHEMA ingest, master, pricing, kb, cases, memory, outbound, hitl, ops
  TO agent_root_cause, agent_sheet_review, agent_judge, svc_action, app_api;
GRANT USAGE ON SCHEMA outbound, master, ops TO agent_comms;

GRANT SELECT ON ingest.edi_po_headers, ingest.edi_po_lines, ingest.edi_allowances,
               ingest.sap_blocked_lines, ingest.sap_billing_lines,
               pricing.price_rows, pricing.price_row_conditions,
               master.materials, master.uom_conversions, master.condition_types,
               master.customer_condition_settings, master.ship_tos,
               kb.doc_chunks, kb.documents, memory.memory_items,
               cases.cases, cases.case_lines
  TO agent_root_cause;
GRANT INSERT ON cases.diagnoses, cases.evidence_links, hitl.questions TO agent_root_cause;

GRANT SELECT ON pricing.price_sheets, pricing.price_rows, pricing.price_row_conditions,
               master.condition_types, kb.doc_chunks, kb.documents, memory.memory_items
  TO agent_sheet_review;
GRANT INSERT ON cases.sheet_findings, hitl.questions TO agent_sheet_review;

GRANT SELECT ON outbound.v_comms_case, master.customer_contacts TO agent_comms;  -- NOT base tables
GRANT INSERT ON outbound.email_drafts TO agent_comms;

GRANT SELECT ON cases.diagnoses, cases.evidence_links, cases.case_lines,
               outbound.email_drafts, cases.sheet_findings, kb.doc_chunks
  TO agent_judge;
GRANT INSERT ON cases.judge_verdicts TO agent_judge;

GRANT SELECT, UPDATE ON outbound.email_drafts, hitl.approval_tokens TO svc_action;
GRANT INSERT ON outbound.email_outbox, memory.memory_items TO svc_action;

-- everyone may append to audit + run logs, nobody may update/delete them
GRANT INSERT ON ops.audit_log, ops.agent_runs, ops.tool_calls
  TO svc_ingest, svc_indexer, agent_root_cause, agent_sheet_review,
     agent_comms, agent_judge, svc_action, app_api;
