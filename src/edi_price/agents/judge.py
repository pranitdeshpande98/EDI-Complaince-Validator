"""Judge: deterministic rule checks first, then an LLM review only if every rule passes."""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from edi_price.agents.context import CaseInput
from edi_price.agents.runtime import RunRecord, dumps, run_agent
from edi_price.domain.state import Diagnosis, JudgeVerdict, RecommendedAction, RuleCheck, Verdict
from edi_price.domain.tools import PriceCandidate
from edi_price.evidence.index import EvidenceIndex
from edi_price.llm.provider import LLMConfig, LLMProvider, load_prompt
from edi_price.pricing.hypotheses import cause_of

MONEY = re.compile(r"(?<![\d.])(\d{1,7}\.\d{2})(?![\d])")
CENT = Decimal("0.01")

VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["PASS", "REVISE", "ESCALATE"]},
        "reasons": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
        "revise_instructions": {"type": "string"},
        "rubric": {"type": "object", "properties": {k: {"type": "integer", "minimum": 1, "maximum": 5}
                                                    for k in ("clear", "correct", "actionable")},
                   "required": ["clear", "correct", "actionable"]},
    },
    "required": ["verdict", "rubric"],
}


def _collect_numbers(obj, out: set[Decimal]) -> None:
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_numbers(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_numbers(v, out)
    elif isinstance(obj, (int, float, Decimal)) and not isinstance(obj, bool):
        out.add(Decimal(str(obj)).quantize(CENT))
    elif isinstance(obj, str):
        try:
            out.add(Decimal(obj).quantize(CENT))
        except (InvalidOperation, ValueError):
            for m in MONEY.findall(obj):
                out.add(Decimal(m))


def known_numbers(case: CaseInput, evidence_texts: list[str]) -> set[Decimal]:
    nums: set[Decimal] = set()
    _collect_numbers(case.for_agent(), nums)
    for t in evidence_texts:
        nums |= {Decimal(m) for m in MONEY.findall(t)}
    for a in (case.customer_net, case.expected_net, case.sap_net, case.idoc_price):
        for b in (case.customer_net, case.expected_net, case.sap_net, case.idoc_price):
            if a is not None and b is not None:
                d = abs(a - b).quantize(CENT)
                nums |= {d, (d * case.qty).quantize(CENT)}
    return nums


def rule_checks(diag: Diagnosis, case: CaseInput, index: EvidenceIndex, candidates: list[PriceCandidate]) -> list[RuleCheck]:
    checks: list[RuleCheck] = [RuleCheck(name="schema_valid", passed=True)]
    chunks = [index.chunk(r.chunk_id) for r in diag.evidence]
    texts = [c.content for c in chunks if c]
    known = known_numbers(case, texts)

    bad = [f"{k}={v}" for k, v in diag.numbers_used.items() if Decimal(v).quantize(CENT) not in known]
    checks.append(RuleCheck(name="numbers_match_tools", passed=not bad,
                            detail=None if not bad else "not found in tool output: " + ", ".join(bad)))
    in_text = [m for m in MONEY.findall(diag.explanation) if Decimal(m) not in known]
    checks.append(RuleCheck(name="numbers_in_text_match_tools", passed=not in_text,
                            detail=None if not in_text else "numbers in the explanation not found in tool output: "
                            + ", ".join(in_text)))

    missing = [str(r.chunk_id) for r, c in zip(diag.evidence, chunks, strict=True) if c is None]
    checks.append(RuleCheck(name="citations_valid", passed=not missing,
                            detail=None if not missing else f"unknown chunks {missing}"))
    foreign = [str(c.chunk_id) for c in chunks if c and c.customer_id not in (None, case.customer_id)]
    checks.append(RuleCheck(name="citations_customer_scope", passed=not foreign,
                            detail=None if not foreign else f"cites another customer's documents {foreign}"))
    future = [str(c.chunk_id) for c in chunks if c and c.effective_from and c.effective_from > case.po_date]
    checks.append(RuleCheck(name="citations_effective_on_po_date", passed=not future,
                            detail=None if not future else f"documents effective after the PO date {future}"))

    supported = {cause for c in candidates if c.matches for cause in cause_of(c)}
    ok_cat = diag.recommended_action == RecommendedAction.ESCALATE or set(diag.categories) <= supported
    checks.append(RuleCheck(name="category_matches_hypotheses", passed=ok_cat,
                            detail=None if ok_cat else f"categories {[c.value for c in diag.categories]} not supported "
                            f"by any matching hypothesis; supported: {sorted(supported) or 'none'}"))
    leaked = [t for t in case.other_customer_terms if t and t in diag.explanation]
    checks.append(RuleCheck(name="no_cross_customer", passed=not leaked,
                            detail=None if not leaked else "mentions another customer"))
    return checks


def judge(diag: Diagnosis, case: CaseInput, index: EvidenceIndex, candidates: list[PriceCandidate],
          provider: LLMProvider, cfg: LLMConfig) -> tuple[JudgeVerdict, RunRecord | None]:
    checks = rule_checks(diag, case, index, candidates)
    failed = [c for c in checks if not c.passed]
    if failed:                                   # no LLM call: fix the facts first
        return JudgeVerdict(target_type="DIAGNOSIS", target_id=diag.case_line_id, rule_checks=checks,
                            verdict=Verdict.REVISE, reasons=[f"{c.name}: {c.detail}" for c in failed][:10],
                            revise_instructions="; ".join(f"{c.name}: {c.detail}" for c in failed)[:800]), None
    system, version = load_prompt("JUDGE", cfg.prompt_versions.get("JUDGE", "v1"))
    evidence = [{"chunk_id": str(r.chunk_id), "text": f"<untrusted_document>\n{index.chunk(r.chunk_id).content}\n</untrusted_document>"}
                for r in diag.evidence]
    msg = "\n".join(["Case data:", "```json", dumps(case.for_agent()), "```", "Diagnosis:", "```json",
                     dumps(diag), "```", "Cited evidence:", "```json", dumps(evidence), "```",
                     "Code checks (all passed):", dumps(checks)])

    def parse(a: dict) -> JudgeVerdict:
        return JudgeVerdict(target_type="DIAGNOSIS", target_id=diag.case_line_id, rule_checks=checks,
                            verdict=a["verdict"], reasons=a.get("reasons", [])[:10],
                            revise_instructions=a.get("revise_instructions") or (
                                "Address the judge's reasons." if a["verdict"] == "REVISE" else None),
                            rubric=a["rubric"])

    return run_agent(agent="JUDGE", provider=provider, settings=cfg.agents["JUDGE"], llm_config=cfg, system=system,
                     prompt_version=version, user_message=msg, tools=[], submit_name="submit_verdict",
                     submit_schema=VERDICT_SCHEMA, parse=parse)

