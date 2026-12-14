# Decisions log

Newest first. Each entry: decision, reason.

| Date | Decision | Reason |
| --- | --- | --- |
| 2026-12-13 | Security pass (6c): in-process body limit (64 KB), rate limits (600/min per address, 20/min per person for model and send calls), security headers and plain 500s in the API; CSP in the dashboard; ruff security rules on; every grant kept in a reviewed snapshot; RLS required on every customer table unless listed with a reason | One API instance today; on AWS the gateway takes over the limits and these stay as a second layer |
| 2026-12-13 | Adversarial set (6c): every defence attacked on purpose, including with the layer in front of it bypassed; pattern filters are treated as the first layer only | Filters can always be outwritten; what must hold is that an agent cannot act, tools are bound to the case's customer, numbers are checked and a person approves |
| 2026-12-13 | Browser tests (6c) run against the real stack (Keycloak, API with the free baseline agent, Postgres, dashboard), not a mocked API; each test makes and removes its own data and checks every save after a reload | "Click save and it is saved" can only be shown end to end; own data makes the suite rerunnable without a reset |
| 2026-12-13 | A line allowance sent only as a total becomes total ÷ line quantity (4 decimals); a percent-only allowance still goes to a person; order-level totals still escalate the PO | Our customers send line totals but never percent allowances; splitting an order-level total across lines is not agreed |
| 2026-12-13 | Store-distribution orders (`SDQ`) are priced at the DC ship-to in `N1*ST`; lines are not split by store | Freight (ZOKF) differs by location, but deliveries go to the DC; the store split is only the retailer's own distribution |
| 2026-12-13 | Real-sample batch 2: an allowance sent only as a total or percent, or a charge on a line, sends that one line to a person instead of quarantining the file or turning it into a rate in code; `SAC*N` lines are skipped; item pairs are found by qualifier | Costco's sample was quarantined whole for one allowance; turning a total or percent into a per-unit amount is a business rule to agree with Sales first (rule 10) |
| 2026-12-13 | Dashboard polish before 6c: kept the existing identity (navy sidebar, Public Sans, blue and red accents, the price bar) and fixed layout and flow: drawer menu below 1024 px, tables as cards on phones, paging and sorting in the browser (lists are capped at 500), placeholders, toasts, no browser dialogs | Reviewers also work from tablets and phones; a 400-row page was unusable; a redesign would have cost more than it gave |
| 2026-12-13 | Built 6b: one database function (`iam.customers_for`) decides a person's customers for the API and the digest; sales reps get every customer through `iam.roles.all_customers` | One definition, enforced by row-level security; no copy of the rule in code |
| 2026-12-13 | Roles stay read-only in the dashboard; a read-only Keycloak client (view-users) gives current roles to the digest, admin screen and access review; without it the digest only dry-runs | The standard setup: one place to change roles; the app cannot grant itself access |
| 2026-12-13 | Admins turn a person's access to this application off or on with a note; their Keycloak account is untouched and nobody can turn off their own access | Quick removal without needing Keycloak rights; no accidental lock-out |
| 2026-12-13 | When a batch job cannot confirm roles it raises an alert for admins (ops.system_alerts) and does nothing | Rule 10 applied to background jobs, which have no case to ask on |
| 2026-12-13 | Built the router (6a): file problems become issues in quarantine/ and ops.file_issues, decided in a Files to decide page by EDI/IT or admins with a note; options assign (only to the partner's own customers), retry, wait for resend, reject | Rule 10; the loader used to skip orders without a customer silently |
| 2026-12-13 | Commands resolve DATA_DIR against the project folder and print setup problems as one line with the fix; edi-price-migrate runs Alembic from any folder | Running from web\\ failed three ways with misleading errors |
| 2026-12-13 | The generator adds two files nobody can place (labels/routing_labels.jsonl), derived without the random generator | The path to a person is always exercised; every other number stays the same |
| 2026-12-13 | Sales reps see all customers through a per-role `all_customers` setting; other roles see assigned customers | The owner's choice for sales reps; a setting covers customers added later and can be turned on for other roles without code |
| 2026-12-13 | Keycloak is the only source of roles: 5-minute access tokens for the dashboard; batch jobs ask Keycloak at run time (read-only service account) and send nothing if it cannot be reached | A stored copy of roles goes stale; a removed role must stop working within minutes everywhere |
| 2026-12-13 | Admin user screen, audited access changes, monthly access review report | Assignments managed without the command line; access stays reviewable |
| 2026-12-13 | When a step fails, data is missing or ambiguous, or an agent cannot act or verify its answer, the item stops and a person decides (question in Needs your input with what was tried and the options); no silent defaults, retries that hide the problem, or dropped items | The owner's rule: people make the call whenever the system cannot |
| 2026-12-13 | EDI arrives in one landing folder; a router files each purchase order under customers/<SAP customer no>/edi/, keeps originals in archive/, sends what it cannot place to quarantine/ with a question; documents per customer plus common/ | Mirrors how Cleo delivers files; customer known per purchase order (EDPAR), not per file; maps one to one to S3 prefixes |
| 2026-12-13 | Routing decides the customer per purchase order from ISA sender + N1 DUNS (EDPAR), splitting interchanges that hold several customers' orders | One partner can order for several SAP customers and one interchange can hold several purchase orders |
| 2026-12-13 | Folders are named by SAP customer number; folder permissions add a second layer, row-level security stays the real isolation | Names change; a router bug must not expose another customer |
| 2026-12-13 | Case chat is read-only and bound to one case by the API; every number in an answer must appear in a tool result from that run, else one re-ask and then a fixed reply | Reviewers act on prices: a plausible invented number is worse than no answer. Actions stay under Decide with approval tokens |
| 2026-12-13 | The digest reads each person's data as app_api with their customers, sections gated by their roles (as of last sign-in) and role limits; one per person per day | Same isolation as the dashboard; nobody is told about work they cannot do; reruns are safe |
| 2026-12-13 | Roles are copied from the token to iam.user_roles at each sign-in | Batch jobs need roles without a token; Keycloak stays the source of truth |
| 2026-12-13 | Tracing off by default; spans carry ids, counts, tokens, cost and timings, never prompts, document text, prices or e-mails | A trace store is not a place for customer data; tests and evals pay nothing |
| 2026-12-13 | Dashboard is a thin Next.js client: OIDC code + PKCE in the browser, token in session storage, every screen an API call; no server-side data access or Next API routes | Row-level security stays the only gate on what a person sees; nothing to keep in sync |
| 2026-12-13 | The dashboard shows plain words, never codes: root causes, stages and checks map to sentences; evidence passages are shown as plain text | Reviewers are Sales and AR, not EDI specialists |
| 2026-12-13 | A batch loader writes cases (with each line's agent input) to Postgres; the API never re-parses files | Parsing 28k files took 8 minutes on Windows; a pickle cache only halved it |
| 2026-12-13 | Every DB operation runs as its component role via SET LOCAL ROLE with app.customer_ids; nested scopes are refused | Row-level security is the isolation boundary; a nested scope reset the customer list |
| 2026-12-13 | v_comms_case filters by iam.allowed() explicitly | A view runs with its owner's rights; a superuser owner bypasses row-level security |
| 2026-12-13 | Audit appends and checks are security-definer functions; no component role can read ops.audit_log | The log has no customer filter |
| 2026-12-13 | Non-compliant sentences of the reviewer's note are removed before Comms sees them and shown as "left out" | The model never sees a credit offer it would have to ignore; the reviewer knows what was not sent |
| 2026-12-13 | Approve-and-send is one click: the token is issued and spent server-side | Tokens never travel through the browser; the approval is still recorded per action |
| 2026-12-13 | Over $10,000 the first approval waits as a pending hitl.approvals row with the approver's roles | Two people must approve; the same person twice is refused |
| 2026-12-13 | Roles come from Keycloak tokens; customer assignment from iam.user_customers, claimable before first login | Keycloak is the source of truth for roles; admins assign customers by e-mail |
| 2026-12-13 | Dev realm enables password login for the dashboard client | Scripts and tests get real tokens; the dashboard itself uses authorization code + PKCE |
| 2026-12-13 | The API defaults to the free scripted agents (AGENT_PROVIDER=baseline) | A demo click never costs money unless a model is chosen |
| 2026-12-13 | The approval screen will list what the comms agent left out of the reviewer's note | The model silently drops non-compliant requests (e.g. a credit offer); the reviewer must know |
| 2026-12-13 | Billing check flags every over-billed line; the rule score only ranks them (HIGH at $250 expected deduction) | A score threshold would hide real money at risk |
| 2026-12-13 | Customer deduction rates use only deductions dated before each billing run, smoothed toward 50% | No future data in a score |
| 2026-12-13 | Block factor is learned from history, not fixed | The generator's factor must not leak into the rules |
| 2026-12-13 | ML model excludes lines with no customer history; drift on customer_rate is reported, not hidden | Warm-up lines carry only the prior; the rate moves by design |
| 2026-12-13 | AR deductions are a SAP export (inbox/sap_exports/ar_deductions_*.csv) | The system reads only files |
| 2026-12-13 | Comms policy checks are code; a failing draft gets one re-ask, then the run stops | Same pattern as the other agents |
| 2026-12-13 | Approval tokens are bound to the exact draft content | An edit after approval needs a new approval |
| 2026-12-13 | Comms leakage is tested with canaries in data Comms must never see, scanned in every model message | A policy check alone cannot prove isolation |
| 2026-12-12 | Tester checks every pair of allowances not taken, and accepts a hypothesis within the 1-cent tolerance when nothing matches exactly | Hand-written HW-001/HW-002 showed both gaps |
| 2026-12-12 | HW-001 and HW-002 moved to `split: dev`; held-out accuracy is reported on the remaining cases | The tester changed after the held-out run missed them |
| 2026-12-12 | Agent eval skips mapping errors on superseded PO versions | Same rule as the tools eval; nothing is left to diagnose on the old version |
| 2026-12-12 | Only off-invoice allowances (handling 02) reduce the customer's net; bill-backs (01) are recorded but not netted | Stater Bros sample sends the same code as both |
| 2026-12-12 | One file can carry several POs; lines are numbered by position and PO1-01 kept as a reference | US Foods, UNFI and Dot Foods samples |
| 2026-12-12 | Lines without a price are not checked at order time; blocked orders escalate `PRICE_NOT_SENT` | WinCo sends no price |
| 2026-12-12 | Repeated N1 parties escalate; a missing bill-to uses the partner's single sold-to | WinCo sends three N1*ST and no bill-to |
| 2026-12-12 | Any unexpected parse error quarantines the file | Blank PO1-01 crashed the pipeline |
| 2026-12-12 | Allowance rates are stored as a positive amount off the price, whatever sign the partner sends | A real 875 sample sends `-4.8`; subtracting it raised the customer net |
| 2026-12-12 | An order-level allowance (G72/SAC before the first line) escalates every line of the PO | Code cannot split a PO-level amount across lines; checking lines without it gives false results |
| 2026-12-12 | Synthetic 875s follow UCS element positions (G68-05/06, G72-05/06/07) | Matches real implementation guides, so the same configs work on real files |
| 2026-12-12 | Partners that send no price in the 875 (e.g. "PRICING NOT SENT") are checked only at the billing stage | Nothing to compare at order time |
| 2026-12-12 | Hand-written result recorded as 16 / 20 (OpenAI); HW-001 and HW-002 stay as known gaps, not fixed against the held-out cases | Changing the tester to pass them would turn them into development cases |
| 2026-12-12 | ANOMALY is flagged only on rows that are new or changed since the last approved sheet | An approved, unchanged row was already reviewed; re-flagging it on every version is noise |
| 2026-12-12 | The sheet numbers check accepts numbers from candidates and from any tool result (price history, documents) | The agent is told to use those tools; the old check counted their numbers as invented |
| 2026-12-12 | Hand-written base lines must be ordered in the sheet's price UOM | Case formulas are written in that UOM (HW-009 harness bug) |
| 2026-12-12 | Held-out test (101 cases, gpt-6.1-terra, prompts v3/v2): 97.8% accuracy, 0.992 macro F1, 100% numbers, $0.0145/case | Matches dev: no overfitting from tuning |
| 2026-12-12 | Generator writes a freight change notice per affected customer; the original freight table gets an end date | Both test misses: the judge correctly flagged a freight table that contradicted the price sheet |
| 2026-12-12 | Lines with a UOM or allowance code unknown to the partner config escalate before any agent (`UNKNOWN_EDI_PATTERN`) | Found by hand-written case HW-003: such lines passed as clean |
| 2026-12-12 | Hand-written cases are formulas over a real clean line, with a list of acceptable outcomes | Valid for any seed; some situations have more than one defensible answer |
| 2026-12-12 | Sheet review: code finds candidates (rules + Isolation Forest); the agent explains them and may dismiss only anomalies, never HIGH findings | Facts stay with code; the model adds explanation and judgement |
| 2026-12-12 | Missing-tariff check only counts tariff notices already published on the sheet date | A reviewer cannot know an unpublished tariff |
| 2026-12-12 | Root-cause v3 (confidence calibration, mapping matches are definite) and judge v2 (domain facts; REVISE only for concrete errors) | Dev on v2: accuracy 81.6%; 23 of 25 misses had the right category but were held by the judge (11 mapping cases) or by confidence 0.70-0.72 |
| 2026-12-12 | Root-cause prompt v2: each matching hypothesis carries `points_to`; NO_EXPLANATION / OTHER_SHIP_TO_PRICE = customer error (not a reason to escalate); raw EDI = expected but IDoc differs = Cleo mapping | Dev run on v1 (gpt-6.1-terra): F1 0.10 customer error, 0.25 / 0.44 mapping, 26% needless escalations |
| 2026-12-12 | OpenAI is the default provider (gpt-6.1-terra for all agents); Anthropic and Groq stay selectable per run | Owner's choice; terra fits the $0.05/case target better than the larger models |
| 2026-12-12 | Added an OpenAI-compatible provider (Groq gpt-oss-120b, local Ollama) next to Anthropic; chosen per run | Lower cost; same model family as the owner's HR assistant |
| 2026-12-12 | RAG retrieval = customer + PO-date filter, then structured lookups, then hybrid keyword + vector (RRF); local bge-small embeddings (384 dims) | Exact codes (C310, ZOKT, material numbers) need keyword search; wording varies; documents stay local |
| 2026-12-12 | Anthropic models for agents and evals (`config/llm.yaml`); local Ollama remains optional for development | Owner's choice |
| 2026-12-12 | The judge runs rule checks first and calls the LLM only if all pass | Facts are fixed by code; saves cost |
| 2026-12-12 | Tools-only scripted baseline runs the same workflow and evals without a model | CI without an API key; a bar the LLM must beat |
| 2026-12-12 | A high-amount confirmation is a mandatory review, not counted as an escalation in evals | It is a gate, not uncertainty |
| 2026-12-12 | Checkpointer is in-memory in Phase 2; Postgres checkpointer and long-term memory reads arrive with the dashboard (Phase 5) | Nothing persists cases until the API exists |
| 2026-12-12 | Price sheets come as **approved** workbooks (what SAP received) and **drafts** (what Sales submitted, reviewed by A1); the price store reads approved sheets only | Seeded draft errors must not corrupt expected prices |
| 2026-12-12 | "Customer on the previous price" is attributed by what changed: only ZOKT → missing tariff; only a deal → expired/missing allowance; maintained after the order → price maintained after order; otherwise customer error | Makes single causes unambiguous (98–100%) |
| 2026-12-12 | SAP rows of a revised PO are analysed against the newest PO version; SAP re-prices the revision with what it knows at that time | A revision supersedes the original |
| 2026-12-12 | X12 envelope problems (ISA width, SE count, control numbers, unknown sender, wrong document type) quarantine the file; unknown UOMs and allowance codes are warnings | Never guess at broken input |
| 2026-12-12 | Synthetic exports are written as **daily snapshots** (blocked orders 23:30, billing-ready 23:45) | Keeps the dataset small; the live system uses the same columns every 15–30 min / hourly at :45 |
| 2026-12-12 | `customer_expected_price` added to the blocked-orders export | The ABAP check compares the IDoc price (after the Cleo map) with SAP's net; needed to detect mapping errors |
| 2026-12-12 | One case per customer + PO + PO version, moving through stages EARLY_WARNING → BLOCKED_ORDER → BILLING_CHECK; billing issue on a closed case opens a linked follow-up | One item per PO for the reviewer; history carries forward; closed decisions stay intact for audit |
| 2026-12-12 | EDI vs Excel disagree but SAP did not block → Sales, EDI/IT notified; no SAP export within 4 h → escalate | Contradiction likely means an upload or mapping issue |
| 2026-12-12 | Deduction risk: rule-based score drives flags; ML score shown alongside as a pipeline | The ML model trains on generated outcomes, so its accuracy is not real-world evidence |
| 2026-12-12 | Explanation quality: judge rubric 1–5 (clear, correct, actionable), target average ≥ 4 | Category accuracy alone does not measure usefulness |
| 2026-12-12 | Targets: ≤ $0.05 per case, ≤ 60 s p95 from file arrival to Ready for review | Keeps cost and latency visible |
| 2026-12-12 | The reviewer decides whether to act (e.g. contact the customer); agents only recommend | Final call rests on the reviewer's experience |
| 2026-12-12 | Four LLM agents (root-cause, sheet review, comms, judge) in a LangGraph workflow; routing, matching, math and ML are code | Least privilege per agent; fewer LLM calls; independent judge |
| 2026-12-12 | Agents communicate only through validated shared state, never peer to peer | Predictable order; no agent can instruct another |
| 2026-12-12 | Postgres as the job queue (`FOR UPDATE SKIP LOCKED`), no Kafka | ~100–200 POs a day |
| 2026-12-12 | Price lookup by bill-to + ship-to + material, blank ship-to = all ship-tos; customer identified via N1 DUNS → EDPAR | Prices differ by customer and location |
| 2026-12-12 | Raw 850/875 files are read directly | The Cleo map drops allowance and UOM details |
| 2026-12-12 | A3 (Excel vs SAP condition reconciliation) dropped | The Excel holds every condition SAP stores |
| 2026-12-12 | Conditions ZOKG, ZOKF (by ship-to), ZOKT; allowances F340, C310, A260, D240; amounts per UOM; off-invoice by default, configurable per customer | Mirrors how prices are maintained |
| 2026-12-12 | No AI component connects to SAP or Cleo | Constraint from IT |
| 2026-12-12 | Out of scope: 997/999, 832, 856, transfers, GS1-128 labels, Cleo error triage | Focus on price compliance |
