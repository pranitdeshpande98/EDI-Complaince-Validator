"""Case workflow (LangGraph): analyze → judge → (revise ≤ 2) → ready for review, or pause for a person.

The graph decides the order; agents never call each other. A pause is a LangGraph interrupt: state is
saved by the checkpointer and the graph resumes with the reviewer's answer.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from edi_price.agents.context import CaseInput
from edi_price.agents.judge import judge
from edi_price.agents.root_cause import EvidenceTools, run_root_cause
from edi_price.agents.runtime import AgentFailed
from edi_price.domain.state import ALLOWED_TRANSITIONS, MAX_REVISIONS, CaseStatus, Diagnosis, JudgeVerdict
from edi_price.domain.tools import PriceCandidate
from edi_price.evidence.index import EvidenceIndex
from edi_price.llm.provider import LLMConfig, LLMProvider, LLMUnavailable
from edi_price.pricing.store import PriceStore


class CaseGraphState(TypedDict, total=False):
    case_ref: str
    status: str
    diagnosis: dict | None
    verdict: dict | None
    revise_count: int
    human_answers: list[dict]
    question: dict | None
    runs: list[dict]
    history: list[str]
    error: str | None


@dataclass
class Deps:
    case: CaseInput
    index: EvidenceIndex
    store: PriceStore
    provider: LLMProvider
    llm: LLMConfig
    case_line_id: uuid.UUID
    memory: list[dict] | None = None


def _move(state: CaseGraphState, to: CaseStatus) -> dict:
    cur = CaseStatus(state.get("status", CaseStatus.ANALYZING.value))
    if to != cur and to not in ALLOWED_TRANSITIONS[cur]:
        raise ValueError(f"illegal transition {cur} -> {to}")
    return {"status": to.value, "history": [*state.get("history", []), to.value]}


def _run_dict(rec) -> dict:
    return {"agent": rec.agent, "model": rec.model, "prompt_version": rec.prompt_version, "status": rec.status,
            "input_tokens": rec.input_tokens, "output_tokens": rec.output_tokens, "latency_ms": rec.latency_ms,
            "cost_usd": rec.cost_usd, "tool_calls": rec.tool_calls, "refused_tools": rec.refused_tools}


def build_graph(deps: Deps, checkpointer=None):
    candidates = [PriceCandidate.model_validate({k: v for k, v in c.items() if k != "points_to"})
                  for c in deps.case.candidates]
    ev = EvidenceTools(deps.index, deps.store, deps.case, deps.memory)

    def analyze(state: CaseGraphState) -> dict:
        verdict = state.get("verdict")
        try:
            diag, rec = run_root_cause(deps.case, deps.case_line_id, ev, deps.provider, deps.llm,
                                       revise_instructions=(verdict or {}).get("revise_instructions"),
                                       human_answers=state.get("human_answers", []))
        except LLMUnavailable as e:
            return {**_move(state, CaseStatus.WAITING_FOR_LLM), "error": str(e)}
        except AgentFailed as e:
            return {**_move(state, CaseStatus.ERROR), "error": e.reason, "runs": [*state.get("runs", []), _run_dict(e.record)]}
        return {**_move(state, CaseStatus.JUDGING), "diagnosis": diag.model_dump(mode="json"),
                "runs": [*state.get("runs", []), _run_dict(rec)]}

    def judge_node(state: CaseGraphState) -> dict:
        diag = Diagnosis.model_validate(state["diagnosis"])
        try:
            verdict, rec = judge(diag, deps.case, deps.index, candidates, deps.provider, deps.llm)
        except AgentFailed as e:
            return {**_move(state, CaseStatus.ERROR), "error": e.reason, "runs": [*state.get("runs", []), _run_dict(e.record)]}
        runs = [*state.get("runs", [])] + ([_run_dict(rec)] if rec else [])
        return {"verdict": verdict.model_dump(mode="json"), "runs": runs}

    def route(state: CaseGraphState) -> str:
        if state["status"] in (CaseStatus.ERROR.value, CaseStatus.WAITING_FOR_LLM.value):
            return END
        v = JudgeVerdict.model_validate(state["verdict"])
        if v.verdict.value == "REVISE":
            return "revise" if state.get("revise_count", 0) < MAX_REVISIONS else "human"
        if v.verdict.value == "ESCALATE":
            return "human"
        return "triage"

    def revise(state: CaseGraphState) -> dict:
        return {**_move(state, CaseStatus.ANALYZING), "revise_count": state.get("revise_count", 0) + 1}

    def triage(state: CaseGraphState) -> Command:
        """Decide whether a person must answer a question before the case is ready for review."""
        d = Diagnosis.model_validate(state["diagnosis"])
        answered = bool(state.get("human_answers"))
        q = None
        if d.recommended_action.value == "ESCALATE":
            q = (d.question.model_dump(mode="json") if d.question else
                 {"trigger": "LOW_CONFIDENCE", "text": "The analyst could not settle the cause. Which applies?",
                  "options": [], "required_role": "SALES_REP"})
        elif not answered and d.confidence < deps.case.min_confidence:
            q = {"trigger": "LOW_CONFIDENCE", "text": f"Confidence {d.confidence:.2f} is below "
                 f"{deps.case.min_confidence:.2f}. Is '{', '.join(c.value for c in d.categories)}' right?",
                 "options": ["Yes", "No, it is something else"], "required_role": "SALES_REP"}
        elif not answered and (deps.case.amount_at_stake or 0) > deps.case.review_amount_usd:
            q = {"trigger": "HIGH_AMOUNT", "text": f"${deps.case.amount_at_stake} at stake on this line is above "
                 f"the ${deps.case.review_amount_usd} review threshold. Confirm the diagnosis.",
                 "options": ["Confirm", "Reject"], "required_role": "PRICING_MGR"}
        if q and len(state.get("human_answers", [])) < 2:      # at most two questions per case
            return Command(goto="human", update={"question": q})
        return Command(goto=END, update=_move(state, CaseStatus.READY_FOR_REVIEW))

    def human(state: CaseGraphState) -> dict:
        q = state.get("question") or {
            "trigger": "JUDGE_FAILED", "text": "The diagnosis did not pass review after two revisions. "
            "Please review the case.", "options": [], "required_role": "SALES_REP"}
        moved = _move(state, CaseStatus.AWAITING_HUMAN)
        answer: Any = interrupt({"case_ref": state["case_ref"], "question": q})
        return {**moved, "question": q, "human_answers": [*state.get("human_answers", []), answer]}

    def after_human(state: CaseGraphState) -> dict:
        return _move(state, CaseStatus.ANALYZING)

    g = StateGraph(CaseGraphState)
    g.add_node("analyze", analyze)
    g.add_node("judge", judge_node)
    g.add_node("revise", revise)
    g.add_node("triage", triage)
    g.add_node("human", human)
    g.add_node("after_human", after_human)
    g.add_edge(START, "analyze")
    g.add_conditional_edges("analyze", lambda s: END if s["status"] in ("ERROR", "WAITING_FOR_LLM") else "judge")
    g.add_conditional_edges("judge", route, {"revise": "revise", "human": "human", "triage": "triage", END: END})
    g.add_edge("revise", "analyze")
    g.add_edge("human", "after_human")
    g.add_edge("after_human", "analyze")
    return g.compile(checkpointer=checkpointer or InMemorySaver())


def start(deps: Deps, graph=None) -> tuple[Any, dict, dict]:
    graph = graph or build_graph(deps)
    config = {"configurable": {"thread_id": deps.case.case_ref}}
    out = graph.invoke({"case_ref": deps.case.case_ref, "status": CaseStatus.ANALYZING.value, "revise_count": 0,
                        "human_answers": [], "runs": [], "history": [CaseStatus.ANALYZING.value]}, config)
    return graph, config, out


def resume(graph, config: dict, answer: dict) -> dict:
    return graph.invoke(Command(resume=answer), config)


def pending_question(out: dict) -> dict | None:
    intr = out.get("__interrupt__")
    return intr[0].value if intr else None
