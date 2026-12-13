"""Phase 3: price-sheet review and hand-written held-out cases."""
from decimal import Decimal

import pytest

from edi_price.evals.handwritten import accepted, evaluate_handwritten, formula
from edi_price.evals.sheet_eval import evaluate_sheets


@pytest.fixture(scope="module")
def harness(dataset):
    from edi_price.evals.agent_eval import Harness
    return Harness(dataset[0])


def test_sheet_review_catches_every_seeded_error(dataset, harness):
    rep = evaluate_sheets(dataset[0], "baseline", index=harness.index)
    assert rep["recall"] == 1.0, rep["recall_per_type"]
    assert rep["high_false_flags"] == 0
    assert rep["numbers_match_rate"] == 1.0 and rep["agent_failures"] == 0


def test_sheet_agent_cannot_dismiss_code_findings(dataset, harness):
    from edi_price.agents.runtime import AgentFailed
    from edi_price.agents.sheet_review import run_sheet_review
    from edi_price.evidence.documents import load_documents
    from edi_price.ingest.price_sheets import read_price_sheet
    from edi_price.llm.provider import LLMConfig, ScriptedProvider, tool_response
    from edi_price.sheets.checks import SheetChecker
    out = dataset[0]
    codes = harness.pipe.codes
    sheets = [read_price_sheet(p, codes) for p in sorted((out / "inbox" / "price_sheets").glob("*.xlsx"))]
    docs, _ = load_documents(out / "documents")
    chk = SheetChecker(harness.pipe.md, docs, sheets)
    draft = next(s for s in sheets if s.is_draft)
    cands = [c for c in chk.check(draft) if c.severity == "HIGH"][:1]

    def dismiss(system, messages, tools):
        return tool_response("submit_findings", {"findings": [{"candidate_id": "c1", "keep": False, "severity": "INFO",
                                                               "explanation": "fine"}], "summary": "x"})
    with pytest.raises(AgentFailed):
        run_sheet_review(cands[0].customer_id, "x", draft, cands, harness.index, harness.pipe.store,
                         ScriptedProvider(dismiss), LLMConfig(provider="anthropic"))


def test_formula_evaluator_is_safe():
    env = {"expected": Decimal("23.90"), "ZOKT": Decimal("1.20"), "pack": Decimal("12")}
    assert formula("expected - ZOKT", env) == Decimal("22.70")
    assert formula("round2((expected - ZOKT) / pack)", env) == Decimal("1.89")
    for bad in ["__import__('os')", "open('x')", "expected.__class__", "[1][0]"]:
        with pytest.raises(ValueError):
            formula(bad, env)


def test_accepted_outcomes():
    assert accepted([["MISSING_TARIFF", "UOM_MISMATCH"], "ESCALATE"]) == {"MISSING_TARIFF+UOM_MISMATCH", "ESCALATE"}


def test_handwritten_cases_run_end_to_end(dataset, harness):
    rep = evaluate_handwritten(dataset[0], "baseline", harness=harness)
    assert rep["cases"] == 20 and not [r for r in rep["rows"] if r.get("status") == "NO_BASE_LINE"]
    assert rep["accuracy"] >= 0.85            # the scripted baseline; the LLM must beat it
    hw3 = next(r for r in rep["rows"] if r["id"] == "HW-003")
    assert hw3["got"] == "PIPELINE_ESCALATION"  # unknown allowance code is never guessed at
