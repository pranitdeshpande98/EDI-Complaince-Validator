# EDI Price Compliance Validator

A multi-agent AI system that catches customer EDI price mismatches **before orders ship or are invoiced**,
explains the root cause with evidence, and leaves every decision to a person.

Food manufacturers receive purchase orders as EDI 850 / 875. When the customer's price differs from the price
Sales maintains, orders often ship anyway: price increases go uncollected and customers deduct the difference
from the invoice. This system reads the raw EDI, the Sales price sheet and small SAP exports, works out *why*
each price differs, cites the agreement, deal or notice that proves the right price, and asks a reviewer what
to do.

> Built on **synthetic data**: every retailer, DUNS, GTIN, price and document is fictional. The parser was also
> checked against published EDI samples from 17 real trading partners (not committed).

![Demo: a sales rep analyses a case, approves it, drafts the customer email and sends it](docs/img/demo.gif)

[Watch the 52-second demo (MP4)](docs/img/demo.mp4)

## Results

Measured on the synthetic dataset; labels come from the generator, never from the code under test.

| What | Result |
| --- | --- |
| Root cause on held-out cases (agents on OpenAI, run once) | **97.8%** category accuracy, macro F1 0.992 |
| Numbers in explanations that match tool output | **100%** (the model never computes a price) |
| Correct evidence cited | 96.7% |
| Cost and speed per case | $0.0145, p95 16 s |
| Hand-written held-out cases | 16 of 20 |
| Over-billed invoice lines caught before billing | **100% recall, 100% precision** (5,903 lines, $4.81M at risk) |
| Deducted dollars in the high-priority flags | 91% |
| Seeded price-sheet errors caught | 34 of 34, $0.0075 per review |
| Purchase orders traced to SAP customer, ship-to and material | 100% of 27,784 |
| Cost, other customers or reasoning leaked into customer emails | **0** |
| Attacks blocked (injection, forged tokens, other customers' data, hostile files) | **134 of 134** (39 got through before 6c) |
| Automated tests | 296 (unit, agent, database security, adversarial) + 34 browser tests, all in CI |

## How it works

```mermaid
flowchart LR
  Cleo["Cleo drops EDI"] --> L["landing folder"] --> R["Router"] --> E["customer EDI folders"]
  R -. "cannot place" .-> Q["Files to decide"]
  E --> P["Parser and price checks<br/>code only"]
  S["SAP exports and<br/>price sheets"] --> P
  P --> C[("Cases in Postgres<br/>row-level security")]
  D["Agreements, deals,<br/>tariff notices"] --> I["Injection filter"] --> X["Evidence index"]
  C --> A["Root-cause agent"] --> J["Judge"]
  X --> A
  J --> H{"Reviewer decides"}
  H -- "approve" --> M["Email draft<br/>policy checks"]
  M -- "send with a single-use token" --> O["Outbox"]
```

1. **Route and parse.** Every file from Cleo lands in one folder. The router files it under its SAP customer,
   or hands it to EDI/IT when it cannot (unknown sender, new DC, broken file). Code parses X12 and converts units.
2. **Check the price.** Code looks up the price-sheet row for bill-to, ship-to and material on the order date
   and builds the expected net (price, freight, tariff, allowances). Mismatches become cases at three stages:
   early warning on the order, blocked order in SAP, and before billing.
3. **Explain.** The root-cause agent tests explanations with tools (an expired deal, a missing tariff, a unit
   mix-up) and cites the evidence. A judge checks every number against the tools and every citation against
   what was retrieved.
4. **Decide.** A person approves the conclusion (two people above $10,000), chooses what to do, and reviews any
   customer email before it is sent. A morning digest lists what is waiting for each person.

## Safe by design

- **No AI component connects to SAP or Cleo.** The system reads files only.
- **Code does the arithmetic.** The model never computes a price; an explanation whose numbers do not match the
  tools is sent back, then to a person.
- **A person makes every decision.** Agents have no tool that acts; approvals use single-use tokens bound to the
  exact draft, with dollar limits per role.
- **Customers are isolated by the database.** Row-level security on every customer table, one Postgres role per
  component, tools bound to the case's customer.
- **Untrusted input stays data.** EDI free text never reaches a model; documents that read like instructions go
  to a person; hostile files are quarantined without being opened.
- **When in doubt, a person decides.** Anything missing, ambiguous or failed stops that item and asks someone,
  with what was tried and the options.

Details: [threat model](docs/threat-model.md), [adversarial tests](docs/adversarial-tests.md),
[system design](docs/system-design.md), [decisions](docs/decisions.md), [build log](docs/build-log.md),
[real EDI samples](docs/real-edi-samples.md).

## What a reviewer sees

| Case page | Before billing | Files to decide |
| --- | --- | --- |
| ![Case](docs/img/dashboard-case.png) | ![Billing](docs/img/dashboard-billing.png) | ![Files](docs/img/dashboard-files.png) |

Roles come from Keycloak: sales reps see every customer, other roles the customers they are assigned. The
dashboard works on desktop, tablet and phone.

## Stack

Python 3.13, FastAPI, LangGraph with a Postgres checkpointer, Postgres 16 with pgvector, Alembic, Keycloak
(OIDC), Next.js 15, OpenAI or Anthropic or Groq (or a free scripted baseline), OpenTelemetry with Tempo,
Prometheus and Grafana, Playwright, GitHub Actions. Local first, with Docker Compose.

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

**Windows (PowerShell, no `make`):** every command reads `.env` itself and works from any folder in the project.

```powershell
uv sync
docker compose up -d                         # Postgres, Keycloak, Mailpit, Prometheus, Grafana
uv run edi-price-migrate
uv run synthgen --out data --seed 42
uv run edi-price-load-cases --days 14        # route the files and open cases (free baseline agent)
uv run edi-price-users assign --email pat@demo.example --all    # also morgan and alex: non-sales roles need customers
uv run edi-price-api                         # http://localhost:8000
cd web; npm install; npm run dev             # http://localhost:3000, sign in as riley / KC_DEMO_PASSWORD
```

Demo users (password `KC_DEMO_PASSWORD`): riley (sales rep), pat and morgan (pricing managers), alex (AR
analyst), eddie (EDI/IT), ada (admin). `AGENT_PROVIDER=baseline` costs nothing; set `openai`, `anthropic` or
`groq` with a key to use a real model.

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
db/schema.sql      schemas, row-level security policies, least-privilege roles
migrations/        Alembic (0001-0008)
src/edi_price/
  ingest/          landing-folder router, X12 850/875 parser, SAP export and price-sheet readers
  matching/        DUNS via EDPAR, items via KNMT/GTIN, EDI-to-SAP line matching
  pricing/         price store, waterfall calculator, UOM conversion, hypothesis tester
  pipeline/        early warning and blocked-order analysis
  billing/         before-billing check and deduction-risk model
  sheets/          price-sheet checks and anomaly model
  evidence/        document loading, injection filter, chunking, embeddings, hybrid search
  llm/             providers (OpenAI-compatible, Anthropic, scripted), model config
  agents/          runtime with tool allowlist, root cause, judge, sheet review, comms, chat, workflow
  actions/         approval tokens, role limits, email outbox
  api/             FastAPI app, Keycloak sign-in, hardening (limits, headers)
  iam/             Keycloak directory, access review
  notify/          daily digest
  store/           database access, case loader, file issues, audit chain
  obs/             OpenTelemetry tracing
  evals/           evaluations against the labels
web/               Next.js dashboard
e2e/               browser tests (e2e/ui) and the demo recording
prompts/           versioned agent prompts
eval/handwritten/  hand-written held-out cases
synthgen/          synthetic data generator (never imported by the app)
tests/             unit, agent, database security and adversarial tests
infra/             Keycloak realm, Prometheus, Grafana, Tempo
docs/              system design, threat model, adversarial tests, decisions, build log
```
