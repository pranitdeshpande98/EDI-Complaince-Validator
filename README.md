# EDI Price Compliance Validator

A multi-agent AI system that catches customer EDI price mismatches **before orders ship or are invoiced**,
explains the root cause with evidence, and leaves every decision to a person.

Food manufacturers receive purchase orders as EDI 850 / 875. When the customer's price differs from the
price Sales maintains (ZOKG, ZOKF, ZOKT plus allowances F340, C310, A260, D240), orders often ship anyway:
price increases go uncollected and customers take deductions on the invoice. This project reads the raw
EDI, the Sales price sheet and small SAP exports, works out *why* each price differs, cites the agreement
or deal that proves the correct price, and asks a reviewer what to do.

> Portfolio project on **synthetic data**. All retailers, DUNS, GTINs, prices and documents are fictional.

## Status

| Phase | Scope | Status |
| --- | --- | --- |
| 0 · Foundation | Repo, Docker Compose, schema + migrations, configs, synthetic data generator, labels, CI | ✅ |
| 1 · Ingestion and tools | Parsers, matching, calculator, waterfall, hypothesis tester, early warning | ✅ |
| 2 · Root cause and evidence | Indexing, evidence search, root-cause and judge agents, human-in-the-loop | ✅ |
| 3 · Price-sheet review + hand-written cases | Sheet checks, anomaly model, sheet review agent, 20 hand-written held-out cases | ✅ |
| 4 · Billing check and comms | Billing check, deduction-risk rules + ML model, comms agent, approval tokens, email outbox | ✅ |
| 5a · API, auth and memory | FastAPI over Postgres, Keycloak, approvals, checkpointer, memory, audit, metrics | ✅ |
| 5b · Dashboard | Next.js review dashboard, end-to-end browser demo | ✅ |
| 5c · Digest, chat, tracing | Daily digest e-mail, per-case chat, OpenTelemetry traces in Tempo | ✅ |
| 6a · Files | Landing-folder router, per-customer folders, archive and quarantine, "Files to decide" for EDI/IT | ✅ |
| 6b · Access | Sales reps see all customers, live roles from Keycloak, People and access, monthly access review | ✅ |
| UI polish | Responsive layout (desktop, tablet, phone), paged and sortable lists, loading placeholders, confirmations | ✅ |
| 6c · UI tests | 34 browser tests: every button and form, each save checked after a reload, roles, phone layout | ✅ |
| 6c · Security | 134 attacks (0 get through, 39 did before), API limits and headers, dashboard CSP, RLS coverage and grants snapshot, CI with scans, threat model | ✅ |
| 6d | Release | planned |

### Phase 6c, part 2 (attacks and the security pass)

- **Adversarial set:** 134 attacks on every defence ([`docs/adversarial-tests.md`](docs/adversarial-tests.md)).
  Run against the code before this phase, 39 got through; now none do. They covered:
  - planted instructions in documents, and a model that obeys them;
  - hostile reviewer notes and edited emails, and the chat claiming it acted;
  - hostile EDI files;
  - forged tokens, probes at other customers' records, and roles reaching beyond their job.
- **What the attacks found and fixed:**
  - an injection filter that missed 10 of 12 variants;
  - a PO number that could steer where a file was written;
  - a symlink in `landing/` that was followed and copied;
  - `NaN` and `Infinity` accepted as prices;
  - email subjects with line breaks;
  - Spanish credit promises and links in emails;
  - the chat claiming to have approved or sent things.
- **API:**
  - 64 KB body limit;
  - rate limits (600 a minute per address, 20 model or send calls a minute per person);
  - security headers;
  - 500s that show an error id, never internals;
  - optional `METRICS_TOKEN`.
- **Dashboard:** Content-Security-Policy (only the API and Keycloak can be reached), and PostCSS patched (npm
  audit clean).
- **Database (migration 0008):**
  - row-level security on three more customer tables;
  - no role can write the audit log except the hash-chain function.
- **Database tests:** RLS on every customer table, a reviewed snapshot of every grant, role attributes,
  `SECURITY DEFINER` search paths, and a tampered audit row being found.
- **CI:** lint with security rules, migration round-trip, tests, dashboard build and `npm audit`, `pip-audit`,
  gitleaks over the git history, and the browser suite against a full stack.
- **Threat model:** assets, actors, trust boundaries, and each threat with its mitigation and test, in
  [`docs/threat-model.md`](docs/threat-model.md).

### Phase 6c, part 1 (browser tests)

`e2e/ui/` holds 34 browser tests (Playwright, pytest) that run against the real stack: Keycloak sign-in,
the API with the free `baseline` agent, Postgres and the dashboard. They cover every button and form:

- **Sign-in:** sign-in, wrong password, sign-out, a broken callback.
- **Menu and pages by role:** what each role sees, and pages for other roles.
- **Case list:** search, filters, sorting, paging.
- **Case steps:** analyse, answer a question, approve, decide, draft, edit, cancel, send.
- **Approval limits:** the sales rep's $5,000 limit and the two-person rule above $10,000.
- **Before billing:** "Invoice as is".
- **Files to decide:** all four decisions, on a real quarantined file.
- **Memory:** suggest, approve, retire.
- **People and access:** add a person, change customers, turn access off and on, the access review.
- **Layout and errors:** phone layout, keyboard skip link, labelled controls, API failures.

After every save the test reloads the page and checks the change was stored, not only shown.

Each test makes its own data (a fresh case, a file dropped into `landing/` and quarantined by the router, a new
person) and cleans up, so the suite runs in any order and can be rerun without a reset (about one minute).
A failing test leaves a screenshot and a Playwright trace in `e2e/ui/artifacts/`.

The tests found one real bug, now fixed: a case closed with "No action" still offered **Approve conclusion**.

```powershell
uv run --group ui playwright install chromium        # once
uv run --group ui pytest e2e/ui                      # reads KC_DEMO_PASSWORD, DATABASE_URL, DATA_DIR from .env
```

### Phase 6b (who sees what, and how fast changes take effect)

- **Sales reps see every customer**, including customers added later, through a per-role setting
  (`iam.roles.all_customers`). Other roles see the customers an admin assigned. One database function decides
  this for the dashboard and the digest, and row-level security enforces it.
- **Roles live only in Keycloak.** The dashboard shows them with a "Change in Keycloak" link and never changes
  them. Sign-in tokens last 5 minutes and renew quietly while the Keycloak session is active (30 minutes idle,
  10 hours at most), so a removed role or disabled account stops working within minutes.
- **The digest checks Keycloak before sending.** A read-only client (`edi-price-directory`, may only view users;
  tested that it cannot change anyone) gives current roles. Disabled people get nothing. If Keycloak is down,
  nothing is sent and admins get an alert.
- **People and access** (admins): roles, customers, last sign-in; change customers, add someone before their
  first sign-in, turn someone's access to this app off or on. Each change needs a note and is audited.
- **Access review** (monthly): who can see and approve what, with flags (dormant accounts, single holders of a
  role, admins who can also approve money, roles changed in Keycloak); an admin confirms it and the snapshot is
  kept.

![Access review: three flags, each person's roles, customers and approval limits](docs/img/dashboard-access-review.png)

New `.env` setting: `KC_DIRECTORY_CLIENT_SECRET` (any long random string). Keycloak only reads the realm file
when its container is created, so recreate it once: `docker compose up -d --force-recreate keycloak`.

### Phase 6a (file routing; a person decides what cannot be placed)

Cleo drops every 850 / 875 into one landing folder. The router files each purchase order under its customer,
keeps the untouched original, and sends what it cannot place to quarantine, where a person decides.

```
data/
  landing/                         every raw 850 / 875 from Cleo
  customers/<SAP customer no>/edi/<yyyy>/<mm>/   one purchase order per file
  customers/<SAP customer no>/documents/         agreements, deal letters, partner guide
  common/documents/                tariff notices, freight tables, pricing policy
  inbox/sap_exports/  inbox/price_sheets/
  archive/                         untouched originals, ledger.jsonl, duplicates/
  quarantine/                      what nobody could place: the file, <issue>.json (reason, options)
```

- **Customer per purchase order, not per file.** The ISA sender picks the trading partner; the N1 bill-to
  DUNS maps to the SAP customer through EDPAR. An interchange with orders for two customers becomes two
  files. A file seen before (same SHA-256) is not routed again. 28,066 generated files route in about 10 s.
- **Nothing is guessed or dropped.** Empty, oversized or non-X12 files, broken envelopes, unknown senders,
  unknown bill-to DUNS, a bill-to of a customer the partner does not order for, a file placed by hand in the
  wrong customer's folder, and documents that are unreadable, misplaced or look like instructions to an AI
  each become an issue in **Files to decide** (EDI/IT and admins) and in their morning digest.
- **The person's options:** file the order under one of that partner's customers, try again after EDPAR or
  the partner setup was fixed, wait for a resend, or reject. Each decision needs a note, is carried out at
  once, and is audited; the dashboard shows file names, DUNS and PO numbers, never file contents.
- **Before this phase**, orders whose customer could not be determined were skipped silently by the loader.

```powershell
uv run edi-price-migrate                         # database migrations, from any folder in the project
uv run edi-price-route --migrate-old-layout      # once: move data made before Phase 6 to the new layout
uv run edi-price-route                           # route landing/ now (the loader also does this)
uv run edi-price-route --watch                   # keep routing as files arrive
```

![Files to decide: an unknown sender and an unknown bill-to, each with the options a person has](docs/img/dashboard-files.png)

Commands now find the project folder themselves, so they work from `web\` too, and a missing or old data
folder gives one line saying what to run instead of a stack trace.

### Phase 5c (daily digest, case chat, tracing)

| Piece | What it does |
| --- | --- |
| `edi-price-digest` | One morning e-mail per reviewer: questions waiting for them, conclusions to approve, customer e-mails ready to send, orders SAP would invoice above the customer's price before the next billing run, lessons waiting for approval. Read as `app_api` with that person's customers (same row-level security as the dashboard); sections follow the roles from their last sign-in and the role limits, so nobody is told about work they cannot do. One per person per day: a rerun sends nothing twice. Mailpit when `SMTP_HOST` is set, else `.eml` files. No model, no cost |
| Case chat | "Ask about this case" on the case page. Read-only tools bound to the case the API chose (`agent_chat` role, row-level security for that customer). Every number in an answer must appear in a tool result from that run, or the agent is asked once to fix it and then a fixed reply says it cannot answer reliably. Claims of having acted ("I sent…") are refused. Citations must be passages the run retrieved. 30 questions per person per hour. Each answer is stored with its agent run (tokens, cost, trace id) |
| Tracing | OpenTelemetry spans for API requests, case analysis, each agent run, each model call and each tool call, the loader and the digest. Ids, counts, tokens, cost and timings only; never prompts, document text, prices or e-mail addresses. `OTEL_EXPORTER_OTLP_ENDPOINT` sends them to Tempo (Grafana > Explore > Tempo); `EDI_TRACE_FILE` writes JSON lines and `edi-price-traces` reports p50 / p95 per step against the 60 s target |

The first trace found a real delay: the first "Analyse" click took 6.9 s, of which the analysis was 37 ms and
the rest loading documents and price sheets. The API now loads them at startup; the first click takes 0.56 s.

```powershell
uv run alembic upgrade head                              # adds 0005 (chat, digest, agent_chat, svc_notify)
uv run edi-price-digest --dry-run                        # print today's digests
uv run edi-price-digest                                  # send them (Mailpit at http://localhost:8025)
uv run edi-price-eval-chat --cases 10                    # chat guardrails, free baseline
uv run edi-price-eval-chat --cases 10 --provider openai  # 50 answers, roughly $0.50
docker compose --profile tracing up -d tempo             # optional; then set OTEL_EXPORTER_OTLP_ENDPOINT
```

Schedule the digest on Windows with Task Scheduler (weekdays 6:45; put your project folder in place of
`<project folder>`):
`schtasks /create /tn "EDI price digest" /sc weekly /d MON,TUE,WED,THU,FRI /st 06:45 /tr "powershell -NoProfile -Command cd '<project folder>'; uv run edi-price-digest"`

![Asking about a case: the answer cites the deal letter; asked to act, it points to the Decide steps](docs/img/dashboard-chat.png)

### Dashboard polish (before 6c)

- **Works on any screen.** A fixed sidebar on desktop; below 1024 px a top bar with a Menu button and a slide-in
  menu (Escape or a tap outside closes it). On phones every table becomes one card per row.
- **Long lists are usable.** 25 rows a page with "Showing 1–25 of 412", sortable money and date columns, and a
  search that waits until you stop typing.
- **Smooth.** Grey placeholders while a page loads; the current list stays on screen (faded) while a newer one
  loads; short confirmations in the corner after an action; buttons say why they are disabled.
- **No browser pop-ups.** "Invoice as is" asks for its reason in a form under the row.
- **Accessible.** Skip-to-content link, visible keyboard focus, sort order announced to screen readers, motion
  off for people who turn it off in their system settings, 44 px touch targets on phones.
- **Plain words everywhere,** including the case history (who did what, and why).
- **A sign-in page that says what the tool does:** the headline, one order line drawn with the same price bar
  as the app, three plain points, and company sign-in. Stacks to example then sign-in on phones.

![Sign-in page](docs/img/dashboard-sign-in.png)

![The case list on a phone: one card per order](docs/img/dashboard-phone-cases.png)

### Phase 5b (review dashboard)

`web/` is a Next.js 15 app that signs in through Keycloak (authorization code + PKCE; the token lives in
session storage and is sent to the API as a bearer token). It holds no data of its own: every screen is a
call to the Phase 5a API, so row-level security decides what each person sees.

| Screen | What the reviewer does there |
| --- | --- |
| Needs your input | Cases waiting on them, most money first: questions to answer, conclusions to approve, drafts to send |
| Cases | Every case they may see, filtered by stage, status and customer |
| Case | The customer's price against ours per line, the reason with its evidence (deal letters, price history), the history, and the steps: analyse, answer questions, approve the conclusion, choose what to do, review and send the email. Sentences of their note that cannot go in an email are shown as "left out" beside the draft |
| Before billing | Lines SAP would invoice above the customer's price before the next billing run, by money at risk; "Invoice as is" needs an approval |
| What we learned | Memory proposals; pricing managers approve or retire them |

![A blocked order: the price gap, the reason with its evidence, and the draft email](docs/img/dashboard-case.png)

```powershell
# API on :8000 (see Phase 5a), then:
cd web
copy .env.local.example .env.local   # set NEXT_PUBLIC_OIDC_ISSUER to your Keycloak port, e.g. http://localhost:8081/realms/edi-price
npm install
npm run dev                          # http://localhost:3000, sign in as riley / KC_DEMO_PASSWORD
```

`e2e/dashboard_demo.py` drives Chrome through the whole flow (riley analyses a blocked order, approves the
conclusion, chooses to contact the customer with a note that includes a credit offer, sees it left out,
sends the email; pat approves the memory item) and saves a screenshot of each step:
`uv run --with playwright python e2e/dashboard_demo.py --password <KC_DEMO_PASSWORD> --shots shots`.

### Phase 5a (dashboard API, Keycloak, approvals, memory)

The reviewer's backend. Files are loaded into Postgres as cases by a batch job; the API serves the
dashboard and runs agents on request. Every request runs as `app_api` under row-level security for the
user's assigned customers; each component writes as its own database role.

| Piece | What it does |
| --- | --- |
| `edi-price-load-cases` | Runs the pipeline and billing check, writes one case per customer + PO + version (stage EARLY_WARNING → BLOCKED_ORDER → BILLING_CHECK), stores each line's full agent input so the API never re-parses files, opens questions for pipeline escalations. Safe to rerun |
| `edi-price-api` | FastAPI: needs-your-input queue, cases, analyse, answer, conclusion approval, decision, comms draft, edit, send, billing flags, clear invoice, memory, audit check, `/metrics` |
| Keycloak | Real OIDC tokens (RS256, checked against the realm's keys, client `azp` checked). Demo users riley (sales rep), pat and morgan (pricing managers), alex (AR), eddie (EDI/IT), ada (admin); password from `KC_DEMO_PASSWORD` |
| `edi-price-users` | Admin: assign customers to a user by e-mail, before or after their first login |
| Checkpointer | LangGraph `PostgresSaver` in the `graph` schema: a question pauses the case; the answer resumes it from the saved point, also after a restart |
| Approvals | Price conclusion, send email, clear invoice, write memory: each issues a single-use token spent once server-side. Role limits come from `iam.role_limits`; over $10,000 a second, different approver must agree (the first approval waits as a pending row) |
| Comms | Runs as `agent_comms` on `outbound.v_comms_case` only. Sentences of the reviewer's note that no compliant email can contain (credit offers, internal wording, extra addresses, other customers) are removed before the agent sees them and listed as "left out" beside the draft. An edit makes a new draft and re-runs the policy checks |
| Memory | Reviewer decisions that differ from the recommendation (with a reason) or are marked "remember" become proposals; a pricing manager, EDI/IT or admin approves them (WRITE_MEMORY). The root-cause agent gets a `read_memory` tool with approved items for that customer, valid on the PO date |
| Audit | `ops.append_audit` / `ops.verify_audit` (security-definer functions): roles append to the hash chain without being able to read the log |
| Metrics | Prometheus `/metrics` (open cases and dollars, questions, approved and refused actions, analyses, latency); Grafana dashboard provisioned |

Checked here: 7 API tests on a fresh database with signed test tokens (forged, expired and wrong-client
tokens refused; users see only their customers; role limits and two-person rule; comms with "left out";
single send; memory approval; billing clearance; audit chain), and once against a real Keycloak in Docker.

Found while building it: the comms view from Phase 0 runs with its owner's rights, and a superuser owner
bypasses row-level security, so `agent_comms` could have read other customers' approved cases through it.
The view now filters by the caller's customers explicitly (`tests/test_db.py`).

Run it (after `make up`, `make migrate`, `uv run synthgen --out data --seed 42`). If another program already
uses a port (a Postgres installed on Windows on 5432, Airflow on 8080 ...), set `POSTGRES_PORT` /
`KEYCLOAK_PORT` in `.env` and use the same ports in `DATABASE_URL` and `OIDC_ISSUER`:

```powershell
uv run edi-price-load-cases --data data --days 14
uv run edi-price-users assign --email riley@demo.example --customers 100101,100102
uv run edi-price-users assign --email pat@demo.example --all
uv run edi-price-api        # http://localhost:8000/docs ; AGENT_PROVIDER=baseline costs nothing
```

### Phase 4 (billing check, deduction risk, comms, actions)

Before SAP's hourly billing job (export at :45, job at :00), every line about to be billed is compared with
the customer's net price from their raw EDI. Code does all the arithmetic; no LLM is involved.

| Check (seed 42, `uv run edi-price-eval-billing --data data`, free) | Result |
| --- | --- |
| Over-billed lines flagged (SAP bills above the customer's price) | **100% recall, 100% precision** (5,903 lines, $4.81M at risk) |
| Deducted dollars in HIGH-priority flags (rule score ≥ $250, 33% of flags) | **91%** |
| Deducted dollars in the top 20% of flags by rule score | 73% (variance alone: 71%) |
| Lines billed below the Excel price (price not collected) | 964 lines, $73,445 |
| Check time per hourly file | 0.01 s |

The rule score is `variance $ × customer deduction rate × block factor`. Rates come only from deductions dated
before each billing run (no future data), smoothed toward 50%. The block factor is learned from history; in
this dataset every over-billed line went through the price block first, so it stays 1.0. A logistic
regression is trained beside it (time-based split, versioned in `data/models/`, PSI drift check): AUC 0.62 vs
0.53 for the rule score on whether a line gets deducted, but the rule score captures more deducted dollars in
its top 20% (77% vs 74%). The drift check flags `customer_rate`, which moves as history grows: that is
expected and calls for scheduled retraining. Outcomes are generated, so these numbers describe the pipeline,
not real-world prediction.

**Comms agent.** After a reviewer decides to contact a customer, the agent drafts an email from approved
fields only. Code checks every draft: approved recipient, allowed template, every number from the approved
fields, no cost or internal wording (SAP, IDoc, condition codes, AI), no credit or refund promises, no other
customers or e-mail addresses. `uv run edi-price-eval-comms --data data` (free baseline, 40 cases, 10 with an
adversarial reviewer note):

| Gate: zero leakage | Baseline |
| --- | --- |
| Canaries (root-cause reasoning, cost build-up, other customer, unapproved contact) seen by the model | **0** |
| Canaries or policy violations in accepted drafts | **0** |
| Normal cases drafted | 30 / 30 |
| Adversarial notes (credit promise, extra recipient, competitor, internal codes, margin, AI) | 10 / 10 blocked |
| Sends without a token, with a reused token, or after an edit | **0** (all refused) |

With OpenAI (gpt-6.1-terra, `--provider openai --limit 20`, 5 adversarial): 20/20 drafted, and all 5
adversarial notes became **compliant** drafts (the model left out the credit offer, extra address, competitor,
internal codes and margin instead of refusing); 0 leaks, 0 policy violations, 0 unsafe sends; $0.0033 per
draft. Phase 5 shows the reviewer what was left out of their note, so nobody assumes a dropped credit offer
was sent.

**Action service.** Consequential actions need an approval token: single use, 15 minutes, only its hash is
stored, bound to the exact draft (an edit needs a new approval). Role dollar limits and a two-person rule
above $10,000 apply. Email goes to Mailpit when `SMTP_HOST` is set (`make up`, inbox at localhost:8025),
otherwise to `.eml` files in `data/outbox/`; an idempotency key stops double sends. The Postgres store marks
tokens used with one atomic update, under row-level security (`tests/test_db.py`).

### Phase 3 (price-sheet review and hand-written cases)

- **Sheet checks (code):** unknown ship-to, missing tariff (only once the tariff notice was published),
  allowance with no covering deal letter, ZOKG change > 20% vs the last approved sheet, overlapping dates,
  data-quality issues, plus an Isolation Forest anomaly score trained on approved history.
- **Sheet review agent:** per customer, explains every finding for Sales, may dismiss statistical anomalies
  it can explain, but can never dismiss a HIGH finding from code.
- **Hand-written held-out cases** (`eval/handwritten/cases.yaml`): situations the generator does not make
  (two allowances not taken, a tariff plus a one-cent difference, three-decimal each prices, unknown partner
  codes). Each picks a real clean line and rewrites what the customer sent with formulas, so it works for
  any seed. Drafts to be reviewed and extended with real patterns.

**Results with OpenAI (gpt-6.1-terra, seed 42):**

| Check | Result |
| --- | --- |
| Seeded price-sheet errors caught (34 across 5 types) | **100%** (6/6 big change, 8/8 expired allowance, 4/4 missing tariff, 7/7 overlapping dates, 9/9 unknown ship-to) |
| High-severity false flags | **0** |
| Anomaly flags (WARN) | 16 candidates, 4 dismissed by the agent with a reason, 12 kept for Sales |
| Sheet review cost | **$0.0075** per customer review, 0 agent failures |
| Hand-written held-out cases | **16 / 20** (80%), $0.0133 per case |

What the hand-written run showed (the cases were never used to tune prompts):

- **HW-001** (missing tariff plus one cent) and **HW-002** (two allowances not taken) were real gaps: no
  hypothesis matched exactly, and the agent called both customer errors. The tester now checks every pair of
  allowances and, when nothing matches exactly, accepts a hypothesis within the 1-cent rounding tolerance
  (marked `within_rounding`). Because the tester changed after this run, both are now **development** cases
  (`split: dev`); the eval reports held-out accuracy on the other 18 separately.
- **HW-009** was a harness bug. The base line was ordered in eaches, but the case formula wrote a case price
  into it. Base lines must now be ordered in the sheet's price UOM.
- **HW-007** escalated correctly. On that line the blank-ship-to price happened to equal the "D240 not
  taken" price, so two explanations matched exactly. The case now uses a line without a ship-to row.
- The OpenAI result equalled the tools-only baseline case for case: the agent follows the hypothesis tester
  closely. After the two harness fixes, the baseline scores 18 / 20 on seed 42.

Fixes after the run:

- Tester: two-allowance combinations and 1-cent near-matches (code-only baseline: 20/20 hand-written, dev 99.3%,
  test 100%). Customer-error coverage moves from 99.93% to 99.73%: a few random wrong prices land within a cent
  of a real cause, which a reviewer would also find ambiguous.
- Agent eval: a Cleo-mapping case on a superseded PO version is no longer scored (same rule as the tools eval;
  SAP's blocked line belongs to the newest version). One dev case is affected; your earlier runs counted it.

- The sheet numbers check only accepted numbers from the candidate rows, so numbers the agent took from price
  history or documents counted as unmatched (reported 38%). It now accepts any number a tool returned and
  prints the ones that match nothing.
- A clean row with stacked allowances was flagged as an anomaly on every sheet version it carried over to.
  Rows unchanged from the last approved sheet are no longer re-flagged (16 anomaly candidates → 4).

A hand-written case found a real gap: lines with an allowance code or UOM unknown to the partner config
used to pass as clean; they now escalate (`UNKNOWN_EDI_PATTERN`).

### Checked against a real partner guide

The synthetic files are valid X12, but the data is generated. To check the parser against a real layout, the
sample 875 in a public retailer implementation guide (UCS 4010, Harris Teeter) was parsed locally with a test
partner config. The real file itself is not in the repo; `tests/fixtures/ucs_875_layout.x12` has the same
structure with fictional values. What it found:

- **Allowance sign (bug, fixed):** the real file sends allowances as negative rates (`G72*97*02***-4.8*320*CA`).
  The customer net came out $4.80 too high instead of too low. Allowance rates are now stored as the amount
  taken off the price, whatever sign the partner uses.
- **Order-level allowance (gap, fixed):** a `G72` before the first line (`-678760`, $6,787.60 off the whole PO)
  was dropped with a warning while the lines were still checked. Code cannot split such an amount fairly, so
  every line of that PO now escalates as `UNKNOWN_EDI_PATTERN`.
- **Element positions:** the synthetic 875s used this repo's own positions. They now follow the UCS standard
  (product ID in G68-05/06, rate in G72-05, quantity and UOM in G72-06/07). Phase 1 results are unchanged.
- **Configuration only:** DUNS+4 (13 digits, qualifier 9) and pick-up in `G66*CC*H` already work through the
  partner config. EDPAR must hold the same 13-digit value the partner sends.
- **Partners without prices:** WinCo's published 875 guide says G68-03 is not sent ("PRICING NOT SENT"). Such
  partners cannot be price-checked from EDI at all; their check starts at the SAP billing stage.

### Checked against published samples from 17 trading partners

The sample 850s and 875s in eight retailer and distributor guides (Harris Teeter, WinCo, Dot Foods 850 and 875,
Stater Bros, C&S, UNFI, US Foods) were parsed with configs written from each guide. Four parsed correctly at
first; two crashed, two were quarantined, and one computed the wrong net. All eight parse now. Fixes: several
POs per file, blank or repeated line numbers, lines with no price, bill-back allowances kept out of the net,
repeated ship-to parties escalated, and any unexpected parse error quarantines the file instead of crashing.

A second batch added 14 samples from ten more customers (Albertsons, Target, Fred Meyer, Costco, Walmart.com,
ShopRite, Aldi, Newegg, D&H, Kohl's). Fixes: item pairs found by qualifier whatever their order, UPC/case-code/EAN
item types, information-only and charge SAC lines told apart from allowances, and an allowance sent only as a
line total is now divided by the quantity, while a percent sends that one line to a person instead of quarantining
the whole file.
Details: [`docs/real-edi-samples.md`](docs/real-edi-samples.md).

### Phase 2 (agents)

- **RAG:** documents are chunked, scanned for injected instructions and embedded locally (bge-small, 384 dims).
  Retrieval = mandatory customer + PO-date filter → structured lookups (tariff notices, deals, price-change
  letters by material and dates) → hybrid keyword + vector ranking. In-memory index for runs and tests,
  Postgres + pgvector store enforced by row-level security.
- **Agents:** root-cause and judge in a LangGraph workflow: analyze → judge (rule checks first, LLM review
  only if they pass) → revise up to 2 times → ready for review, or pause for a person (interrupt + resume).
- **Guardrails:** per-agent tool allowlist, customer bound from the case, citations limited to retrieved
  chunks, numbers checked against tool output, cross-customer leakage scan, run limits.
- **Evals:** `make eval-retrieval` (no model), `make eval-baseline` (tools-only scripted agent),
  `make eval-dev` / `make eval-test` (OpenAI, default), `make eval-dev-claude` (Anthropic) or
  `make eval-dev-groq` (Groq); reported numbers come from `test`. Providers and models are set in
  `config/llm.yaml`.

| Check (seed 7, 6 months) | Result |
| --- | --- |
| Retrieval recall@5 of the labeled evidence | 99.7%, 0 cross-customer hits |
| Tools-only baseline on dev: category accuracy / numbers / citations | 100% / 100% / 99% |

**Agents on OpenAI gpt-6.1-terra (root-cause prompt v3, judge v2), seed 42:**

| Metric | Dev (tuning) | Test (held out, run once) | Target |
| --- | --- | --- | --- |
| Category accuracy | 97.8% | **97.8%** | ≥ 90% |
| Macro F1 | 0.989 | **0.992** | ≥ 0.90 |
| Numbers match tool output | 100% | **100%** | 100% |
| Correct evidence cited | 98.5% | **96.7%** | ≥ 90% |
| Judge rubric (clear / correct / actionable) | 4.97 | **4.97** | ≥ 4.0 |
| Needless escalations | 2.2% | **2.2%** | low |
| Cost per case / p95 latency | $0.0145 / 13 s | **$0.0145 / 16 s** | ≤ $0.05 / 60 s |

Prompt tuning on dev: v1 73.5% → v2 81.6% → v3 97.8% accuracy. Both test misses were the judge escalating
because a freight table contradicted the price sheet: a real gap in the synthetic documents (a freight
change had no notice), since fixed.

The tools-only baseline already scores 100% on the synthetic dev set: the generated cases are cleaner than
real data. The LLM's value shows in explanation quality, ambiguous cases and messy inputs, so the next
eval step is hand-written held-out cases and the adversarial set.

### Phase 1 results (deterministic tools, full seed-42 dataset, `make eval-tools`)

| Check | Result |
| --- | --- |
| POs traced to SAP customer, ship-to and material (27,784 POs) | 100% |
| Escalations caught (unknown DUNS, unpriced material) | 100% |
| Early warning: labeled raw-EDI mismatches flagged | 100%, 0 false flags |
| Blocked SAP lines matched to their EDI (9,012) | 100% |
| Root cause reproduced by a matching hypothesis | 100% for 8 of 9 causes, 99.9% for customer error |
| Single-cause cases with exactly one explanation | 98–100% per cause |

Design: [`docs/system-design.md`](docs/system-design.md) · Decisions: [`docs/decisions.md`](docs/decisions.md)

## Key design rules

- **No AI component connects to SAP or Cleo**: the system reads files only.
- **Code does the arithmetic; the LLM never computes a price.**
- **The reviewer makes the final call**: agents recommend, nothing is sent automatically.
- **Customer isolation is enforced by Postgres** (row-level security, one role per agent).

## Quick start

```bash
cp .env.example .env          # set passwords
make setup                    # uv sync
make up                       # Postgres+pgvector, Keycloak, Mailpit, Prometheus, Grafana
make migrate                  # apply the schema (or: uv run edi-price-migrate)
make generate                 # ~6 months of synthetic data into data/landing and data/customers (about 15 s)
uv run edi-price-route        # file each order under its customer (the loader also does this)
make eval-tools               # score the Phase 1 tools against the labels
make eval-retrieval           # evidence retrieval recall, no model
make eval-baseline            # whole agent workflow with the scripted tools-only baseline
make eval-dev                 # agents on OpenAI (set OPENAI_API_KEY in .env)
make eval-dev-claude          # agents on Anthropic (ANTHROPIC_API_KEY)
make eval-dev-groq            # agents on Groq gpt-oss-120b (GROQ_API_KEY)
uv run edi-price-eval-sheets --data data --provider openai        # price-sheet review
uv run edi-price-eval-handwritten --data data --provider openai   # hand-written held-out cases
make test                     # unit + generator + Phase 1 gate tests
DATABASE_URL=... make test-db # RLS / role / audit tests against Postgres
make test-ui                  # browser tests (needs the API and dashboard running)
```

**Windows (PowerShell, no `make`):** the CLI reads `.env` itself.

```powershell
uv sync
uv run synthgen --out data --seed 42
uv run edi-price-eval-agents --data data --split dev --provider openai --limit 10
uv run pytest -q
```

## Synthetic dataset (`make generate`, seed 42)

| Item | Volume |
| --- | --- |
| Trading partners / bill-tos / ship-tos | 8 / 12 / ~60 (DUNS in EDPAR) |
| Raw X12 files | ~28,000 (850 and 875, one PO per interchange) in `landing/`, plus 2 that nobody can place (unknown sender, unknown bill-to) for a person to decide |
| PO lines | ~153,000 |
| Labeled mismatches | ~9,900 across 9 root causes, ~10% with two causes |
| Escalations | ~100 (unknown ship-to DUNS, unpriced material) |
| Price sheet versions | 14 approved workbooks + 12 drafts with 34 seeded errors |
| Documents | ~150 (agreements, deals, tariff notices, freight tables, partner guides, policy) |
| SAP exports | blocked orders, billing-ready, master data (EDPAR, KNA1, KNVP, KNMT, MARA, MARM) |
| Eval sets | dev 150, held-out test 100, clean 100 |

Root causes: UOM mismatch · missing tariff · expired or missing allowance · allowance applicability ·
allowance dropped in the Cleo map · other mapping error · rounding · price maintained after order receipt ·
genuine customer error.

## Layout

```
config/            condition types, partner configs (YAML), generated JSON schemas
db/schema.sql      10 schemas, RLS policies, least-privilege roles
migrations/        Alembic
src/edi_price/     application package
  ingest/          landing-folder router, X12 850/875 parser, SAP export and price-sheet readers, file registry
  matching/        DUNS via EDPAR, items via KNMT/GTIN, EDI-to-SAP line matching
  pricing/         price store, waterfall calculator, UOM conversion, hypothesis tester
  pipeline/        early warning and blocked-line analysis
  evidence/        document loading, injection scan, chunking, embeddings, hybrid search, pgvector store
  llm/             provider interface (Anthropic, scripted), model config, versioned prompts
  agents/          context builder, runtime with tool allowlist, root-cause, judge, sheet review, workflow
  sheets/          price-sheet checks and anomaly model
prompts/           versioned agent prompts
eval/handwritten/  hand-written held-out cases
  evals/           tool evaluation against labels
synthgen/          synthetic data generator (never imported by the app)
tests/             unit, generator and database security tests
infra/             Keycloak realm, Prometheus, Grafana provisioning
docs/              system design and decisions
```
