"""Phase 1 gate: score the deterministic tools against the generator's scenario labels.

Labels are read from data/labels (files), never by importing synthgen.
"""
from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

from edi_price.paths import data_dir
from edi_price.pipeline.early_warning import LineResult, Pipeline
from edi_price.pricing.hypotheses import cause_of

MAP_ONLY = {"ALLOWANCE_DROPPED_IN_MAPPING", "MAPPING_ERROR_OTHER"}


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines() if x]


def evaluate(data_dir: Path) -> dict:
    pipe = Pipeline(data_dir)
    res = pipe.run()
    early: dict[tuple, LineResult] = {r.key: r for r in res["early"]}
    blocked: dict[tuple, LineResult] = {r.key: r for r in res["blocked"] if r.escalate != "EDI_MISSING"}
    labels = _jsonl(data_dir / "labels" / "labels.jsonl")
    clean = _jsonl(data_dir / "labels" / "clean_sample.jsonl")

    latest = {}
    for lb in labels:
        k = (lb["customer_id"], lb["po_number"])
        latest[k] = max(latest.get(k, 0), lb["po_version"])
    superseded = 0
    labeled_keys = set()
    esc_expected = esc_found = 0
    ew_expected = ew_found = 0
    per_cat = defaultdict(lambda: {"n": 0, "covered": 0, "single": 0, "unique": 0})
    misses: list[dict] = []
    for lb in labels:
        if lb["should_escalate"]:
            esc_expected += 1
            if lb["escalation_trigger"] == "UNKNOWN_PARTY":
                hit = any(r.escalate == "UNKNOWN_PARTY" and r.po_number == lb["po_number"] for r in res["early"])
            else:
                key = (lb["customer_id"], lb["po_number"], lb["po_version"], lb["line_no"])
                hit = key in early and early[key].escalate in ("NO_PRICE_ROW", "UNKNOWN_ITEM")
            esc_found += hit
            continue
        key = (lb["customer_id"], lb["po_number"], lb["po_version"], lb["line_no"])
        labeled_keys.add(key)
        cats = lb["categories"]
        if lb["blocked_in_sap"] and lb["po_version"] < latest[(lb["customer_id"], lb["po_number"])]:
            superseded += 1          # SAP rows of a revised PO are analysed against the newest version
            if cats[0] not in MAP_ONLY:
                ew_expected += 1
                ew_found += bool(key in early and early[key].flagged)
            continue
        if cats[0] not in MAP_ONLY:
            ew_expected += 1
            ew_found += bool(key in early and early[key].flagged)
        r = blocked.get(key) if lb["blocked_in_sap"] else early.get(key)
        causes: set[str] = set()
        if r is not None:
            for c in r.candidates:
                if c.matches:
                    causes |= set(cause_of(c))
        pc = per_cat[cats[0]]
        pc["n"] += 1
        covered = set(cats) <= causes
        pc["covered"] += covered
        if len(cats) == 1:
            pc["single"] += 1
            pc["unique"] += covered and causes == set(cats)
        if not covered and len(misses) < 20:
            misses.append({"case_key": lb["case_key"], "categories": cats, "subtype": lb.get("subtype"),
                           "matched": sorted(causes)})

    unlabeled_flags = [r for r in res["early"] if r.flagged and not r.escalate and r.key not in labeled_keys]
    clean_flagged = sum(1 for c in clean
                        if (k := (c["customer_id"], c["po_number"], 1, c["line_no"])) in early and early[k].flagged)
    traced_expected = [p for p in pipe.pos if not p.unknown_duns]
    report = {
        "pos": len(pipe.pos),
        "traceability": round(sum(1 for p in traced_expected if p.customer_id and p.ship_to_id)
                              / max(1, len(traced_expected)), 4),
        "escalation_recall": round(esc_found / max(1, esc_expected), 4),
        "early_warning_recall": round(ew_found / max(1, ew_expected), 4),
        "early_warning_false_flags": len(unlabeled_flags),
        "clean_sample_flagged": clean_flagged,
        "blocked_lines": len(res["blocked"]),
        "superseded_versions_skipped": superseded,
        "blocked_without_edi": sum(1 for m in res["matches"] if m.problem == "EDI_MISSING"),
        "hypothesis_coverage": {k: round(v["covered"] / v["n"], 4) for k, v in sorted(per_cat.items())},
        "single_cause_unique_rate": {k: round(v["unique"] / max(1, v["single"]), 4) for k, v in sorted(per_cat.items())},
        "coverage_misses_sample": misses,
    }
    return report


def _default(o):
    if isinstance(o, Decimal):
        return str(o)
    raise TypeError(o)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Score Phase 1 tools against generated labels")
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    a = ap.parse_args()
    a.data = a.data or data_dir()
    print(json.dumps(evaluate(a.data), indent=2, default=_default))


if __name__ == "__main__":
    main()
