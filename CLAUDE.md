# EDI Price Compliance — rules for anyone (human or AI) working in this repo

Full design: `docs/system-design.md`. Decisions log: `docs/decisions.md`.

## What this system is
A multi-agent AI system that explains why a customer's EDI 850/875 price differs from the
Sales price sheet / SAP pricing, cites the evidence, and leaves every decision to a person.
Portfolio project on **synthetic data only**.

## Non-negotiable rules
1. **No AI component connects to SAP or Cleo.** The system reads files only (`src/edi_price/paths.py`):
   `data/landing/` (all EDI from Cleo) → `data/customers/<SAP customer no>/edi/`, documents in
   `data/customers/<no>/documents/` and `data/common/documents/`, plus `archive/` and `quarantine/`;
   SAP exports and price sheets in `data/inbox/{sap_exports,price_sheets}`.
2. **Code does the arithmetic and parsing; the LLM never computes a price.** X12 parsing, UOM
   conversion, price lookup, the waterfall and the hypothesis tester are deterministic tools.
3. **The reviewer makes the final call.** Agents only recommend. Whether to act (for example,
   contact a customer) is always a human decision. Nothing is sent automatically.
4. **Consequential actions need an approval token** issued from the dashboard: price conclusion,
   customer email, price-sheet approval, invoice clearance, memory write, mapping-error mark.
5. **Customer isolation is enforced by the database** (row-level security, one DB role per
   agent), never by prompts. Tools take `customer_id` from the case, never from the LLM.
6. **Agents exchange only validated Pydantic models** (`src/edi_price/domain/state.py`).
   Every number in a diagnosis must match tool output; every claim cites evidence.
7. **`synthgen/` is never imported by `src/edi_price/`.** Labels come from scenarios, not from
   re-running the calculator (avoids circular evals).
8. **No real company data, names, prices, DUNS or GTINs.** Retailers are fictional.
9. **Secrets live in `.env`** (never committed); only `.env.example` is in git.
10. **When in doubt, a person decides.** If anything fails, data is missing or ambiguous, or an agent cannot
    act or verify its answer: stop that item, keep what was done, and ask a person (Needs your input) with what
    was tried and the options. Never a silent default, a hidden retry, a guess or a dropped file.

## Domain facts the code relies on
- Customer identification: ISA sender → partner config; N1 bill-to / ship-to DUNS → SAP
  customer / ship-to via EDPAR; line product ID → material via KNMT or GTIN.
- Price lookup: Excel row for bill-to + ship-to + material valid on the pricing date, else the
  blank-ship-to row, else escalate.
- Conditions: ZOKG (price), ZOKF (freight, varies by ship-to), ZOKT (tariff); allowances F340
  (pick-up, only on pick-up orders, and then no ZOKF), C310 (TPR), A260 (advertising), D240
  (freight allowance). Amounts per UOM, no percentages, off-invoice by default.
- Nine root-cause categories: see `RootCause` in `src/edi_price/domain/state.py`.
- Customers a person sees: `iam.customers_for(user, roles)`: every customer for a role with
  `all_customers` (sales reps), else the assigned ones. Roles come only from Keycloak; the app never changes them.
- One case per customer + PO + PO version, moving through stages
  EARLY_WARNING → BLOCKED_ORDER → BILLING_CHECK.

## Commands
```
make setup      # uv sync
make up         # docker compose up -d (Postgres+pgvector, Keycloak, Mailpit, Prometheus, Grafana)
make migrate    # uv run edi-price-migrate (works from any folder in the project)
make route      # uv run edi-price-route: landing/ -> customers/<no>/edi/, quarantine what cannot be placed
make generate   # full synthetic dataset into data/
make test       # pytest
make lint       # ruff
```
