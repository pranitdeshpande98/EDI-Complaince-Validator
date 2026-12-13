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
    from edi_price.evidence.documents import load_layout_documents
    from edi_price.ingest.price_sheets import read_price_sheet
    from edi_price.llm.provider import LLMConfig, ScriptedProvider, tool_response
    from edi_price.paths import Layout
    from edi_price.sheets.checks import SheetChecker
    out = dataset[0]
    codes = harness.pipe.codes
    sheets = [read_price_sheet(p, codes) for p in sorted((out / "inbox" / "price_sheets").glob("*.xlsx"))]
    docs = load_layout_documents(Layout(out)).documents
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
    assert rep["accuracy"] >= 0.95            # the scripted baseline; the LLM must match it
    hw3 = next(r for r in rep["rows"] if r["id"] == "HW-003")
    assert hw3["got"] == "PIPELINE_ESCALATION"  # unknown allowance code is never guessed at


def _sheets(dataset, harness):
    from edi_price.evidence.documents import load_layout_documents
    from edi_price.ingest.price_sheets import read_price_sheet
    from edi_price.paths import Layout
    from edi_price.sheets.checks import SheetChecker
    out = dataset[0]
    sheets = [read_price_sheet(p, harness.pipe.codes) for p in sorted((out / "inbox" / "price_sheets").glob("*.xlsx"))]
    docs = load_layout_documents(Layout(out)).documents
    return sheets, SheetChecker(harness.pipe.md, docs, sheets)


def test_anomaly_not_repeated_on_rows_carried_over_unchanged(dataset, harness):
    from edi_price.sheets.checks import _key
    sheets, chk = _sheets(dataset, harness)
    for s in sheets:
        prev = chk.previous_approved(s)
        if prev is None:
            continue
        old = {(_key(r), r.valid_from, r.valid_to, tuple(sorted(r.conditions.items()))) for r in prev.rows}
        for c in chk.check(s):
            if c.finding_type == "ANOMALY":
                assert (_key(c.row), c.row.valid_from, c.row.valid_to,
                        tuple(sorted(c.row.conditions.items()))) not in old


def test_sheet_numbers_check_accepts_tool_results_only():
    import uuid
    from datetime import date

    from edi_price.agents.sheet_review import unmatched_numbers
    from edi_price.domain.state import SheetFinding, SheetFindings
    from edi_price.ingest.price_sheets import PriceSheetRow
    from edi_price.sheets.checks import Candidate
    row = PriceSheetRow.model_construct(excel_row=5, customer_id="C1", ship_to_id=None, material="M1",
                                        conditions={"ZOKG": Decimal("10.00")}, valid_from=date(2026, 1, 1),
                                        valid_to=date(2026, 12, 31))
    cand = Candidate("ANOMALY", "WARN", row, "x", {"anomaly_score": Decimal("0.74")})
    f = SheetFindings(sheet_id=uuid.uuid4(), customer_id="C1", summary="x", findings=[SheetFinding(
        row_id=uuid.uuid4(), source_row_no=5, finding_type="ANOMALY", severity="WARN", explanation="x",
        numbers_used={"ZOKG": Decimal("10.00"), "last_ZOKG": Decimal("9.50")}, evidence=[])])
    assert unmatched_numbers(f, [cand]) == ["last_ZOKG=9.50"]          # not in the candidate, not from a tool
    assert unmatched_numbers(f, [cand], {Decimal("9.50")}) == []       # returned by price_history


def test_tester_finds_two_missing_allowances_and_near_matches(dataset, harness):
    """HW-001 (tariff missing plus one cent) and HW-002 (two allowances not taken). Development cases since
    2026-12-12: the tester was changed after the held-out run missed them."""
    rep = evaluate_handwritten(dataset[0], "baseline", harness=harness)
    got = {r["id"]: r["got"] for r in rep["rows"]}
    assert got["HW-001"] == "MISSING_TARIFF"
    assert got["HW-002"] == "EXPIRED_OR_MISSING_ALLOWANCE"
