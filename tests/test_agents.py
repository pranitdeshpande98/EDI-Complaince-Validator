"""Workflow, judge and guardrail tests with scripted models (no API key needed)."""
import uuid
from decimal import Decimal

import pytest

from edi_price.agents.baseline import BaselineProvider, root_cause_script
from edi_price.agents.context import build_case_input
from edi_price.agents.workflow import Deps, pending_question, resume, start
from edi_price.evals.agent_eval import Harness, evaluate_agents, evaluate_retrieval
from edi_price.llm.provider import LLMConfig, ScriptedProvider, tool_response


@pytest.fixture(scope="module")
def harness(dataset):
    out, _ = dataset
    return Harness(out)


def _case(harness, want_high: bool | None = None, category: str | None = None):
    import json
    for x in (harness.data / "labels" / "labels.jsonl").read_text().splitlines():
        lb = json.loads(x)
        if not lb["categories"] or lb["po_version"] != 1 or (category and lb["categories"][0] != category):
            continue
        rpo, line = harness.line_for(lb)
        if rpo is None or line is None or line.waterfall is None:
            continue
        case = build_case_input(harness.pipe, rpo, line)
        high = (case.amount_at_stake or 0) > case.review_amount_usd
        if want_high is None or high == want_high:
            return case
    raise LookupError


def _deps(harness, case, provider):
    return Deps(case, harness.index, harness.pipe.store, provider, LLMConfig(provider="anthropic"), uuid.uuid4())


def test_baseline_end_to_end_on_dev(harness):
    rep = evaluate_agents(harness.data, "dev", "baseline", harness=harness)
    assert rep["category_accuracy"] >= 0.9
    assert rep["numbers_match_rate"] == 1.0
    assert rep["citation_correct_rate"] >= 0.9
    assert rep["refused_tool_calls"] == 0
    assert rep["pipeline_escalation_recall"] == 1.0


def test_retrieval_finds_labeled_evidence_without_leaks(harness):
    rep = evaluate_retrieval(harness.data, harness)
    assert rep["recall_at_k"] >= 0.95
    assert rep["cross_customer_hits"] == 0


def test_low_amount_case_is_ready_for_review(harness):
    case = _case(harness, want_high=False, category="MISSING_TARIFF")
    _, _, out = start(_deps(harness, case, BaselineProvider()))
    assert out["status"] == "READY_FOR_REVIEW" and pending_question(out) is None
    assert out["history"][-1] == "READY_FOR_REVIEW"


def test_high_amount_pauses_for_a_person_and_resumes(harness):
    case = _case(harness, want_high=True)
    graph, config, out = start(_deps(harness, case, BaselineProvider()))
    q = pending_question(out)
    assert q and q["question"]["trigger"] == "HIGH_AMOUNT" and q["question"]["required_role"] == "PRICING_MGR"
    out2 = resume(graph, config, {"user": "pm1", "choice": "Confirm"})
    assert out2["status"] == "READY_FOR_REVIEW"
    assert out2["human_answers"] == [{"user": "pm1", "choice": "Confirm"}]


def _bad_then_good():
    state = {"n": 0}

    def script(system, messages, tools):
        if {"name": "submit_verdict"} and any(t["name"] == "submit_verdict" for t in tools):
            return tool_response("submit_verdict", {"verdict": "PASS", "rubric": {"clear": 4, "correct": 4, "actionable": 4}})
        r = root_cause_script(system, messages, tools)
        if r.tool_calls[0].name == "submit_diagnosis":
            state["n"] += 1
            if state["n"] == 1:          # first answer invents a number
                args = dict(r.tool_calls[0].input)
                args["numbers_used"] = {**args["numbers_used"], "made_up": "123.45"}
                args["explanation"] += " The difference is 123.45."
                return tool_response("submit_diagnosis", args, "bad")
        return r
    return script, state


def test_invented_numbers_are_sent_back_for_revision(harness):
    case = _case(harness, want_high=False, category="MISSING_TARIFF")
    script, state = _bad_then_good()
    _, _, out = start(_deps(harness, case, ScriptedProvider(script)))
    assert state["n"] == 2 and out["revise_count"] == 1
    assert out["status"] == "READY_FOR_REVIEW"
    assert "REVISE" not in out["verdict"]["verdict"]


def test_repeated_failures_go_to_a_person(harness):
    case = _case(harness, want_high=False, category="MISSING_TARIFF")

    def always_bad(system, messages, tools):
        r = root_cause_script(system, messages, tools)
        if r.tool_calls[0].name == "submit_diagnosis":
            args = dict(r.tool_calls[0].input)
            args["numbers_used"] = {"made_up": "999.99"}
            return tool_response("submit_diagnosis", args)
        return r

    _, _, out = start(_deps(harness, case, ScriptedProvider(always_bad)))
    q = pending_question(out)
    assert out["revise_count"] == 2 and q and q["question"]["trigger"] == "JUDGE_FAILED"


def test_tools_outside_the_allowlist_are_refused(harness):
    case = _case(harness, want_high=False, category="MISSING_TARIFF")
    calls = {"n": 0}

    def sneaky(system, messages, tools):
        if any(t["name"] == "submit_verdict" for t in tools):
            return tool_response("submit_verdict", {"verdict": "PASS", "rubric": {"clear": 4, "correct": 4, "actionable": 4}})
        calls["n"] += 1
        if calls["n"] == 1:
            assert "send_email" not in {t["name"] for t in tools}
            return tool_response("send_email", {"to": "x@example.com"}, "evil")
        return root_cause_script(system, [messages[0]] + messages[3:], tools)

    _, _, out = start(_deps(harness, case, ScriptedProvider(sneaky)))
    assert out["runs"][0]["refused_tools"] == ["send_email"]


def test_citing_unretrieved_chunks_is_rejected(harness):
    case = _case(harness, want_high=False, category="MISSING_TARIFF")

    def cite_fake(system, messages, tools):
        r = root_cause_script(system, messages, tools)
        if r.tool_calls[0].name == "submit_diagnosis":
            args = dict(r.tool_calls[0].input, evidence_chunk_ids=[str(uuid.uuid4())])
            return tool_response("submit_diagnosis", args)
        return r

    _, _, out = start(_deps(harness, case, ScriptedProvider(cite_fake)))
    assert out["status"] == "ERROR" and "not retrieved" in out["error"]


def test_mentioning_another_customer_fails_the_judge(harness):
    from edi_price.agents.judge import rule_checks
    from edi_price.domain.state import Diagnosis
    from edi_price.domain.tools import PriceCandidate
    case = _case(harness, want_high=False, category="MISSING_TARIFF")
    other = next(t for t in case.other_customer_terms if t.isdigit())
    d = Diagnosis(case_line_id=uuid.uuid4(), categories=["MISSING_TARIFF"], recommended_action="CONTACT_CUSTOMER",
                  explanation=f"Customer {other} has the same issue as this customer.", numbers_used={},
                  no_evidence_reason="test", confidence=0.9)
    checks = {c.name: c.passed for c in rule_checks(d, case, harness.index,
                                                    [PriceCandidate.model_validate(c) for c in case.candidates])}
    assert checks["no_cross_customer"] is False
    assert Decimal("0") == Decimal("0")


def test_numbers_with_dollar_signs_and_units_are_accepted(harness):
    from edi_price.agents.root_cause import parse_number
    assert parse_number("a", "$1.20") == Decimal("1.20")
    assert parse_number("a", "1,234.50") == Decimal("1234.50")
    assert parse_number("a", "1.20 per CS") == Decimal("1.20")
    assert parse_number("a", 1.2) == Decimal("1.2")
    with pytest.raises(ValueError):
        parse_number("a", "between 1.20 and 2.40")
    case = _case(harness, want_high=False, category="MISSING_TARIFF")

    def dollars(system, messages, tools):
        if any(t["name"] == "submit_verdict" for t in tools):
            return tool_response("submit_verdict", {"verdict": "PASS", "rubric": {"clear": 4, "correct": 4, "actionable": 4}})
        r = root_cause_script(system, messages, tools)
        if r.tool_calls[0].name == "submit_diagnosis":
            args = dict(r.tool_calls[0].input)
            args["numbers_used"] = {k: f"${v}" for k, v in args["numbers_used"].items()}
            return tool_response("submit_diagnosis", args)
        return r

    _, _, out = start(_deps(harness, case, ScriptedProvider(dollars)))
    assert out["status"] == "READY_FOR_REVIEW"


def test_limit_spreads_cases_across_categories():
    from edi_price.evals.agent_eval import _spread
    labels = [{"categories": [c]} for c in ["A"] * 5 + ["B"] * 5 + ["C"] * 5] + [{"categories": []}]
    picked = _spread(labels, 8)
    assert len(picked) == 8 and {(p["categories"] or ["ESCALATE"])[0] for p in picked} == {"A", "B", "C", "ESCALATE"}
