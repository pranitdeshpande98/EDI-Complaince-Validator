"""Hand-written held-out cases: messy situations written by people, run through the real pipeline and agents.

A case does not hard-code prices. It picks a real, clean order line from the dataset that meets its
`needs`, then rewrites what the customer sent using formulas over that line's waterfall
(`expected`, `ZOKG`, `ZOKF`, `ZOKT`, `F340`, `C310`, `A260`, `D240`, `pack`). So cases stay valid for any seed.

    uv run edi-price-eval-handwritten --data data --provider openai
"""
from __future__ import annotations

import ast
import json
import operator
import statistics
import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import yaml

from edi_price.agents.context import build_case_input
from edi_price.agents.workflow import Deps, pending_question, start
from edi_price.ingest.x12 import ParsedAllowance
from edi_price.llm.provider import LLMConfig, load_dotenv
from edi_price.matching.parties import resolve_po
from edi_price.paths import data_dir
from edi_price.pipeline.early_warning import LineResult
from edi_price.pricing.hypotheses import test_price_hypotheses

REPO = Path(__file__).resolve().parents[3]
CASES = REPO / "eval" / "handwritten" / "cases.yaml"
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def formula(expr: str | int | float, env: dict[str, Decimal]) -> Decimal:
    """Tiny safe evaluator: numbers, names from env, + - * /, round2(), round3()."""
    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float, str)):
            return Decimal(str(n.value))
        if isinstance(n, ast.Name) and n.id in env:
            return env[n.id]
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("round2", "round3") and len(n.args) == 1:
            q = Decimal("0.01") if n.func.id == "round2" else Decimal("0.001")
            return ev(n.args[0]).quantize(q, rounding=ROUND_HALF_UP)
        raise ValueError(f"not allowed in formula: {ast.dump(n)[:60]}")
    return ev(ast.parse(str(expr), mode="eval"))


def _meets(needs: dict, rpo, line: LineResult, pipe) -> bool:
    wf = {w.condition_code: w.amount for w in line.waterfall.lines}
    checks = {
        "tariff": lambda v: (wf["ZOKT"] > 0) == v,
        "c310": lambda v: (wf["C310"] > 0) == v,
        "a260": lambda v: (wf["A260"] > 0) == v,
        "d240": lambda v: (wf["D240"] > 0) == v,
        "f340_program": lambda v: (wf["F340"] > 0) == v,
        "pickup": lambda v: rpo.parsed.pickup == v,
        "ship_to_row": lambda v: line.waterfall.ship_to_specific == v,
        "min_pack": lambda v: pipe.conv.pack(line.material) >= v,
        "doc_type": lambda v: rpo.parsed.doc_type == str(v),
        "recent_c310_ended": lambda v: _recent_c310(pipe, rpo, line) == v,
    }
    return all(checks[k](v) for k, v in needs.items())


def _recent_c310(pipe, rpo, line: LineResult) -> bool:
    found = pipe.store.lookup(rpo.customer_id, rpo.ship_to_id, line.material, rpo.parsed.po_date)
    if not found:
        return False
    return any(r.conditions["C310"] > 0 for r in pipe.store.recently_ended(found[0], rpo.parsed.po_date))


def _same_uom(rpo, line: LineResult) -> bool:
    """Formulas are written in the sheet's price UOM, so the base line must be ordered in that UOM."""
    raw = next(ln for ln in rpo.parsed.lines if ln.line_no == line.line_no)
    return raw.sap_uom == line.waterfall.uom


def find_base(pipe, needs: dict, used: set, labeled: set):
    for rpo in sorted(pipe.pos, key=lambda p: (p.parsed.interchange_at, p.parsed.po_number)):
        if not rpo.traced or pipe.versions[id(rpo)] != 1:
            continue
        for line in pipe.early_warning(rpo):
            key = line.key
            if line.flagged or line.waterfall is None or key in used or key in labeled:
                continue
            if _same_uom(rpo, line) and _meets(needs, rpo, line, pipe):
                used.add(key)
                return rpo, line
    raise LookupError(f"no clean line meets {needs}")


def build_case(pipe, case: dict, used: set, labeled: set):
    rpo, base = find_base(pipe, case.get("needs", {}), used, labeled)
    env = {w.condition_code: w.amount for w in base.waterfall.lines}
    env |= {"expected": base.expected_net, "pack": pipe.conv.pack(base.material)}
    edi = case.get("edi", {})
    parsed = rpo.parsed.model_copy(deep=True)
    parsed.po_number = f"{case['id']}"
    cfg = pipe.partners[parsed.partner_id]
    raw = next(ln for ln in parsed.lines if ln.line_no == base.line_no)
    if "unit_price" in edi:
        raw.unit_price = formula(edi["unit_price"], env)
    if "uom" in edi:
        raw.uom_raw = edi["uom"]
        raw.sap_uom = cfg.uom_map.get(edi["uom"])
    if "allowances" in edi:
        raw.allowances = []
        for a in edi["allowances"]:
            code = a["code"]
            partner_code = next((k for k, v in cfg.allowances.code_map.items() if v == code), code)
            raw.allowances.append(ParsedAllowance(partner_code=partner_code if a.get("mapped", True) else code,
                                                  condition_code=code if a.get("mapped", True) else None,
                                                  rate=formula(a["rate"], env), uom=raw.uom_raw))
    if edi.get("unknown_ship_to_duns"):
        parsed.ship_to_duns = "099999999"
    new = resolve_po(parsed, cfg, pipe.md)
    pipe.versions[id(new)] = 1
    pipe.pos.append(new)
    line = next(ln for ln in pipe.early_warning(new) if ln.line_no == base.line_no)
    if line.escalate or "idoc_price" not in case:
        return new, line
    ctx = pipe._context(new, base.line_no, formula(case["idoc_price"], env))
    wf = pipe.calc.waterfall(ctx.row, ctx.ship_to_specific, ctx.pickup)
    blocked = LineResult(new.customer_id, new.parsed.po_number, 1, base.line_no, base.material, "BLOCKED_ORDER", True,
                         expected_net=wf.expected_net, customer_net=ctx.customer_net, sap_net=wf.expected_net,
                         idoc_price=ctx.idoc_price, waterfall=wf,
                         candidates=test_price_hypotheses(ctx, pipe.store, pipe.calc))
    return new, blocked


def outcome(line: LineResult, out: dict | None) -> str:
    if line.escalate:
        return "PIPELINE_ESCALATION"
    if not line.flagged:
        return "CLEAN"
    q = pending_question(out) if out else None
    if q and (q.get("question") or {}).get("trigger") != "HIGH_AMOUNT":
        return "ESCALATE"
    return "+".join(sorted((out or {}).get("diagnosis", {}).get("categories", []))) or "NONE"


def accepted(expected: list) -> set[str]:
    return {"+".join(sorted(e)) if isinstance(e, list) else e for e in expected}


def evaluate_handwritten(data_dir: Path, provider_name: str = "baseline", harness=None,
                         cases_path: Path = CASES) -> dict:
    from edi_price.evals.agent_eval import Harness, _provider
    h = harness or Harness(data_dir)
    cases = yaml.safe_load(cases_path.read_text())["cases"]
    labeled = {(lb["customer_id"], lb["po_number"], lb["po_version"], lb["line_no"])
               for lb in map(json.loads, (data_dir / "labels" / "labels.jsonl").read_text().splitlines())}
    cfg = LLMConfig(provider=None if provider_name == "baseline" else provider_name)
    provider = _provider(provider_name, cfg)
    used: set = set()
    rows, costs = [], []
    for case in cases:
        try:
            rpo, line = build_case(h.pipe, case, used, labeled)
        except LookupError as e:
            rows.append({"id": case["id"], "split": case.get("split", "heldout"), "status": "NO_BASE_LINE", "error": str(e), "ok": False})
            continue
        out = None
        if line.flagged and not line.escalate:
            out = start(Deps(build_case_input(h.pipe, rpo, line), h.index, h.pipe.store, provider, cfg, uuid.uuid4()))[2]
            costs.append(sum(r["cost_usd"] or 0 for r in out.get("runs", [])))
        got = outcome(line, out)
        ok = got in accepted(case["expected"])
        rows.append({"id": case["id"], "split": case.get("split", "heldout"), "title": case["title"],
                     "expected": sorted(accepted(case["expected"])),
                     "got": got, "ok": ok,
                     "explanation": ((out or {}).get("diagnosis") or {}).get("explanation"),
                     "question": ((pending_question(out) or {}).get("question") or {}).get("text") if out else None})
        tag = " (dev)" if case.get("split") == "dev" else ""
        print(f"  {'OK  ' if ok else 'MISS'} {case['id']}{tag} {case['title'][:60]}: {got}")
    return {"provider": provider_name, "at": datetime.now().isoformat(timespec="seconds"),
            "cases": len(rows), "correct": sum(r["ok"] for r in rows),
            "accuracy": round(sum(r["ok"] for r in rows) / max(1, len(rows)), 4),
            "heldout_cases": sum(1 for r in rows if r.get("split", "heldout") == "heldout"),
            "heldout_accuracy": round(sum(r["ok"] for r in rows if r.get("split", "heldout") == "heldout")
                                      / max(1, sum(1 for r in rows if r.get("split", "heldout") == "heldout")), 4),
            "cost_usd_per_case_mean": round(statistics.mean(costs), 5) if costs else 0.0, "rows": rows}


def main() -> None:
    import argparse
    load_dotenv()
    from edi_price.obs.tracing import setup_tracing
    setup_tracing("edi-price-eval-handwritten")
    ap = argparse.ArgumentParser(description="Run the hand-written held-out cases")
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    ap.add_argument("--provider", default="baseline", choices=["baseline", "openai", "anthropic", "groq", "ollama"])
    a = ap.parse_args()
    a.data = a.data or data_dir()
    rep = evaluate_handwritten(a.data, a.provider)
    print(json.dumps({k: v for k, v in rep.items() if k != "rows"}, indent=2))
    out = a.data / "eval" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{datetime.now():%Y%m%d-%H%M%S}-handwritten-{a.provider}.json").write_text(json.dumps(rep, indent=2, default=str))
