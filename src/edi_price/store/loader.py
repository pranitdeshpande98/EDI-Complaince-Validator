"""Load pipeline results into Postgres as cases (the batch side of the dashboard).

    uv run edi-price-load-cases --data data --days 14

Runs the pipeline and the billing check over the files, then writes one case per customer + PO + PO version
(latest version only), moving it through EARLY_WARNING -> BLOCKED_ORDER -> BILLING_CHECK as it reaches each
stage. Each case line stores the agent's full input, so the API never re-parses files. Lines the pipeline
could not settle (unknown party, unknown EDI pattern, no price row ...) open a question for a person.
Master data is written as svc_ingest, cases as svc_orchestrator; every write is audited. Re-running is safe.
First it carries out the file decisions people made, then routes landing/ (Pipeline), and copies every file
the router or the document check could not place into ops.file_issues for a person to decide.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from edi_price.agents.context import build_case_input, case_input_to_json
from edi_price.billing.check import BillingChecker
from edi_price.config.models import load_partner_configs
from edi_price.evidence.documents import load_layout_documents
from edi_price.ingest.db_loader import load_master
from edi_price.ingest.router import Router
from edi_price.ingest.sap_exports import MasterData
from edi_price.obs.tracing import setup_tracing, span
from edi_price.paths import Layout, data_dir
from edi_price.pipeline.early_warning import Pipeline
from edi_price.store import audit
from edi_price.store.db import connect, dsn, scoped
from edi_price.store.file_issues import apply_decisions, sync

REPO = Path(__file__).resolve().parents[3]
STAGE_ORDER = {"EARLY_WARNING": 1, "BLOCKED_ORDER": 2, "BILLING_CHECK": 3}
ESCALATION_QUESTIONS = {
    "UNKNOWN_PARTY": ("A DUNS on this order is not in EDPAR (new location?). Who is the customer or ship-to?",
                      "SALES_REP"),
    "UNKNOWN_ITEM": ("An item on this order does not map to a material (KNMT or GTIN). Which material is it?",
                     "SALES_REP"),
    "NO_PRICE_ROW": ("No price row exists for this customer, ship-to and material on the order date.", "PRICING_MGR"),
    "UNKNOWN_EDI_PATTERN": ("The order uses a unit or allowance code the partner config does not know.", "EDI_IT"),
    "EDI_MISSING": ("SAP blocked this order but the raw EDI file was not found.", "EDI_IT"),
    "PRICE_NOT_SENT": ("The customer's order carried no price; compare SAP's price with the agreement.", "SALES_REP"),
}


def _priority(amount: Decimal, ship: date | None, today: date) -> Decimal:
    days = (ship - today).days if ship else 30
    return Decimal(str(round(10 * math.log10(1 + float(amount)) + max(0, 14 - days), 3)))


def load_cases(data_dir: Path, days: int | None = 14, url: str | None = None) -> dict:
    counts = defaultdict(int)
    lay = Layout(data_dir).check()
    with span("files.decisions"), connect(url) as conn:   # carry out what people decided since the last run
        partners = load_partner_configs(REPO / "config" / "partners")
        for k, v in apply_decisions(conn, Router(lay, partners, MasterData(lay.sap_exports))).items():
            counts[f"file_decisions_{k}"] = v
    with span("pipeline.run") as sp:            # route, parse, match, price, early warning and blocked orders
        pipe = Pipeline(data_dir)
        res = pipe.run()
        sp.set_attribute("purchase_orders", len(pipe.pos))
    docs = load_layout_documents(lay)
    pipe.router.record_document_issues(docs.issues)
    counts.update(pipe.routing.summary())
    with span("billing.check") as sp:
        flags = BillingChecker(pipe, early=res["early"]).run_all()
        sp.set_attribute("flags", len(flags))
    latest: dict[tuple, int] = {}
    for (cid, po, v) in pipe.by_key:
        latest[(cid, po)] = max(v, latest.get((cid, po), 0))
    today = max((p.parsed.po_date for p in pipe.pos), default=date.today())   # a run may hold only issues
    since = today - timedelta(days=days) if days else date.min

    lines: dict[tuple, dict] = defaultdict(dict)      # case key -> line_no -> record
    for r in res["early"] + res["blocked"]:
        if not (r.flagged or r.escalate) or r.customer_id is None:
            continue
        if latest.get((r.customer_id, r.po_number)) != r.po_version:
            continue
        rpo = pipe.by_key.get((r.customer_id, r.po_number, r.po_version))
        if rpo is None or rpo.parsed.po_date < since:
            continue
        rec = lines[(r.customer_id, r.po_number, r.po_version)].setdefault(r.line_no, {"stage": "EARLY_WARNING"})
        if STAGE_ORDER[r.stage] >= STAGE_ORDER[rec["stage"]]:
            rec.update(stage=r.stage, result=r)
    for f in flags:
        key = (f.customer_id, f.customer_po, f.po_version)
        rpo = pipe.by_key.get(key)
        if rpo is None or rpo.parsed.po_date < since or f.kind == "UNDERBILLED" and f.variance_usd < 1:
            continue
        rec = lines[key].setdefault(f.line_no, {"stage": "BILLING_CHECK"})
        rec.update(stage="BILLING_CHECK", billing=f)

    with connect(url) as conn:
        counts.update(load_master(url or dsn(), pipe.partners, pipe.md))
        counts["files_raised_for_a_person"] = sync(conn, pipe.router)
        for key, by_line in sorted(lines.items()):
            _write_case(conn, pipe, key, by_line, today, counts)
    return dict(counts)


def _write_case(conn, pipe: Pipeline, key: tuple, by_line: dict, today: date, counts: dict) -> None:
    cid, po, ver = key
    rpo = pipe.by_key[key]
    stage = max((r["stage"] for r in by_line.values()), key=STAGE_ORDER.get)
    rows, escalations = [], []
    for line_no, rec in sorted(by_line.items()):
        r, b = rec.get("result"), rec.get("billing")
        raw = next(ln for ln in rpo.parsed.lines if ln.line_no == line_no)
        expected = r.expected_net if r else (b.expected_net if b else None)
        customer = r.customer_net if r else (b.customer_net if b else None)
        sap = b.billed_net_price if b else (r.sap_net if r else None)
        diff = (expected - customer) if expected is not None and customer is not None else None
        amount = (b.variance_usd if b and b.kind == "OVERBILLED" else
                  abs(diff) * raw.qty if diff is not None else Decimal("0"))
        agent_input = None
        if r is not None and r.escalate is None and r.candidates:
            agent_input = case_input_to_json(build_case_input(pipe, rpo, r))
        if r is not None and r.escalate:
            escalations.append(r.escalate)
        rows.append(dict(line_no=line_no, material=(r.material if r else b.material), qty=raw.qty,
                         uom=raw.sap_uom or raw.uom_raw, expected=expected, customer=customer, sap=sap, diff=diff,
                         amount=amount.quantize(Decimal("0.01")),
                         waterfall=json.dumps(r.waterfall.model_dump(mode="json")) if r and r.waterfall else None,
                         agent_input=json.dumps(agent_input) if agent_input else None))
    amount = sum((x["amount"] for x in rows), Decimal("0"))
    ship = rpo.parsed.requested_ship_date
    with scoped(conn, "svc_orchestrator", [cid]) as cur:
        cur.execute("SELECT case_id, case_type, status FROM cases.cases WHERE customer_id = %s AND po_number = %s "
                    "AND po_version = %s AND status NOT IN ('CLOSED','SUPERSEDED')", (cid, po, ver))
        found = cur.fetchone()
        if found is None:
            status = "ESCALATED" if escalations and not any(x["agent_input"] for x in rows) else "NEW"
            cur.execute("INSERT INTO cases.cases (case_ref, customer_id, case_type, status, po_number, po_version, "
                        "ship_to_id, requested_ship_date, amount_at_stake, priority_score, graph_thread_id, po_date) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING case_id",
                        (f"C-{po}-v{ver}", cid, stage, status, po, ver, rpo.ship_to_id, ship, amount,
                         _priority(amount, ship, today), f"case:{cid}:{po}:{ver}", rpo.parsed.po_date))
            case_id = cur.fetchone()["case_id"]
            cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, actor_type, "
                        "actor_id, reason) VALUES (%s,%s,NULL,%s,'SERVICE','loader',%s)", (case_id, cid, status, stage))
            audit.append(cur, actor_type="SERVICE", actor_id="loader", action="CASE_CREATED", entity_type="case",
                         entity_id=case_id, customer_id=cid, details={"stage": stage, "amount": amount})
            counts["cases_created"] += 1
        else:
            case_id = found["case_id"]
            if STAGE_ORDER[stage] > STAGE_ORDER[found["case_type"]]:
                cur.execute("UPDATE cases.cases SET case_type = %s, amount_at_stake = %s, updated_at = now() "
                            "WHERE case_id = %s", (stage, amount, case_id))
                cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, "
                            "actor_type, actor_id, reason) VALUES (%s,%s,%s,%s,'SERVICE','loader',%s)",
                            (case_id, cid, found["status"], found["status"], f"stage {found['case_type']} -> {stage}"))
                audit.append(cur, actor_type="SERVICE", actor_id="loader", action="CASE_STAGE", entity_type="case",
                             entity_id=case_id, customer_id=cid, details={"from": found["case_type"], "to": stage})
                counts["cases_moved"] += 1
            else:
                counts["cases_unchanged"] += 1
        for x in rows:
            cur.execute("SELECT case_line_id FROM cases.case_lines WHERE case_id = %s AND line_no = %s",
                        (case_id, x["line_no"]))
            existing = cur.fetchone()
            vals = (x["material"], x["qty"], x["uom"], x["expected"], x["customer"], x["sap"], x["diff"], x["amount"],
                    x["waterfall"], x["agent_input"])
            if existing:
                cur.execute("UPDATE cases.case_lines SET material=%s, qty=%s, uom=%s, expected_net=%s, customer_net=%s, "
                            "sap_net=%s, difference=%s, amount_at_stake=%s, waterfall=%s, "
                            "agent_input=COALESCE(%s, agent_input) WHERE case_line_id = %s",
                            (*vals, existing["case_line_id"]))
            else:
                cur.execute("INSERT INTO cases.case_lines (case_id, customer_id, line_no, material, qty, uom, "
                            "expected_net, customer_net, sap_net, difference, amount_at_stake, waterfall, agent_input) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)", (case_id, cid, x["line_no"], *vals))
                counts["lines"] += 1
        for code in sorted(set(escalations)):
            text, role = ESCALATION_QUESTIONS.get(code, (f"The pipeline could not settle this line ({code}).",
                                                         "SALES_REP"))
            cur.execute("SELECT 1 FROM hitl.questions WHERE case_id = %s AND trigger = %s AND status = 'OPEN'",
                        (case_id, code))
            if cur.fetchone() is None:
                cur.execute("INSERT INTO hitl.questions (case_id, customer_id, asked_by, trigger, question_text, "
                            "options, required_role, status) VALUES (%s,%s,'PIPELINE',%s,%s,'[]',%s,'OPEN')",
                            (case_id, cid, code, text, role))
                counts["questions"] += 1


def main() -> None:
    from edi_price.llm.provider import load_dotenv
    load_dotenv()
    setup_tracing("edi-price-loader")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    ap.add_argument("--days", type=int, default=14, help="orders from the last N days (0 = all)")
    a = ap.parse_args()
    a.data = a.data or data_dir()
    with span("cases.load"):
        out = load_cases(a.data, a.days or None)
    print(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    main()
