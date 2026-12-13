"""A1 eval: does the price-sheet review catch every seeded error without flagging clean rows?

    uv run edi-price-eval-sheets --data data --provider baseline   # code checks only
    uv run edi-price-eval-sheets --data data --provider openai
"""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from edi_price.agents.runtime import AgentFailed
from edi_price.agents.sheet_review import run_sheet_review, unmatched_numbers
from edi_price.config.models import load_condition_types
from edi_price.evidence.documents import load_layout_documents
from edi_price.evidence.embeddings import default_embedder
from edi_price.evidence.index import EvidenceIndex
from edi_price.ingest.price_sheets import read_price_sheet
from edi_price.ingest.sap_exports import MasterData
from edi_price.llm.provider import LLMConfig, load_dotenv
from edi_price.paths import Layout, data_dir
from edi_price.pricing.store import PriceStore
from edi_price.sheets.checks import SheetChecker

REPO = Path(__file__).resolve().parents[3]


def evaluate_sheets(data_dir: Path, provider_name: str = "baseline", index: EvidenceIndex | None = None) -> dict:
    from edi_price.evals.agent_eval import _provider
    codes = [t.code for t in load_condition_types(REPO / "config" / "condition_types.yaml").condition_types]
    lay = Layout(data_dir).check()
    sheets = [read_price_sheet(p, codes) for p in sorted(lay.price_sheets.glob("*.xlsx"))]
    docs = load_layout_documents(lay).documents
    index = index or EvidenceIndex(docs, default_embedder(cache_dir=data_dir / ".cache"))
    md = MasterData(lay.sap_exports)
    checker = SheetChecker(md, docs, sheets)
    store = PriceStore(sheets)
    cfg = LLMConfig(provider=None if provider_name == "baseline" else provider_name)
    provider = _provider(provider_name, cfg)
    labels = [json.loads(x) for x in (data_dir / "labels" / "sheet_labels.jsonl").read_text().splitlines() if x]

    found, total = Counter(), Counter(lb["finding_type"] for lb in labels)
    false_flags, dismissed_anomalies, costs, crashed, nums = Counter(), 0, [], 0, []
    for sheet in sheets:
        cands = checker.check(sheet)
        lab = {(lb["excel_row"], lb["finding_type"]) for lb in labels if lb["file"] == sheet.file_name}
        by_cust: dict[str, list] = defaultdict(list)
        for c in cands:
            by_cust[c.customer_id].append(c)
        kept = []
        for cid, cs in sorted(by_cust.items()):
            seen: set = set()
            try:
                res, rec = run_sheet_review(cid, md.names.get(cid, cid), sheet, cs, index, store, provider, cfg, seen)
            except AgentFailed as e:
                crashed += 1
                print(f"  ! {sheet.file_name} {cid}: {e.reason[:120]}")
                continue
            costs.append(rec.cost_usd or 0)
            bad = unmatched_numbers(res, cs, seen)
            nums.append(not bad)
            if bad:
                print(f"  ? {sheet.file_name} {cid}: numbers not found in candidates or tool results: {bad[:6]}")
            kept += res.findings
            dismissed_anomalies += sum(1 for c in cs if c.finding_type == "ANOMALY") - \
                sum(1 for f in res.findings if f.finding_type.value == "ANOMALY")
        print(f"  {sheet.file_name}: {len(cands)} candidates, {len(kept)} reported")
        for lb in labels:
            if lb["file"] == sheet.file_name:
                found[lb["finding_type"]] += any(
                    f.finding_type.value == lb["finding_type"] and f.source_row_no in (lb["excel_row"], lb["excel_row"] + 1)
                    for f in kept)
        for f in kept:
            ok = (f.source_row_no, f.finding_type.value) in lab or (
                f.finding_type.value == "OVERLAPPING_DATES" and (f.source_row_no - 1, "OVERLAPPING_DATES") in lab)
            if not ok:
                false_flags[("draft" if sheet.is_draft else "approved", f.finding_type.value, f.severity)] += 1
    return {
        "provider": provider_name, "at": datetime.now().isoformat(timespec="seconds"),
        "sheets": len(sheets), "seeded_errors": sum(total.values()),
        "recall": round(sum(found.values()) / max(1, sum(total.values())), 4),
        "recall_per_type": {k: f"{found[k]}/{v}" for k, v in sorted(total.items())},
        "false_flags": {" / ".join(k): v for k, v in sorted(false_flags.items())},
        "high_false_flags": sum(v for k, v in false_flags.items() if k[2] == "HIGH"),
        "anomalies_dismissed": dismissed_anomalies,
        "numbers_match_rate": round(sum(nums) / max(1, len(nums)), 4),
        "agent_failures": crashed,
        "cost_usd_per_customer_review": round(statistics.mean(costs), 5) if costs else 0.0,
    }


def main() -> None:
    import argparse
    load_dotenv()
    from edi_price.obs.tracing import setup_tracing
    setup_tracing("edi-price-eval-sheets")
    ap = argparse.ArgumentParser(description="Run the price-sheet review eval")
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    ap.add_argument("--provider", default="baseline", choices=["baseline", "openai", "anthropic", "groq", "ollama"])
    a = ap.parse_args()
    a.data = a.data or data_dir()
    rep = evaluate_sheets(a.data, a.provider)
    print(json.dumps(rep, indent=2))
    out = a.data / "eval" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{datetime.now():%Y%m%d-%H%M%S}-sheets-{a.provider}.json").write_text(json.dumps(rep, indent=2))
