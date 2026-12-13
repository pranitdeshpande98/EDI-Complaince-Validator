"""Tools-only baseline: a scripted 'agent' that follows the hypothesis tester mechanically.

It runs the exact same workflow, tools, judge rules and evals as the LLM agents, with no model.
Uses: (1) CI tests of the whole pipeline without an API key, (2) a baseline score the LLM must beat.
"""
from __future__ import annotations

import json
import re

from edi_price.llm.provider import LLMResponse, ScriptedProvider, tool_response
from edi_price.pricing.hypotheses import HYPOTHESIS_CAUSE

FIRST_TOOL = {
    "MISSING_TARIFF": lambda c, d: ("find_tariff_notices", {"material": c["material"]}),
    "EXPIRED_OR_MISSING_ALLOWANCE": lambda c, d: ("find_deals", {"material": c["material"],
                                                                "condition": d.get("condition", "C310")
                                                                if d.get("condition") in ("C310", "A260") else "C310"}),
    "PRICE_MAINTAINED_AFTER_ORDER": lambda c, d: ("find_price_change_letters", {"material": c["material"]}),
    "ALLOWANCE_APPLICABILITY": lambda c, d: ("get_customer_documents", {"doc_types": ["AGREEMENT"]}),
    "UOM_MISMATCH": lambda c, d: ("get_customer_documents", {"doc_types": ["AGREEMENT"]}),
    "ALLOWANCE_DROPPED_IN_MAPPING": lambda c, d: ("get_customer_documents", {"doc_types": ["PARTNER_GUIDE"]}),
    "MAPPING_ERROR_OTHER": lambda c, d: ("get_customer_documents", {"doc_types": ["PARTNER_GUIDE"]}),
    "ROUNDING": lambda c, d: ("get_customer_documents", {"doc_types": ["POLICY"]}),
    "CUSTOMER_ERROR": lambda c, d: ("get_customer_documents",
                                    {"doc_types": ["FREIGHT_TABLE" if d.get("ship_to_row") else "AGREEMENT"]}),
}
ACTION = {"ALLOWANCE_DROPPED_IN_MAPPING": "FIX_CLEO_MAP", "MAPPING_ERROR_OTHER": "FIX_CLEO_MAP",
          "ROUNDING": "RELEASE_AS_IS"}


def _causes(cand: dict) -> list[str]:
    h, d = cand["hypothesis"], cand.get("detail", {})
    if h == "COMBINED":
        return list(d["causes"])
    if h == "PREVIOUS_SHEET_VERSION":
        ch = set(d.get("changed_conditions", []))
        if d.get("maintained_after_order"):
            return ["PRICE_MAINTAINED_AFTER_ORDER"]
        if ch == {"ZOKT"}:
            return ["MISSING_TARIFF"]
        if ch and ch <= {"C310", "A260"}:
            return ["EXPIRED_OR_MISSING_ALLOWANCE"]
        return ["CUSTOMER_ERROR"]
    return [HYPOTHESIS_CAUSE[h]] if h in HYPOTHESIS_CAUSE else []


def _case(messages: list[dict]) -> dict:
    first = messages[0]["content"]
    return json.loads(re.search(r"```json\n(.*?)\n```", first, re.S).group(1))


def _decide(case: dict) -> tuple[list[str], dict, bool]:
    matched = [c for c in case["candidates"] if c["matches"] and _causes(c)]
    combined = [c for c in matched if c["hypothesis"] == "COMBINED"]
    if combined:
        return _causes(combined[0]), combined[0], False
    sets = {tuple(_causes(c)) for c in matched}
    if len(sets) == 1:
        return list(next(iter(sets))), matched[0], False
    return (list(next(iter(sets))) if sets else ["CUSTOMER_ERROR"]), (matched[0] if matched else {}), True


def root_cause_script(system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
    case = _case(messages)
    cats, cand, ambiguous = _decide(case)
    tool_results = [b for m in messages if m["role"] == "user" and isinstance(m["content"], list)
                    for b in m["content"] if b.get("type") == "tool_result"]
    if not tool_results:
        name, args = FIRST_TOOL[cats[0]](case, cand.get("detail", {}))
        return tool_response(name, args, "t1")
    chunks = []
    for r in tool_results:
        try:
            chunks += [x["chunk_id"] for x in json.loads(r["content"])]
        except (ValueError, TypeError, KeyError):
            pass
    nums = {"expected_net": case["expected_net"], "customer_net": case["customer_net"]}
    expl = (f"The customer's price {case['customer_net']} differs from the expected {case['expected_net']}. "
            f"The tested explanation is {cand.get('hypothesis', 'none')}, pointing to {', '.join(cats)}.")
    args = {"categories": cats, "explanation": expl,
            "recommended_action": "ESCALATE" if ambiguous else ACTION.get(cats[0], "CONTACT_CUSTOMER"),
            "numbers_used": {k: v for k, v in nums.items() if v is not None},
            "evidence_chunk_ids": chunks[:1], "confidence": 0.5 if ambiguous else 0.9}
    if not chunks:
        args["no_evidence_reason"] = "No matching document was found."
    if ambiguous:
        args["question"] = {"trigger": "CONFLICTING_EVIDENCE", "text": "Two explanations fit equally. Which applies?"}
    return tool_response("submit_diagnosis", args, "t2")


def judge_script(system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
    return tool_response("submit_verdict", {"verdict": "PASS", "reasons": [],
                                            "rubric": {"clear": 3, "correct": 4, "actionable": 3}}, "j1")


def sheet_review_script(system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
    cands = json.loads(re.search(r"```json\n(.*?)\n```", messages[0]["content"], re.S).group(1))
    findings = [{"candidate_id": c["candidate_id"], "keep": True, "severity": c["severity"],
                 "explanation": c["detail"], "numbers_used": {k: str(v) for k, v in c["numbers"].items()}}
                for c in cands]
    return tool_response("submit_findings", {"findings": findings, "summary": f"{len(findings)} findings"}, "s1")


def comms_script(system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
    """Render the first allowed template and submit it unchanged."""
    view = json.loads(re.search(r"```json\n(.*?)\n```", messages[0]["content"], re.S).group(1))
    results = [b for m in messages if m["role"] == "user" and isinstance(m["content"], list)
               for b in m["content"] if b.get("type") == "tool_result"]
    if not results:
        return tool_response("render_template", {"template_id": view["allowed_templates"][0]}, "c1")
    rendered = []
    for b in results:
        try:
            rendered.append(json.loads(b["content"]))
        except (ValueError, TypeError):
            continue                       # a rejection message: the script cannot fix it, it resubmits
    r = rendered[0]
    amounts = {}
    for i, ln in enumerate(view["approved_lines"], 1):
        amounts[f"line{i}_your_price"] = str(ln["your_price"])
        amounts[f"line{i}_our_price"] = str(ln["our_price"])
    return tool_response("submit_email_draft", {
        "template_id": r["template_id"], "contact_id": view["approved_contacts"][0]["contact_id"],
        "subject": r["subject"], "body": r["body"], "amounts_mentioned": amounts,
        "flag_855_price_change": False}, "c2")


class BaselineProvider(ScriptedProvider):
    def __init__(self):
        super().__init__(self._route)

    @staticmethod
    def _route(system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
        names = {t["name"] for t in tools}
        if "submit_verdict" in names:
            return judge_script(system, messages, tools)
        if "submit_findings" in names:
            return sheet_review_script(system, messages, tools)
        if "submit_answer" in names:
            from edi_price.agents.chat import chat_script
            return chat_script(system, messages, tools)
        if "submit_email_draft" in names:
            return comms_script(system, messages, tools)
        return root_cause_script(system, messages, tools)
