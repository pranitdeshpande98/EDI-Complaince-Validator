"""Phase 4 billing-check eval: flags vs generated labels, rule score vs ML model. No LLM, no cost.

    uv run edi-price-eval-billing --data data
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from edi_price.billing.check import BillingChecker
from edi_price.billing.ml import dollar_capture, train
from edi_price.paths import data_dir
from edi_price.pipeline.early_warning import Pipeline


def evaluate_billing(data_dir: Path, model_dir: Path | None = None) -> dict:
    t0 = time.time()
    pipe = Pipeline(data_dir)
    res = pipe.run()
    open_cases = {(r.customer_id, r.po_number, r.po_version) for r in res["early"] + res["blocked"]
                  if r.flagged or r.escalate}
    checker = BillingChecker(pipe, early=res["early"], open_cases=open_cases)
    per_file, flags = [], []
    for f in checker.files():
        s = time.time()
        flags.extend(checker.check_file(f))
        per_file.append(time.time() - s)

    labels = {(lb["customer_id"], lb["customer_po"], lb["sales_order"], lb["item"]): lb
              for lb in map(json.loads, (data_dir / "labels" / "billing_labels.jsonl").read_text().splitlines())}
    risky = {k for k, lb in labels.items() if lb["risky"]}
    over = [f for f in flags if f.kind == "OVERBILLED"]
    over_keys = {f.key for f in over}
    ded_usd = {k: float(lb["deducted_amount"]) for k, lb in labels.items() if lb["deducted"]}
    total_ded = sum(ded_usd.get(f.key, 0.0) for f in over)
    hi = [f for f in over if f.priority == "HIGH"]
    ys = [int(f.key in ded_usd) for f in over]

    deducted_keys = {(a.customer_id, a.customer_po, a.sales_order, a.item) for a in checker.ar}
    data_end = max(a.deduction_date for a in checker.ar) if checker.ar else max(f.deadline for f in over).date()
    model = train(flags, deducted_keys, data_end, model_dir or data_dir / "models" / "deduction_risk")

    report = {
        "at": datetime.now().isoformat(timespec="seconds"),
        "billing_files": len(per_file),
        "billed_lines": len(labels),
        "risky_lines": len(risky),
        "overbilled_recall": round(len(risky & over_keys) / max(1, len(risky)), 4),
        "overbilled_precision": round(len(risky & over_keys) / max(1, len(over_keys)), 4),
        "usd_at_risk_flagged": round(sum(float(f.variance_usd) for f in over), 2),
        "high_priority_lines": len(hi),
        "deducted_usd_in_high_priority": round(sum(ded_usd.get(f.key, 0.0) for f in hi) / max(1.0, total_ded), 4),
        "top20_deducted_usd_rule_score": dollar_capture([float(f.rule_score_usd) for f in over], over, ys),
        "top20_deducted_usd_variance_only": dollar_capture([float(f.variance_usd) for f in over], over, ys),
        "underbilled_lines": sum(1 for f in flags if f.kind == "UNDERBILLED"),
        "underbilled_usd": round(sum(float(f.variance_usd) for f in flags if f.kind == "UNDERBILLED"), 2),
        "cannot_compare_lines": sum(1 for f in flags if f.kind == "CANNOT_COMPARE"),
        "case_actions": dict(Counter(f.case_action for f in flags)),
        "check_seconds_per_file_mean": round(statistics.mean(per_file), 3) if per_file else None,
        "check_seconds_per_file_max": round(max(per_file), 3) if per_file else None,
        "ml_model": {k: model.meta[k] for k in ("version", "train_lines", "test_lines", "test_deduction_rate",
                                                 "metrics", "psi_train_vs_test", "drift_alert", "note")},
        "total_seconds": round(time.time() - t0, 1),
    }
    out = data_dir / "eval" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"billing_{datetime.now():%Y%m%d_%H%M%S}.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    a = ap.parse_args()
    a.data = a.data or data_dir()
    print(json.dumps(evaluate_billing(a.data), indent=2))


if __name__ == "__main__":
    main()
