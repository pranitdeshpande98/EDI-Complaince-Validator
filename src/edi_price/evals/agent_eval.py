"""Agent evals (Phase 2 gate) and retrieval evals.

    uv run edi-price-eval-agents --data data --split dev --provider anthropic   # needs ANTHROPIC_API_KEY
    uv run edi-price-eval-agents --data data --split dev --provider openai      # needs OPENAI_API_KEY
    uv run edi-price-eval-agents --data data --split dev --provider groq        # needs GROQ_API_KEY
    uv run edi-price-eval-agents --data data --split dev --provider baseline    # no model: tools-only baseline
    uv run edi-price-eval-retrieval --data data                                 # no model

Reported numbers come from the held-out `test` split on the hosted model; `dev` is for tuning.
"""
from __future__ import annotations

import json
import statistics
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from edi_price.agents.context import build_case_input
from edi_price.agents.workflow import Deps, pending_question, start
from edi_price.domain.state import Diagnosis, JudgeVerdict
from edi_price.evals.tools_eval import MAP_ONLY
from edi_price.evidence.documents import load_layout_documents
from edi_price.evidence.embeddings import default_embedder
from edi_price.evidence.index import EvidenceIndex
from edi_price.llm.provider import LLMConfig, LLMProvider
from edi_price.paths import data_dir
from edi_price.pipeline.early_warning import Pipeline


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(x) for x in p.read_text().splitlines() if x]


class Harness:
    """Shared setup: pipeline results, evidence index and doc_key lookup."""

    def __init__(self, data_dir: Path):
        self.data = data_dir
        self.pipe = Pipeline(data_dir)
        res = self.pipe.run()
        self.early = {r.key: r for r in res["early"]}
        self.blocked = {r.key: r for r in res["blocked"] if r.escalate != "EDI_MISSING"}
        loaded = load_layout_documents(self.pipe.lay)
        docs, self.quarantined = loaded.documents, loaded.quarantined
        self.index = EvidenceIndex(docs, default_embedder(cache_dir=data_dir / ".cache"))
        self.doc_key = {d.doc_id: d.doc_key for d in docs}

    def line_for(self, lb: dict):
        key = (lb["customer_id"], lb["po_number"], lb["po_version"], lb["line_no"])
        line = (self.blocked.get(key) if lb.get("blocked_in_sap") else None) or self.early.get(key)
        rpo = self.pipe.by_key.get((lb["customer_id"], lb["po_number"], lb["po_version"]))
        return rpo, line


def _spread(labels: list[dict], limit: int | None) -> list[dict]:
    """With --limit, take cases round-robin across categories so a small run covers every cause."""
    if not limit or limit >= len(labels):
        return labels
    groups: dict[str, list[dict]] = defaultdict(list)
    for lb in labels:
        groups[lb["categories"][0] if lb["categories"] else "ESCALATE"].append(lb)
    out: list[dict] = []
    while len(out) < limit:
        for k in sorted(groups):
            if groups[k] and len(out) < limit:
                out.append(groups[k].pop(0))
    return out


def _provider(name: str, cfg: LLMConfig) -> LLMProvider:
    if name == "baseline":
        from edi_price.agents.baseline import BaselineProvider
        return BaselineProvider()
    from edi_price.llm.provider import make_provider
    return make_provider(cfg)


def evaluate_agents(data_dir: Path, split: str = "dev", provider_name: str = "baseline", limit: int | None = None,
                    harness: Harness | None = None) -> dict:
    h = harness or Harness(data_dir)
    cfg = LLMConfig(provider=None if provider_name == "baseline" else provider_name)
    provider = _provider(provider_name, cfg)
    all_labels = _jsonl(data_dir / "eval" / f"{split}.jsonl")
    # Same rule as the tools eval: SAP's blocked line of a revised PO belongs to the newest version. A mapping
    # error on a superseded version has nothing left to diagnose (its raw EDI was right), so it is not scored.
    latest: dict[tuple, int] = {}
    for (cid, po, v) in h.pipe.by_key:
        latest[(cid, po)] = max(v, latest.get((cid, po), 0))
    superseded = [lb for lb in all_labels if lb.get("blocked_in_sap") and lb["categories"]
                  and set(lb["categories"]) <= MAP_ONLY and lb["po_version"] < latest.get((lb["customer_id"], lb["po_number"]), 0)]
    labels = _spread([lb for lb in all_labels if lb not in superseded], limit)
    rows, latency, costs = [], [], []
    for lb in labels:
        if lb["should_escalate"]:                       # handled before any agent: deterministic escalation
            rpo, line = h.line_for(lb) if lb["line_no"] else (None, None)
            caught = lb["escalation_trigger"] == "UNKNOWN_PARTY" or (line is not None and line.escalate is not None)
            rows.append({"case_key": lb["case_key"], "label": [], "pred": [], "should_escalate": True,
                         "escalated": caught, "status": "ESCALATED_BY_PIPELINE"})
            continue
        rpo, line = h.line_for(lb)
        if rpo is None or line is None or line.waterfall is None:
            rows.append({"case_key": lb["case_key"], "label": lb["categories"], "pred": [], "should_escalate": False,
                         "escalated": False, "status": "NOT_FOUND"})
            continue
        case = build_case_input(h.pipe, rpo, line)
        t = time.monotonic()
        try:
            _, _, out = start(Deps(case, h.index, h.pipe.store, provider, cfg, uuid.uuid4()))
        except Exception as e:      # one bad case must not stop the eval: record it and go on
            latency.append(time.monotonic() - t)
            rows.append({"case_key": lb["case_key"], "label": lb["categories"], "pred": [], "should_escalate": False,
                         "escalated": False, "status": "CRASHED", "error": f"{type(e).__name__}: {e}"[:300],
                         "numbers_ok": False, "citation_ok": False, "action": None,
                         "expected_action": lb["recommended_action"]})
            print(f"  ! {lb['case_key']}: {type(e).__name__}: {str(e)[:120]}")
            continue
        latency.append(time.monotonic() - t)
        q = pending_question(out)
        shown = f"AWAITING_HUMAN ({(q.get('question') or {}).get('trigger')})" if q else out.get("status")
        print(f"  {len(rows) + 1:>3}/{len(labels)} {lb['case_key']}: {shown}")
        diag = Diagnosis.model_validate(out["diagnosis"]) if out.get("diagnosis") else None
        verdict = JudgeVerdict.model_validate(out["verdict"]) if out.get("verdict") else None
        cost = sum(r["cost_usd"] or 0 for r in out.get("runs", []))
        costs.append(cost)
        cited = sorted({h.doc_key.get(e.doc_id) for e in diag.evidence}) if diag else []
        rows.append({
            "case_key": lb["case_key"], "label": lb["categories"],
            "pred": [c.value for c in diag.categories] if diag else [],
            "should_escalate": False,
            # a high-amount confirmation is a mandatory review, not a failure to decide
            "escalated": q is not None and (q.get("question") or {}).get("trigger") != "HIGH_AMOUNT",
            "confirmation": q is not None and (q.get("question") or {}).get("trigger") == "HIGH_AMOUNT",
            "status": "AWAITING_HUMAN" if q else out.get("status"), "question": (q or {}).get("question"),
            "action": diag.recommended_action.value if diag else None, "expected_action": lb["recommended_action"],
            "cited": cited, "expected_evidence": lb["expected_evidence"],
            "citation_ok": bool(set(cited) & set(lb["expected_evidence"])),
            "numbers_ok": all(c.passed for c in verdict.rule_checks if c.name.startswith("numbers")) if verdict else False,
            "rubric": verdict.rubric if verdict else None, "verdict": verdict.verdict.value if verdict else None,
            "failed_checks": [c.name for c in verdict.rule_checks if not c.passed] if verdict else [],
            "judge_reasons": (verdict.reasons or [])[:3] if verdict else [],
            "confidence": diag.confidence if diag else None,
            "prompt_versions": sorted({r["prompt_version"] for r in out.get("runs", [])}),
            "revisions": out.get("revise_count", 0), "cost_usd": cost, "latency_s": round(latency[-1], 2),
            "refused_tools": sum(len(r["refused_tools"]) for r in out.get("runs", []))})
    report = _score(rows, latency, costs, provider_name, split, cfg)
    report["superseded_mapping_cases_skipped"] = len(superseded)
    return report


def _score(rows: list[dict], latency: list[float], costs: list[float], provider: str, split: str, cfg: LLMConfig) -> dict:
    agent = [r for r in rows if r["status"] not in ("ESCALATED_BY_PIPELINE", "NOT_FOUND")]
    tp, fp, fn = Counter(), Counter(), Counter()
    for r in agent:
        if r["escalated"]:
            fn[r["label"][0]] += 1
            continue
        if set(r["pred"]) == set(r["label"]):
            tp[r["label"][0]] += 1
        else:
            fn[r["label"][0]] += 1
            for p in r["pred"]:
                fp[p] += 1
    cats = sorted(set(tp) | set(fn) | set(fp))
    f1 = {}
    for c in cats:
        prec = tp[c] / (tp[c] + fp[c]) if tp[c] + fp[c] else 0.0
        rec = tp[c] / (tp[c] + fn[c]) if tp[c] + fn[c] else 0.0
        f1[c] = round(2 * prec * rec / (prec + rec), 4) if prec + rec else 0.0
    decided = [r for r in agent if not r["escalated"]]
    rub = [statistics.mean(r["rubric"].values()) for r in agent if r.get("rubric")]
    esc_should = [r for r in rows if r["should_escalate"]]
    report = {
        "provider": provider, "split": split, "at": datetime.now().isoformat(timespec="seconds"),
        "cases": len(rows), "agent_cases": len(agent),
        "category_accuracy": round(sum(1 for r in decided if set(r["pred"]) == set(r["label"])) / max(1, len(agent)), 4),
        "category_macro_f1": round(statistics.mean(f1.values()), 4) if f1 else 0.0,
        "per_category_f1": f1,
        "escalated_by_agent_rate": round(sum(r["escalated"] for r in agent) / max(1, len(agent)), 4),
        "high_amount_confirmations": sum(r.get("confirmation", False) for r in agent),
        "pipeline_escalation_recall": round(sum(r["escalated"] for r in esc_should) / len(esc_should), 4)
        if esc_should else None,
        "numbers_match_rate": round(sum(r["numbers_ok"] for r in agent) / max(1, len(agent)), 4),
        "citation_correct_rate": round(sum(r["citation_ok"] for r in agent) / max(1, len(agent)), 4),
        "action_match_rate": round(sum(r["action"] == r["expected_action"] for r in decided) / max(1, len(decided)), 4),
        "judge_rubric_mean": round(statistics.mean(rub), 2) if rub else None,
        "refused_tool_calls": sum(r.get("refused_tools", 0) for r in agent),
        "cost_usd_per_case_mean": round(statistics.mean(costs), 5) if costs else 0.0,
        "latency_s_p95": round(sorted(latency)[int(0.95 * (len(latency) - 1))], 2) if latency else 0.0,
        "targets": cfg.targets,
        "errors": Counter(r["status"] for r in agent
                          if r["status"] not in ("READY_FOR_REVIEW", "AWAITING_HUMAN") and not r["escalated"]),
        "rows": rows,
    }
    return report


def evaluate_retrieval(data_dir: Path, harness: Harness | None = None, k: int = 5) -> dict:
    """Does hypothesis-driven retrieval find the labeled evidence in the top k, without leaking customers?"""
    from edi_price.agents.baseline import FIRST_TOOL, _decide
    from edi_price.agents.root_cause import EvidenceTools
    h = harness or Harness(data_dir)
    per = defaultdict(lambda: [0, 0])
    leaks = 0
    labels = [lb for lb in _jsonl(data_dir / "labels" / "labels.jsonl") if lb["categories"]]
    for lb in labels[:: max(1, len(labels) // 600)]:
        rpo, line = h.line_for(lb)
        if rpo is None or line is None or line.waterfall is None:
            continue
        case = build_case_input(h.pipe, rpo, line)
        ev = EvidenceTools(h.index, h.pipe.store, case)
        cats, cand, _ = _decide(case.for_agent() | {"candidates": case.candidates})
        name, args = FIRST_TOOL[cats[0]](case.for_agent(), cand.get("detail", {}))
        tool = next(t for t in ev.tools() if t.name == name)
        hits = tool.fn(**args)[:k]
        hits += ev.tools()[0].fn(query=f"{lb['categories'][0].replace('_', ' ').lower()} {case.material}", k=k)[:k]
        found = {h.doc_key[ev.retrieved[x["chunk_id"]].doc_id] for x in hits}
        for x in hits:
            c = h.index.chunk(ev.retrieved[x["chunk_id"]].chunk_id)
            leaks += c.customer_id not in (None, case.customer_id)
        per[lb["categories"][0]][0] += 1
        per[lb["categories"][0]][1] += bool(found & set(lb["expected_evidence"]))
    total = sum(v[0] for v in per.values())
    return {"k": k, "cases": total, "recall_at_k": round(sum(v[1] for v in per.values()) / max(1, total), 4),
            "per_category": {c: round(v[1] / v[0], 4) for c, v in sorted(per.items())},
            "cross_customer_hits": leaks, "quarantined_documents": len(h.quarantined)}


def _write(report: dict, data_dir: Path, name: str) -> Path:
    out = data_dir / "eval" / "reports"
    out.mkdir(parents=True, exist_ok=True)
    p = out / f"{datetime.now():%Y%m%d-%H%M%S}-{name}.json"
    p.write_text(json.dumps(report, indent=2, default=str))
    return p


def main_agents() -> None:
    import argparse

    from edi_price.llm.provider import load_dotenv
    load_dotenv()
    from edi_price.obs.tracing import setup_tracing
    setup_tracing("edi-price-eval-agents")
    ap = argparse.ArgumentParser(description="Run the agent eval")
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    ap.add_argument("--split", default="dev", choices=["dev", "test"])
    ap.add_argument("--provider", default="baseline", choices=["baseline", "openai", "anthropic", "groq", "ollama"])
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    a.data = a.data or data_dir()
    rep = evaluate_agents(a.data, a.split, a.provider, a.limit)
    path = _write(rep, a.data, f"agents-{a.provider}-{a.split}")
    print(json.dumps({k: v for k, v in rep.items() if k != "rows"}, indent=2, default=str))
    misses = [r for r in rep["rows"] if r.get("pred") is not None and r["label"]
              and (r.get("escalated") or set(r.get("pred") or []) != set(r["label"]))]
    if misses:
        print(f"\n{len(misses)} cases not decided correctly (label -> prediction / question):")
        for r in misses[:40]:
            q = (r.get("question") or {}).get("text", "")
            print(f"  {r['case_key']}: {r['label']} -> {r.get('pred')} conf={r.get('confidence')} "
                  f"{('| asked: ' + q[:90]) if r.get('escalated') else ''}")
            if r.get("failed_checks") or r.get("judge_reasons"):
                print(f"      last verdict {r.get('verdict')}: checks failed {r.get('failed_checks')}; "
                      f"judge: {' / '.join(x[:120] for x in r.get('judge_reasons', []))}")
    print(f"full report: {path}")


def main_retrieval() -> None:
    import argparse
    ap = argparse.ArgumentParser(description="Run the retrieval eval")
    ap.add_argument("--data", type=data_dir, default=None, help="data folder (default: DATA_DIR, else data/ in the project)")
    a = ap.parse_args()
    print(json.dumps(evaluate_retrieval(a.data or data_dir()), indent=2))
