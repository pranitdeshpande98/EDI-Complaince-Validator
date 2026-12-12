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
| 1 · Ingestion and tools | Parsers, matching, calculator, waterfall, hypothesis tester, early warning | next |
| 2–6 | Agents, evidence RAG, human-in-the-loop, dashboard, memory, hardening | planned |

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
make migrate                  # apply the schema
make generate                 # ~6 months of synthetic data into data/ (about 15 s)
make test                     # unit + generator tests
DATABASE_URL=... make test-db # RLS / role / audit tests against Postgres
```

## Synthetic dataset (`make generate`, seed 42)

| Item | Volume |
| --- | --- |
| Trading partners / bill-tos / ship-tos | 8 / 12 / ~60 (DUNS in EDPAR) |
| Raw X12 files | ~28,000 (850 and 875, one PO per interchange) |
| PO lines | ~153,000 |
| Labeled mismatches | ~9,900 across 9 root causes, ~10% with two causes |
| Escalations | ~100 (unknown ship-to DUNS, unpriced material) |
| Price sheet versions | 14 Excel workbooks, 34 seeded errors |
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
src/edi_price/     application package (domain models, config, storage)
synthgen/          synthetic data generator (never imported by the app)
tests/             unit, generator and database security tests
infra/             Keycloak realm, Prometheus, Grafana provisioning
docs/              system design and decisions
```
