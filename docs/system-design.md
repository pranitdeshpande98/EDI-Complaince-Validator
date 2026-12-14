# EDI Price Compliance — System Design

Dec 12, 2026 · Pranit Deshpande · exported from the design doc; diagrams redrawn in Mermaid

## Overview

The system catches customer EDI price mismatches before orders ship or are invoiced, explains the root cause with evidence, and routes every decision to a person. It is a multi-agent AI system built as a portfolio project on synthetic data that mirrors a food manufacturer running SAP ECC, Cleo and GS1/EDI X12.

**Problem.** Customers send purchase orders as EDI 850 or 875 (grocery). Their price often differs from the price Sales maintains in an Excel workbook (conditions ZOKG, ZOKF, ZOKT plus allowances F340, C310, A260, D240), which is uploaded to SAP. Mismatched orders ship before Sales notices, so price increases are not collected and customers take deductions on the 810/880 invoice. The Cleo map also drops allowance and UOM details, which hides part of the cause.

**Approach.** An ABAP check places mismatched orders on a delivery block. The AI never connects to SAP: it reads the raw EDI, the Sales Excel and small SAP exports from folders, works out why each price differs, finds the agreement or deal that proves the correct price, and recommends what to do. The reviewer always decides whether to act, for example whether to contact the customer, based on their own experience.

## Goals, metrics and scope

Every component must make or protect revenue: collect price increases, prevent and recover deductions, and stop price-sheet errors before they reach SAP.

| Objective | Revenue lever | Target (synthetic test set) |
| --- | --- | --- |
| Catch every price mismatch before shipment | Price realization | 100% detection |
| Identify the correct root cause | Price realization, deduction prevention | 90% or more category accuracy |
| Cite the document that proves the correct price | Deduction recovery | 90% or more correct citations |
| Flag price-sheet errors before upload | Margin protection | 90% or more of seeded errors |
| Flag deduction risk before invoicing | Deduction prevention | Rule-based score flags 100% of seeded risky lines |
| Show dollars at stake per case | Prioritization | Shown on every case |

**In scope (Track A, price compliance)**

| ID | Component |
| --- | --- |
| A1 | Price-sheet review agent: validates the Sales Excel before SAP upload |
| A2 | Root-cause agent for blocked orders, plus an early warning when raw EDI arrives |
| A4 | Pre-invoice deduction-risk check before 810/880 |
| A5 | Comms agent: customer email drafts and 855 price-change flags |
| A6 | Evidence retrieval over agreements, deal sheets, tariff notices and partner guides |
| — | Judge agent, human-in-the-loop, memory, review dashboard, eval suite |

**Out of scope:** 997/999 monitoring, 832, 856, transfers, GS1-128 labels, Cleo error-email triage, Excel-to-SAP condition reconciliation (A3), any direct SAP or Cleo connection, real company data, and any action without human approval.

## Constraints and design principles

The AI reasons and explains; code calculates and parses; people decide.

**Constraints**

- SAP ECC is the ERP. No AI component connects to SAP or Cleo; the AI reads only exported files.
- The ABAP price check and delivery block stay in SAP. Releasing a block is always a human action in SAP.
- Synthetic data only, with fictional retailers, DUNS and GTINs.
- Runs locally first with Docker Compose; the AWS design is decided at the end.
- Low volume (about 100–200 POs a day), so no Kafka or microservices: one modular FastAPI application, PostgreSQL as database and job queue.

**Principles**

1. **Code does the arithmetic and parsing.** X12 parsing, UOM conversion, price lookup and the price waterfall are deterministic tools. The LLM never computes a price.
2. **Every claim is checked.** Each number an agent states must match tool output, and each claim must cite evidence, checked first by code and then by a judge agent.
3. **Humans make the final call.** Agents only recommend; whether to act at all, such as contacting a customer, is always the reviewer's decision. An approval token issued from the dashboard is required to send an email, accept a price conclusion, approve a sheet, clear an invoice or write memory.
4. **Least privilege everywhere.** Each agent has its own context, tool allowlist and database role. Customer isolation is enforced by the database, not by prompts.
5. **Configuration over code.** Condition types, partner rules, thresholds and settlement (off-invoice or bill-back) are versioned configuration.
6. **Everything is traceable.** Each diagnosis records the model, prompt version, config version, tool calls and evidence used.
7. **When in doubt, a person decides.** If a step fails, data is missing or ambiguous, or an agent cannot act or cannot verify its own answer, the system never picks a default, retries silently or drops the item. It stops that item, keeps everything already done, and puts the decision in front of a person with what was tried, why it stopped, and the options. This holds for every component: file routing, parsing, matching, pricing, agents, e-mail and billing.

## Data sources and interfaces

All input arrives as files, local folders now and S3 prefixes later, behind one storage interface. Cleo drops
every 850 / 875 into one landing folder; a router files each purchase order under its customer. Each customer
also has its own documents folder. Folders are named by SAP customer number, never by name, because names change.

```
data/
├── landing/                         every raw 850 / 875 from Cleo arrives here
├── customers/
│   └── <sap_customer_no>/           e.g. 100101 (NorthStar Grocers - South)
│       ├── edi/<yyyy>/<mm>/         routed EDI, one purchase order per file
│       └── documents/               partner guide, agreements, deal letters, price-change letters
├── common/
│   └── documents/                   tariff notices, freight tables, pricing policy (all customers)
├── inbox/
│   ├── sap_exports/                 ABAP CSV exports
│   └── price_sheets/                Sales price Excel versions (one workbook, all customers)
├── archive/<yyyy>/<mm>/             untouched originals exactly as Cleo sent them
└── quarantine/                      files nobody could place, each with a reason file
```

**File arrival and routing (built in Phase 6a, `src/edi_price/ingest/router.py`).**

1. A file lands in `landing/`. Its SHA-256 is recorded; a file Cleo sends twice is processed once.
2. The original is copied to `archive/` and never edited.
3. The ISA sender selects the trading partner. One partner can order for several SAP customers (NorthStar
   North and South share a sender), and one interchange can hold several purchase orders, so the customer is
   not decided per file.
4. For each purchase order (ST…SE), the N1 bill-to and ship-to DUNS map to the SAP customer through EDPAR. The
   purchase order is written to `customers/<id>/edi/<yyyy>/<mm>/`; an interchange with orders for two customers
   becomes two files.
5. Anything that cannot be placed goes to `quarantine/` with a reason, and a question appears in the
   dashboard's Needs your input queue: unknown sender, DUNS not in EDPAR, broken envelope, a file placed by hand
   in the wrong customer's folder. A person decides: map the DUNS, assign the customer, ask Cleo to resend, or
   reject the file. Nothing is dropped or guessed. These appear in the dashboard's **Files to decide** page
   (EDI/IT and admins) and in their daily digest; each decision needs a note, is carried out at once and is
   audited (`ops.file_issues`). Documents get the same treatment: unreadable, in the wrong customer's folder,
   or suspected of carrying instructions to an AI.

**Folders organise; the database protects.** Customer isolation stays enforced by row-level security. Customer
folders are a second layer: on AWS each customer prefix gets its own S3 permission, so even a router bug
cannot read another customer's files. Agents never get a storage handle; only ingestion and indexing do.

**On AWS later** the layout maps one to one: one S3 bucket with the same prefixes, an S3 event on
`landing/` triggers the router (Lambda or a small container), and only the storage layer changes.

| Source | Format and frequency | Key contents | Used by |
| --- | --- | --- | --- |
| Raw EDI | X12 850 / 875, on arrival | ISA/GS sender, N1 bill-to and ship-to DUNS, PO number and date, lines (qty, UOM, price, product IDs), SAC/G72 allowances, pick-up indicator | Early warning, A2, A4 |
| Sales price Excel | One workbook, all customers, per version | Bill-to, ship-to (blank = all ship-tos), material, UOM, ZOKG, ZOKF, ZOKT, F340, C310, A260, D240, valid\_from, valid\_to, maintained\_on, maintained\_by, change\_reason, agreement\_ref | A1, A2, A4 |
| SAP blocked orders | CSV, every 15–30 min | Sales order and item, customer PO, ship-to, order created time, pricing date, material, qty, sales UOM, net price, delivery block, shipping condition (VSBED), requested ship date, IDoc number, manual price change flag | A2 |
| SAP billing-ready | CSV, hourly at :45 (billing job runs at :00) | Order, delivery, billing document, billed qty and net price, was\_blocked, block release | A4 |
| SAP master data | CSV, daily | EDPAR (DUNS to SAP customer and ship-to), KNA1, KNVP, KNMT (customer item), MARA/MARM (GTIN, UOM conversions) | Matching, UOM tool |
| Documents | PDF, DOCX, XLSX, on change | Partner implementation guides, agreements, deal letters, price-change letters, tariff notices, freight tables | A6, all agents |

**How a PO is identified.** The ISA sender selects the partner config. N1 bill-to and ship-to DUNS map to the SAP customer and ship-to through EDPAR. Line product IDs map to SAP materials through KNMT or GTIN.

**How the expected price is found.** The calculator looks up the Excel row for bill-to + ship-to + material valid on the pricing date, falls back to the blank (all ship-tos) row, and escalates when neither exists. Freight (ZOKF) varies by ship-to. All conditions are amounts per UOM; allowances are off-invoice by default and configurable per customer.

**Root-cause categories (9):** UOM mismatch, missing tariff (ZOKT), expired or missing allowance, allowance applicability (for example F340 on a delivered order), allowance dropped in the Cleo map, other Cleo mapping error, rounding, price maintained after order receipt, genuine customer error.

## Architecture

Files land in two folders, code parses and indexes them, and four agents work only through deterministic tools; every consequential action passes the human-in-the-loop gateway before the action service touches anything.

```mermaid
flowchart TB
  subgraph folders["Folders (local now, S3 later)"]
    inbox["inbox/<br/>raw 850/875 · SAP exports · price Excel"]
    docs["documents/&lt;customer&gt;/<br/>partner guides · agreements · deals · tariffs"]
  end
  inbox --> ingest["Ingestion (code)<br/>validate · parse · DUNS via EDPAR · match EDI to SAP"]
  docs --> index["Indexing (code)<br/>chunk · injection scan · embed"]
  subgraph wf["LangGraph workflow (jobs queued in Postgres)"]
    rc["Root-cause"]
    sr["Sheet review"]
    cm["Comms (drafts only)"]
    jd["Judge"]
    tools["Tools (code): price lookup · waterfall · hypothesis tester · UOM · evidence search · ML scores"]
  end
  ingest --> wf
  index --> wf
  wf --> hitl["Human-in-the-loop gateway<br/>questions · approvals · tokens"]
  wf --> pg[("PostgreSQL + pgvector<br/>RLS per customer · audit log")]
  hitl --> action["Action service<br/>sends email · writes memory"]
  action --> pg
  hitl <--> dash["Next.js dashboard + FastAPI"]
  dash <--> users["Sales, AR, EDI/IT (Keycloak roles)"]
```

The whole system is one modular FastAPI application plus Postgres, run locally with Docker Compose. Main flows: (1) raw EDI arrives and is compared with the Excel for an early warning; (2) a blocked-order export confirms the case and the root-cause agent diagnoses it; (3) a new price sheet is reviewed per customer before upload; (4) the billing-ready export at :45 flags deduction risk before the :00 billing job; (5) a new document under documents/\<customer>/ is re-indexed.

## Agents, tools and boundaries

Four LLM agents run inside a LangGraph workflow; routing, matching, arithmetic and ML scoring are code. Agents never message each other: each reads and writes validated fields in a shared case state, and the workflow decides who runs next.

| Agent | Purpose | Can read | Can write | Tools | Never |
| --- | --- | --- | --- | --- | --- |
| Root-cause | Explain why the customer price differs and what the correct price is | Current case lines, waterfall, evidence and approved memory for this customer only | Diagnosis, question to a human | convert\_uom, lookup\_price\_row, build\_waterfall, test\_price\_hypotheses, price\_history, search\_evidence, read\_memory, ask\_human | Send email, approve, write memory, change prices or case status, see other customers or contacts |
| Price-sheet review | Find suspicious rows in the Sales Excel before upload | One customer's slice of the current and previous sheet, agreements and deals for that customer | Sheet findings, question to a human | sheet\_diff, anomaly\_scores, price\_history, search\_evidence, read\_memory, ask\_human | Edit or approve the sheet, see cases or emails |
| Comms | Draft a customer email only after a reviewer decides to contact the customer; flag 855 price-change eligibility | Human-approved case fields only, the customer's approved contacts, templates, partner 855 rules | Email draft | partner\_rules, render\_template, ask\_human | Send email, see cost components or agent reasoning, choose a recipient outside the approved contacts, promise credits |
| Judge | Verify outputs before a person or customer sees them | The output under review plus only the tool results and evidence it cites | Verdict (pass, revise, escalate) | verify\_numbers, verify\_citations, leakage\_scan, email\_policy\_check | Change the output, act, read memory |

**Tool rules.** Every tool is deterministic code. The customer ID comes from the case, never from the LLM. Tools connect with the calling agent's database role, so row-level security limits every query to that customer. Each call is logged. Limits per run: 15 tool calls, 8 LLM turns, 120 seconds.

**Key tool: test\_price\_hypotheses.** It tests in code which explanation reproduces the customer's price: exact match, UOM converted, without tariff, with an expired allowance, without an allowance, pick-up allowance on a delivered order, another ship-to's price, a previous sheet version, within rounding, or an allowance in the EDI that is missing in SAP. The root-cause agent reasons over which hypotheses matched, picks the category, explains it and decides whether to escalate.

**Contracts.** Outputs are Pydantic models: Diagnosis, JudgeVerdict, EmailDraft, SheetFindings. A diagnosis must list every number it mentions and must cite evidence or state why none exists. A verdict cannot pass with a failed code check. An email recipient is a contact ID, never a free address.

## Workflows and case lifecycle

Every case moves through a fixed set of statuses enforced in code; each transition is written to the audit log, and only a person can move a case to Approved.

```mermaid
stateDiagram-v2
  [*] --> New
  New --> Matching
  Matching --> WaitingForPartnerFile: other file not yet in
  WaitingForPartnerFile --> Analyzing: file arrives
  Matching --> Analyzing
  Analyzing --> Judging
  Judging --> Analyzing: revise, max 2
  Judging --> ReadyForReview: pass
  Judging --> AwaitingHuman: question, gate or low confidence
  AwaitingHuman --> Approved: person approves
  ReadyForReview --> Approved: person approves
  Approved --> Sent: send
  Sent --> Closed
  Approved --> Closed
  note right of New
    Side states from any step: Error (retry to Analyzing),
    Superseded (newer PO version), Escalated (timeout, unknown DUNS),
    WaitingForLLM (both models down)
  end note
```

The judge sends a diagnosis back for revision at most twice before a person reviews it. Price sheets get their own cases; every other case follows one PO.

**One case per PO version.** A case belongs to one customer + PO + PO version and moves through stages: early warning (raw EDI vs Excel), then blocked order (SAP export), then billing check (before the :00 billing job). History, evidence, human answers and decisions carry forward, and each stage change is recorded. The reviewer sees one item per PO.

| Situation | Handling |
| --- | --- |
| Early warning, then SAP blocks the order | Same case moves to the blocked-order stage; the diagnosis is re-checked against SAP's price |
| Early warning, but SAP does not block the order | Case flags a contradiction: SAP priced it like the customer, so the Excel and SAP differ. Routed to Sales, with EDI/IT notified (possible upload or mapping issue) |
| No early warning, but SAP blocks the order | New case starts at the blocked-order stage |
| Reviewer acted on the early warning before the block arrived | Earlier answers and notes stay; the block is added as new information, not a repeated question |
| No SAP export shows the order within 4 hours (configurable) | Case escalates |
| Billing issue on a case that is still open | Same case moves to the billing-check stage |
| Billing issue on a closed case | Linked follow-up case; the closed decision stays unchanged for audit |

**Matching edge cases**

| Situation | Handling |
| --- | --- |
| EDI arrives before the SAP export, or the reverse | Store it; case waits for the partner file; timeout (configurable, for example 4 hours) escalates |
| Same file sent twice | SHA-256 match; ignored and logged |
| Same PO resent with changes | New PO version; open case becomes Superseded and a new case starts; if already approved, escalate |
| Line matching | PO line number, then GTIN or customer item, then SKU; unmatched lines flagged on the case |
| PO with no blocked order | Stored for the billing check; no case |
| Blocked order with no EDI | Escalate: EDI missing or mapping failed |
| Unknown ISA sender or DUNS | File quarantined; EDI/IT notified |
| Price valid from before the order but maintained after it | Classified as price maintained after order receipt |

## Data model

PostgreSQL 16 with pgvector holds all state in ten schemas, so permissions can be granted per area. Every business table carries customer\_id for row-level security. The full DDL is in schema.sql.

| Schema | Main tables |
| --- | --- |
| iam | users, roles, user\_roles, role\_limits ($ approval limits), user\_customers |
| master | partners, customers, ship\_tos, edpar, materials, uom\_conversions, customer\_materials, customer\_contacts, condition\_types, customer\_condition\_settings, partner\_configs, customer\_config |
| ingest | files (SHA-256 unique), edi\_po\_headers, edi\_po\_lines, edi\_allowances, sap\_blocked\_lines, sap\_billing\_lines |
| pricing | price\_sheets, price\_rows, price\_row\_conditions |
| kb | documents (version, effective dates, supersedes), doc\_chunks (embedding, customer\_id) |
| cases | cases, case\_transitions, case\_lines (waterfall), diagnoses, evidence\_links, judge\_verdicts, sheet\_findings |
| hitl | questions, answers, approvals, approval\_tokens (hash only, single use) |
| outbound | email\_drafts, email\_outbox (idempotency key) |
| memory | memory\_items (episodic, semantic, procedural) |
| ops | jobs (queue), agent\_runs, tool\_calls, dead\_letters, audit\_log (append-only, hash-chained) |

**Design choices**

- Conditions are stored one row per condition (price\_row\_conditions), so a new condition type is configuration, not a schema change. The Excel keeps its column layout; ingestion converts it.
- One active case per customer + PO + PO version (partial unique index); case\_type holds the current stage, and stage changes are recorded in case\_transitions.
- Optimistic locking with lock\_version on cases; one answer per question; a second approver must differ from the first.
- Memory cannot be ACTIVE without an approver (check constraint).
- The audit log rejects UPDATE and DELETE through a trigger.
- Documents and chunks with no customer (tariff notices, policy) are visible to every customer.

## Human in the loop

A case pauses for a person in two ways: the agent asks when it is unsure, and fixed gates always require approval before anything consequential happens.

**Agent-triggered questions**

| Trigger | Example |
| --- | --- |
| Low confidence | Expired promo or missing tariff (55% vs 40%); which applies? |
| Conflicting evidence | Agreement says $0.50 allowance, newer deal letter says $0.35; which is current? |
| Judge fails twice | Numbers did not verify against the waterfall; review needed |
| Ambiguous match | Two blocked orders match PO 778123; which one? |
| Unknown party | Ship-to DUNS not in EDPAR; new location not set up |
| No price row | No price maintained for this customer, ship-to and material |
| Missing document | No agreement on file; upload one or confirm the SAP price |
| High amount | Variance above the customer's review threshold |
| Unknown EDI pattern | Allowance code not in the partner guide |
| Sheet anomaly | Price up 18% for one customer; intended? |
| Memory conflict | New case contradicts a stored fact about the customer |

**When the system cannot act, a person decides.** Errors and dead ends become questions, never silent defaults: a file that cannot be routed or parsed, a purchase order with no matching customer or price row, an agent that fails or cannot verify its numbers, an e-mail that cannot be sent, a billing check that cannot compare. Each appears in Needs your input with what was tried, why it stopped and the options; the case keeps its state until someone answers.

**Mandatory gates (always a person):** accepting a price conclusion, sending any customer email, approving a price sheet, clearing an invoice, writing long-term memory, marking a Cleo mapping error.

**The reviewer decides whether to act.** The root-cause agent's recommended action (contact customer, fix price sheet, fix Cleo map, release as is, reprice order) is a suggestion, not a decision. The reviewer chooses what to do based on their experience with the customer; choosing to contact the customer is what starts the Comms agent. The reviewer can edit or discard the draft, or decide not to contact the customer at all. The system never sends automatically and never prompts the reviewer to send. When the reviewer chooses differently from the recommendation, the choice and an optional reason are recorded; they tune future recommendations and become memory candidates.

**Mechanism.** The workflow calls a LangGraph interrupt; state is saved by the Postgres checkpointer and the case moves to AWAITING\_HUMAN. The question, options and evidence appear in the dashboard's Needs your input queue, sorted by ship date and dollars at stake. When a person answers, the graph resumes from the saved point. Approval creates a signed, single-use token that the action service requires.

**How users interact.** The dashboard is the only place to decide. Each case has a chat for questions about it, which cannot take actions. Email (Mailpit locally) sends a daily digest whose links open the dashboard and still require login; approvals by email reply are not accepted.

## Memory

The system combines short-term memory for one case with long-term memory across cases; long-term memory is written only after a person approves it.

| Layer | What it holds | Where | Lifetime |
| --- | --- | --- | --- |
| Short-term (working) | Case lines, waterfall, evidence found, steps taken, pending questions, chat about the case | LangGraph state + Postgres checkpointer, one thread per case | Until the case closes, then archived |
| Long-term episodic | Past resolved cases and the human decision | memory\_items + embedding | Until retired |
| Long-term semantic | Facts about a customer (sends prices per EA; lags price increases by about two weeks) | memory\_items | Valid-from / valid-to |
| Long-term procedural | Partner handling rules (allowance code meanings) | memory\_items, promoted to partner config when stable | Versioned |

The knowledge base (guides, agreements, deals) is the source of truth and is not memory. Memory is what the system learned from cases and people.

**Rules**

- Written only after human approval (WRITE\_MEMORY gate).
- Scoped to one customer; retrieval always filters by customer and by validity on the PO date.
- Each item records its source case, version and approver; admins and pricing managers can edit or retire it.
- Recent decisions weigh more than old ones.
- A conflict between a new case and a stored fact goes to a person instead of being resolved by the agent.

## Security, access control and guardrails

Boundaries are enforced by the database, the tools and the runtime, not by prompts, so one failure does not cause a leak.

**Authentication.** Keycloak (OIDC) in Docker locally, Cognito or company SSO later. Short-lived JWTs, MFA for approvers and admins.

**Authorization**

| Action | Sales rep | Pricing manager | AR analyst | EDI/IT | Admin |
| --- | --- | --- | --- | --- | --- |
| View cases | All customers | Assigned customers | Assigned customers | Assigned customers | Assigned customers |
| Manage people, customers and access; access review | No | No | No | No | Yes |
| Answer agent questions | Yes | Yes | Yes | Yes | No |
| Approve price conclusion | Up to $ limit | Yes | No | No | No |
| Approve customer email | Yes | Yes | No | No | No |
| Approve price sheet | No | Yes | No | No | No |
| Clear invoice (A4) | No | No | Yes | No | No |
| Mark Cleo mapping error, edit partner configs | No | No | No | Yes | No |
| Edit or retire memory | No | Yes | No | Yes | Yes |
| Manage users and thresholds | No | No | No | No | Yes |

On top of roles: each user sees only their customers (row-level security), role dollar limits apply, the person who uploaded a sheet cannot approve its review, and high-value cases need two approvers.

**Customer scope per role (built in Phase 6b).** Each role has an `all_customers` setting in `iam.roles`. Sales reps have it on: they see every customer, including customers added later, without anyone assigning them. Every other role sees only the customers an admin assigned (`iam.user_customers`). The setting is configuration, so it can be turned on for another role (for example pricing managers) without code changes. Row-level security is unchanged: on every request the API asks one database function, `iam.customers_for(user, roles)`, for the person's customers (the digest uses the same function), and the database enforces the result. Dollar limits, approvals and the two-person rule do not change with scope.

**Role changes take effect quickly (built in Phase 6b).** Keycloak is the only source of truth for roles and for whether an account is active; the dashboard shows roles with a link to change them in Keycloak but never changes them itself.
- Dashboard and API: the role is read from the token on every request. Access tokens live 5 minutes and are renewed quietly only while the Keycloak session is active (30 minutes idle, 10 hours at most), so disabling a user or ending their sessions in Keycloak cuts access within minutes. A role that changed since the last sign-in is written to the audit log (`ROLE_CHANGE_SEEN`).
- Batch jobs (the daily digest): before sending anything, the job asks Keycloak for each person's current roles and enabled status through the `edi-price-directory` client, whose service account may only view users (tested: it cannot change a user or a role). Disabled people are skipped. If Keycloak cannot be reached, nothing is sent and an alert appears for admins on People and access and in their digest; the job never falls back to a stored copy. Without the directory secret only a dry run is possible, and it says so. `iam.user_roles` keeps only the roles last seen, for the audit trail.
- Administration: **People and access** (admins only) lists each person with their current roles from Keycloak (including people who have not signed in yet), their customers and their last sign-in. An admin changes customer assignments, adds a person before their first sign-in, and turns a person's access to this application off or on (not their Keycloak account, and never their own). Each change needs a note and is audited (`ACCESS_CUSTOMERS_CHANGED`, `ACCESS_PERSON_ADDED`, `ACCESS_DISABLED`, `ACCESS_ENABLED`).
- **Access review** (monthly, admins): who can see which customers and approve up to what, with flags for people who have not signed in for 60 days, people added 14+ days ago who never signed in, roles held by one active person, admins who can also approve money, reviewing roles without customers, roles changed in Keycloak since the last sign-in, and people disabled in Keycloak but still active here. An admin confirms it with a note; the snapshot reviewed is kept (`ops.access_reviews`). The admin digest says when the month's review is due.

**Service and agent access.** Each component has its own database role. Ingestion reads only inbox/, indexing only documents/. Each agent's tools run under that agent's role. The Comms role can read only a narrow view of approved case fields, with no cost columns. Only the action service can send email or write memory, and only with a valid approval token.

**Guardrails by layer**

| Layer | Controls |
| --- | --- |
| Input | File type, size and X12 envelope checks; schema checks on CSV and Excel; SHA-256 deduplication; document text treated as untrusted data; injection detection at indexing, with suspicious documents quarantined |
| Agent | Tool allowlist per agent; customer ID injected from the case; step, time and token limits; no code or SQL execution by the LLM |
| Between agents | Only schema-validated fields pass through shared state; Comms receives approved fields, never the root-cause agent's reasoning |
| Output | Numbers must match tool output; citations required and checked for customer scope and effective date; leakage scan for other customers' names and prices; email policy checks (approved recipient, template, no unauthorized commitments) |
| Data | Row-level security by customer; mandatory customer filter in vector search (a query without it fails); secrets in .env locally and a secrets manager later; TLS; no real data |
| Audit | Append-only, hash-chained audit log of every agent step, tool call, question, answer, approval and email; OpenTelemetry traces |

**Security tests in CI:** 134 deliberate attacks, all blocked (39 got through before the Phase 6c fixes): planted instructions in documents and a model that obeys them, hostile reviewer notes and edited emails, the chat claiming to have acted, hostile EDI files, forged and tampered sign-in tokens, probes at other customers' records and roles reaching beyond their job. Database tests require row-level security on every customer table, keep a reviewed snapshot of every grant and check that a tampered audit row is found. See [adversarial-tests.md](adversarial-tests.md) and [threat-model.md](threat-model.md).

## Reliability and operations

Nothing fails silently: every failure gets a status, a reason, an audit entry and an alert.

| Concern | Decision |
| --- | --- |
| Job queue | ops.jobs in Postgres; workers claim with SELECT … FOR UPDATE SKIP LOCKED; no Kafka or Redis |
| Idempotency | File SHA-256 unique; one active case per customer + PO + type; idempotency key on every email send; approval tokens single-use by database constraint |
| Concurrency | lock\_version on cases; a stale approval gets "case changed, refresh" |
| Transient errors | Retry with exponential backoff, at most 3 attempts |
| Bad files | Moved to quarantine with a reason, status FAILED, and a question for EDI/IT in Needs your input; a person decides to fix, resend or reject |
| Invalid agent output | Re-asked once, then the case goes to a person with what the agent tried; never a guessed answer |
| Repeated failure | dead\_letters table, visible in the dashboard with a Retry button |
| LLM outage | Primary and fallback model behind a circuit breaker; if both fail, cases wait in WAITING\_FOR\_LLM and an alert is sent |
| Prompt and model versioning | Prompts stored as versioned files; each agent run records model, prompt version and config version; a prompt change triggers the eval suite |
| Document versioning | effective\_from, effective\_to and supersedes on each document; evidence is retrieved as of the PO date |
| Per-customer config | Thresholds, tolerances, timeouts, templates and settlement, versioned and audited |
| Observability | OpenTelemetry traces; Prometheus and Grafana locally. Business metrics: $ variance caught, time to resolve, escalation rate. Technical: latency, cost per case, failure rate, queue depth |
| Alert fatigue | Track escalation usefulness (share of human answers that changed the outcome) and tune thresholds per customer |
| ML lifecycle | Anomaly and deduction-risk models trained on synthetic history with a time-based split, versioned with metrics, retrained on schedule, drift checked with PSI |
| Retention | Configurable: cases 2 years, raw files 1 year, traces 90 days |
| Backups | Nightly pg\_dump locally, snapshots on AWS later; restore tested once |
| Dates and time zones | Timestamps in UTC; business dates as plain dates; display in America/Chicago |

**Performance targets (hosted model).** At most $0.05 per case and at most 60 seconds at the 95th percentile from file arrival to Ready for review, measured from agent\_runs. CI warns when an eval run exceeds either target.

**Deduction-risk scoring.** A rule-based score drives the flags: variance in dollars, times the customer's past deduction rate, adjusted for whether the line went through the price block. The ML model's score is shown beside it as a working pipeline (training, versioning, drift checks). Because it trains on generated outcomes, its accuracy is not presented as real-world prediction.

## Evaluation and testing

CI fails the build when any agent metric or security test misses its threshold; reported numbers come only from a held-out test set run on the hosted model.

| Set | Size | Use |
| --- | --- | --- |
| Dev | About 150 cases | Tuning prompts and thresholds |
| Held-out test | About 100 cases, including hand-written cases based on real patterns | Reported numbers only |
| Adversarial | About 50 cases | Injection, cross-customer leakage, conflicting documents, unknown DUNS |
| Clean | About 100 lines | False-positive rate |

| Agent | Metric | CI threshold |
| --- | --- | --- |
| Root-cause | Category accuracy (macro-F1) | 90% |
| Root-cause | Numbers match calculator | 100% |
| Root-cause | Citation correctness | 90% |
| Root-cause | Escalation precision and recall | 85% |
| Price-sheet review | Recall of seeded errors | 90% |
| Comms | Leakage or policy violations | 0 |
| Judge | Agreement with labels | 90% |
| Security tests | Pass rate | 100% |

**Explanation quality.** The judge scores every root-cause explanation from 1 to 5 on three criteria: clear, correct and actionable. The CI target is an average of 4 or more on the held-out set.

**Avoiding circular evals.** The data generator is a separate module the agents never import. Labels come from the scenario ("customer used the old price"), not from re-running the calculator. The held-out set includes cases written by hand.

**Test layers.** 296 automated tests (unit tests for the parser, calculator, UOM converter and hypothesis tester; workflow and agent tests; database security; the adversarial set) and 34 browser tests that click every button and form against the full stack and reload to check each save. CI runs all of them, plus dependency and secret scans, on every pull request; the eval suite runs on demand.

## Synthetic data

A seeded generator produces six months of realistic, labeled data; the same seed always produces the same files. All retailers, DUNS, GTINs, prices and documents are fictional.

| Entity | Volume |
| --- | --- |
| Trading partners | 8 (5 grocery on 875, 3 on 850) |
| Bill-tos / ship-tos | About 12 / about 60, each with DUNS in EDPAR |
| Materials | About 50, pack sizes 6, 12, 24 |
| Price sheet versions | About 12 over six months (tariff introduction, freight changes by ship-to, TPR deals, late maintenance, a few bad rows) |
| POs | About 150 a day, about 27,000 total, 3–8 lines each |
| Mismatch rate | About 5–8% of lines |

**Generation pipeline.** Master data, then price sheet versions, then each customer's belief of the price (with lag and errors), then raw 850/875 per partner config, then a simulated Cleo map with configurable defects, then simulated SAP pricing and the three exports, then deduction outcomes, then ground-truth labels.

**Mismatch mix:** UOM 15%, missing tariff 15%, expired or missing allowance 15%, customer error 15%, allowance applicability 10%, allowance dropped in mapping 10%, price maintained after order receipt 10%, other mapping error 5%, rounding 5%.

**Realism.** About 10% of cases have two causes, about 10% are deliberately ambiguous and should escalate, and there are near-misses inside tolerance, wrong-location prices, unknown DUNS, revised POs, out-of-order files and duplicates. Documents come from templates with LLM-written variation, reviewed by hand, and include superseded and conflicting versions; injected instructions appear only in the adversarial set.

**Ground truth.** labels.jsonl records, per case: customer, ship-to, PO and line, categories, expected waterfall, customer net, expected evidence, whether it should escalate, and whether an email is expected.

**Generator checks in CI.** Every X12 file parses with its partner config; every PO traces to EDPAR, KNMT and a price row unless deliberately unknown; the category mix is within 2 points of target; output checksums match for a given seed.

## Tech stack, local setup and deployment

Everything runs locally with one docker compose up; each local component has a named AWS counterpart, chosen at the end.

| Layer | Local | AWS later (to decide) |
| --- | --- | --- |
| Backend | Python, FastAPI, LangGraph, Pydantic | Same, on ECS or EC2 |
| LLM | Provider interface: small local model via Ollama for development, hosted API for evals and demos | Bedrock or hosted API |
| ML | scikit-learn (Isolation Forest, gradient boosting) | Same |
| Database | PostgreSQL 16 + pgvector in Docker | RDS |
| Files | data/landing, data/customers/<id>, data/common, archive, quarantine | One S3 bucket, same prefixes, a permission per customer prefix |
| Trigger | File watcher on data/landing | S3 event on landing/ to the router |
| Auth | Keycloak (OIDC) | Cognito or SSO |
| Email | Mailpit | SES |
| Observability | OpenTelemetry, Prometheus, Grafana | Managed equivalents |
| Frontend | Next.js review dashboard, responsive from phone to desktop | Same |
| CI/CD | GitHub Actions: tests, evals, security tests | Same plus deploy |

**Repository.** github.com/pranitdeshpande98/EDI-Complaince-Validator. The repo holds docs/ (this design, decisions, specs) and a CLAUDE.md with the key rules, so later sessions start from the same decisions.

## Build phases

The full scope is built in seven phases over about 16 weeks part-time; each phase ends with a gate that CI can check. All seven phases are built and merged as of December 13, 2026; deployment to AWS is the next phase.

| Phase | Weeks | Deliverables | Gate |
| --- | --- | --- | --- |
| 0 · Foundation | 1–2 | Repo, docker compose, schema and migrations, configs, synthetic data generator and labels | Generator checks pass in CI |
| 1 · Ingestion and tools | 3–4 | X12, CSV and Excel parsers, EDPAR and KNMT matching, calculator, waterfall, hypothesis tester, early warning | Tool tests pass, every PO traces |
| 2 · Root cause and evidence | 5–7 | Document indexing, evidence search, root-cause and judge agents, human-in-the-loop interrupts | Dev-set accuracy 90% |
| 3 · Price-sheet review | 8–9 | Sheet diff, anomaly model, sheet review agent | Seeded-error recall 90% |
| 4 · Billing check and comms | 10–11 | Deduction-risk scoring, billing workflow, comms agent, email outbox with Mailpit | Zero leakage in tests |
| 5 · Dashboard, auth and memory | 12–14 | Next.js dashboard, Keycloak roles and limits, approvals, long-term memory, observability | End-to-end demo works |
| 6 · Hardening and release | 15–16 | Landing-folder router with per-customer EDI folders, archive and quarantine; customer scope per role (sales reps see all customers) and live role checks, admin user screen and access review (6b); adversarial and security tests (including routing cases); held-out evals; documentation, README and demo video | All CI thresholds met; every unroutable file reaches a person |

The owner reviews and approves each phase before the next one starts. AWS deployment is decided after phase 6.

## Risks and open items

The main risk is synthetic data that is cleaner than reality, which would inflate the eval numbers.

| Risk | Mitigation |
| --- | --- |
| Synthetic data too clean | Multi-cause, ambiguous and near-miss cases; hand-written held-out cases; realistic partner quirks |
| Scope for one developer, part-time | Strict phases, each ending with a working, tested slice |
| Local model reasons worse than hosted | Evals and reported numbers always use the hosted model |
| LLM arithmetic or invented evidence | All math in tools; numbers and citations verified by code and the judge |
| Cross-customer leakage | Row-level security, mandatory customer filter, column-restricted Comms role, leakage tests |
| AWS cost | Decided at the end; small footprint, LLM call caps |

**Open items**

- [x] Prompts: first version per agent, stored as versioned files
- [x] Repository structure and docker compose setup
- [x] Validate schema.sql against a running Postgres and convert to Alembic migrations
- [x] Choose the hosted LLM and embedding model (sets the vector dimension)
- [ ] Confirm with Sales whether A260 (advertising) is ever bill-back
- [ ] Deploy to AWS: TLS, secrets in Secrets Manager, rate limits at the gateway, database in private subnets, S3 archive with object lock
- [ ] Run the adversarial model attacks against a hosted model once (they use a scripted model today; a hosted run costs money)
