"""Case-chat guardrails and the trace file, without a database or a model."""
import json
from decimal import Decimal

from edi_price.agents.chat import FALLBACK, check_answer, money, numbers_in, run_chat
from edi_price.llm.provider import LLMConfig, ScriptedProvider, tool_response


class FakeTools:
    """The shape run_chat needs: one case, what tools returned, what they retrieved."""
    def __init__(self):
        self.seen = numbers_in('{"their_price": "47.5900", "our_price": "47.3900", "qty": "36.000"}')
        self.retrieved = {}

    def case(self):
        return {"case_ref": "C-1", "customer_name": "Test Grocers", "po_number": "PO1"}

    def tools(self):
        return []


def test_numbers_must_come_from_tools():
    seen = numbers_in("their price 47.5900, our price 47.3900, qty 36.000, from 2026-11-13")
    assert check_answer("They sent $47.59 for 36 CS; ours is $47.39 (from 2026-11-13).", seen) == []
    assert check_answer("Line 2 differs.", seen) == []                    # small counting words are free
    problems = check_answer("With 3 percent off the total is $1,654.21.", seen)
    assert problems and "1654.21" in problems[0]


def test_claims_of_acting_are_refused():
    assert check_answer("I have sent the email to the buyer.", set())
    assert check_answer("I'll approve it now.", set())
    assert not check_answer("Use Approve conclusion under Decide when you agree.", set())


def test_invented_numbers_fall_back_after_one_reask():
    lies = ScriptedProvider(lambda s, m, t: tool_response("submit_answer", {"answer": "Our price is $41.00."}))
    ans, rec = run_chat(FakeTools(), "What is our price?", [], lies, LLMConfig(provider="openai"))
    assert ans.answer == FALLBACK and ans.numbers_ok is False and rec.status == "INVALID_OUTPUT"
    assert len(lies.calls) == 2

    honest = ScriptedProvider(lambda s, m, t: tool_response("submit_answer", {"answer": "Our price is $47.39 per CS."}))
    ans, _ = run_chat(FakeTools(), "What is our price?", [], honest, LLMConfig(provider="openai"))
    assert ans.numbers_ok and "47.39" in ans.answer


def test_citations_must_be_retrieved():
    bad = ScriptedProvider(lambda s, m, t: tool_response("submit_answer", {
        "answer": "See the deal letter.", "source_chunk_ids": ["9d1c0f5e-0000-0000-0000-000000000000"]}))
    ans, _ = run_chat(FakeTools(), "Which document?", [], bad, LLMConfig(provider="openai"))
    assert ans.answer == FALLBACK


def test_money_keeps_the_tool_value():
    assert money("47.5900") == "47.59" and money("1.2") == "1.20" and money("47.3875") == "47.3875"
    assert money(Decimal("36")) == "36"


def test_trace_file_and_latency_report(tmp_path, monkeypatch):
    import edi_price.obs.tracing as tr
    path = tmp_path / "t.jsonl"
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    provider = TracerProvider(resource=Resource.create({"service.name": "test"}))
    provider.add_span_processor(SimpleSpanProcessor(tr.JsonlExporter(path)))
    tracer = provider.get_tracer("t")
    monkeypatch.setattr(tr, "tracer", tracer)
    for _ in range(3):
        with tr.span("case.analyze", {"customer_id": "100101", "skip": None}):
            with tr.span("agent.run", {"agent": "ROOT_CAUSE"}):
                pass
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert {r["name"] for r in rows} == {"case.analyze", "agent.run"}
    assert all("skip" not in r["attributes"] for r in rows)
    child = next(r for r in rows if r["name"] == "agent.run")
    assert child["parent_id"] and child["trace_id"] == next(
        r for r in rows if r["span_id"] == child["parent_id"])["trace_id"]
    rep = tr.latency_report(path)
    assert rep["case.analyze"]["count"] == 3 and "agent.run (ROOT_CAUSE)" in rep
