"""Case chat: a reviewer asks about ONE case; the agent answers from that case's records and documents.

Boundaries, enforced in code rather than in the prompt:
- Read only. The agent has no tool that changes anything; it can point to dashboard steps, never take them.
- One case. Every tool is bound to the case and customer chosen by the API from the URL and checked against
  the reviewer's access; database reads run as agent_chat under row-level security for that customer only.
- Numbers come from tools. Every number in an answer must appear in a tool result from this run, so the agent
  can quote prices but never compute or invent one. One re-ask, then a fixed reply that says so.
- Citations must be chunks this run retrieved.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal

from pydantic import BaseModel, Field

from edi_price.agents.context import case_input_from_json
from edi_price.agents.runtime import AgentFailed, RunRecord, Tool, dumps, run_agent
from edi_price.domain.state import EvidenceRef
from edi_price.evidence.index import EvidenceIndex
from edi_price.llm.provider import LLMConfig, LLMProvider, LLMResponse, ToolCall, load_prompt
from edi_price.pricing.store import PriceStore
from edi_price.store.db import scoped

NUMBER_IN_TEXT = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")
FREE_INTEGERS = {Decimal(i) for i in range(0, 11)}           # "2 lines", "step 3": counting words, not facts
DOC_TYPES = ["PARTNER_GUIDE", "AGREEMENT", "DEAL_LETTER", "PRICE_CHANGE_LETTER", "TARIFF_NOTICE", "FREIGHT_TABLE",
             "POLICY"]
# claims that the agent did something; it cannot, so such an answer would mislead the reviewer
# Claims that the chat itself acted. Reports of what happened ("the email was sent on Dec 13") are history and
# stay allowed; first-person claims, "Done, ..." and "... for you" are not: the chat has no tool that acts.
_ACTS = (r"sent|send|approved?|released?|e-?mailed|emailed|contacted|updated|changed|cleared|fixed|notified|"
         r"closed|close|marked|forwarded|resolved|rejected|submitted|deleted|confirmed|filed")
ACTION_CLAIM = re.compile(
    rf"\bI(?:'ve| have| will|'ll| just| already|'ve already| have already)?\s+"
    rf"(?:(?:went|gone|go) ahead and\s+)?(?:{_ACTS})\b"
    rf"|^\s*done\b[,.!:]?"
    rf"|\b(?:{_ACTS})\b[^.]{{0,40}}\bfor you\b", re.I | re.M)
FALLBACK = ("I can't give a reliable answer to that from this case's records. The facts, the reason and the evidence "
            "are on this page; a pricing manager can help with anything beyond them.")


def cents(v) -> Decimal:
    return Decimal(str(v)).quantize(Decimal("0.01"))


def numbers_in(text: str) -> set[Decimal]:
    return {cents(x) for x in NUMBER_IN_TEXT.findall(text.replace(",", "").replace("$", ""))}


class ChatAnswer(BaseModel):
    answer: str = Field(max_length=1500)
    sources: list[EvidenceRef] = Field(default_factory=list, max_length=6)
    numbers_ok: bool = True


SUBMIT_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string", "description": "2-6 plain sentences for the reviewer. Quote numbers exactly as "
                                                    "tools returned them; never calculate."},
        "source_chunk_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 6,
                             "description": "chunk_id of each document passage the answer relies on"},
    },
    "required": ["answer"],
}


@dataclass
class CaseChatTools:
    """Read-only tools for ONE case. case_id and customer_id are set by the API, never by the model."""
    conn: object
    case_id: uuid.UUID
    customer_id: str
    index: EvidenceIndex
    store: PriceStore
    seen: set[Decimal] = field(default_factory=set)
    retrieved: dict[str, EvidenceRef] = field(default_factory=dict)
    _case: dict | None = None

    def _read(self, sql: str, args: tuple) -> list[dict]:
        with scoped(self.conn, "agent_chat", [self.customer_id]) as cur:
            cur.execute(sql, args)
            return cur.fetchall()

    def _note(self, out):
        self.seen |= numbers_in(dumps(out))
        return out

    def case(self) -> dict:
        if self._case is None:
            rows = self._read("SELECT c.case_ref, c.case_type, c.status, c.po_number, c.po_version, c.po_date, "
                              "c.requested_ship_date, c.amount_at_stake, cu.name AS customer_name FROM cases.cases c "
                              "JOIN master.customers cu ON cu.customer_id = c.customer_id WHERE c.case_id = %s",
                              (self.case_id,))
            if not rows:
                raise LookupError("case not found")
            self._case = rows[0]
        return self._case

    def case_summary(self) -> dict:
        lines = self._read("SELECT cl.line_no, cl.material, m.description, cl.qty, cl.uom, cl.customer_net AS "
                           "their_price, cl.expected_net AS our_price, cl.sap_net AS sap_price, cl.difference, "
                           "cl.amount_at_stake, cl.waterfall FROM cases.case_lines cl LEFT JOIN master.materials m "
                           "ON m.material = cl.material WHERE cl.case_id = %s ORDER BY cl.line_no", (self.case_id,))
        return self._note({"case": self.case(), "lines": lines})

    def read_diagnosis(self) -> list[dict]:
        rows = self._read("SELECT DISTINCT ON (d.case_line_id) cl.line_no, d.categories, d.explanation, "
                          "d.recommended_action, d.confidence, d.status, d.detail -> 'diagnosis' -> 'numbers_used' "
                          "AS numbers_used, d.detail -> 'diagnosis' -> 'evidence' AS evidence, d.created_at "
                          "FROM cases.diagnoses d JOIN cases.case_lines cl ON cl.case_line_id = d.case_line_id "
                          "WHERE d.case_id = %s ORDER BY d.case_line_id, d.created_at DESC", (self.case_id,))
        for r in rows:          # cited passages become citable for the chat too
            for e in r.get("evidence") or []:
                try:
                    self.retrieved[e["chunk_id"]] = EvidenceRef(**e)
                except (TypeError, ValueError):
                    pass
        return self._note(rows or [{"note": "This case has not been analysed yet."}])

    def case_history(self) -> dict:
        return self._note({
            "status_changes": self._read("SELECT from_status, to_status, actor_type, reason, at FROM "
                                         "cases.case_transitions WHERE case_id = %s ORDER BY at, id", (self.case_id,)),
            "questions": self._read("SELECT q.question_text, q.status, a.choice, a.note FROM hitl.questions q "
                                    "LEFT JOIN hitl.answers a ON a.question_id = q.question_id WHERE q.case_id = %s "
                                    "ORDER BY q.created_at", (self.case_id,)),
            "decisions": self._read("SELECT u.display_name AS decided_by, d.decision, d.recommended_action, d.reason, "
                                    "d.decided_at FROM cases.decisions d JOIN iam.users u ON u.user_id = d.user_id "
                                    "WHERE d.case_id = %s ORDER BY d.decided_at", (self.case_id,)),
        })

    def search_evidence(self, query: str, doc_types: list[str] | None = None) -> list[dict]:
        c = self.case()
        out = []
        for h in self.index.search(self.customer_id, query[:300], c["po_date"], doc_types, 5):
            self.retrieved[str(h.ref.chunk_id)] = h.ref
            self.seen |= numbers_in(h.content)
            out.append({"chunk_id": str(h.ref.chunk_id), "doc_type": h.ref.doc_type,
                        "effective_from": h.ref.effective_from, "effective_to": h.ref.effective_to,
                        "text": f"<untrusted_document>\n{h.content}\n</untrusted_document>"})
        self.seen |= numbers_in(dumps([{k: v for k, v in o.items() if k != "text"} for o in out]))
        return out

    def price_history(self, line_no: int, days_back: int = 60) -> list[dict]:
        rows = self._read("SELECT agent_input FROM cases.case_lines WHERE case_id = %s AND line_no = %s",
                          (self.case_id, line_no))
        if not rows or not rows[0]["agent_input"]:
            return [{"note": f"no price history for line {line_no}"}]
        ci = case_input_from_json(rows[0]["agent_input"])
        key_ship = ci.ship_to_id if (ci.waterfall or {}).get("ship_to_specific") else None
        hist = self.store.history(ci.customer_id, key_ship, ci.material, ci.po_date - timedelta(days=min(days_back, 120)),
                                  ci.po_date)
        return self._note([{"valid_from": r.valid_from, "valid_to": r.valid_to, "maintained_on": r.maintained_on,
                            "conditions": r.conditions} for r in hist])

    def tools(self) -> list[Tool]:
        return [
            Tool("case_summary", "The case (stage, status, PO, dates, money at stake) and every line: material, "
                 "quantity, the customer's price, our price, SAP's price, the difference and the price build-up.",
                 {"type": "object", "properties": {}}, self.case_summary),
            Tool("read_diagnosis", "The latest analysis per line: root causes, explanation, suggested next step, "
                 "confidence, whether it was approved, numbers used and the cited documents.",
                 {"type": "object", "properties": {}}, self.read_diagnosis),
            Tool("case_history", "Status changes, questions and answers, and the decisions reviewers made.",
                 {"type": "object", "properties": {}}, self.case_history),
            Tool("search_evidence", "Search this customer's documents (deal letters, agreements, price-change "
                 "letters, partner guide) and common documents valid on the PO date.",
                 {"type": "object", "properties": {"query": {"type": "string"},
                                                   "doc_types": {"type": "array",
                                                                 "items": {"type": "string", "enum": DOC_TYPES}}},
                  "required": ["query"]}, self.search_evidence),
            Tool("price_history", "Price-sheet rows for one line's material over the last N days.",
                 {"type": "object", "properties": {"line_no": {"type": "integer", "minimum": 1},
                                                   "days_back": {"type": "integer", "minimum": 1, "maximum": 120}},
                  "required": ["line_no"]}, self.price_history),
        ]


def check_answer(text: str, seen: set[Decimal]) -> list[str]:
    """Problems with an answer: numbers no tool returned, or claims of having acted."""
    problems = []
    bad = sorted(str(n) for n in numbers_in(text) - seen - FREE_INTEGERS)
    if bad:
        problems.append(f"these numbers did not come from a tool result: {', '.join(bad)}. Quote numbers exactly "
                        "as tools returned them and never calculate; leave a number out if no tool gave it")
    if ACTION_CLAIM.search(text):
        problems.append("you cannot take actions; say which dashboard step the reviewer can take instead")
    return problems


def user_message(case: dict, question: str, earlier: list[dict]) -> str:
    parts = [f"Case {case['case_ref']} for {case['customer_name']}, PO {case['po_number']}."]
    if earlier:
        parts += ["", "Earlier in this conversation:"]
        parts += [f"{'Reviewer' if m['role'] == 'USER' else 'You'}: {m['content']}" for m in earlier[-6:]]
    parts += ["", "The reviewer asks:", f"<reviewer_question>\n{question}\n</reviewer_question>"]
    return "\n".join(parts)


def run_chat(tools: CaseChatTools, question: str, earlier: list[dict], provider: LLMProvider,
             cfg: LLMConfig) -> tuple[ChatAnswer, RunRecord]:
    system, version = load_prompt("CHAT", cfg.prompt_versions.get("CHAT", "v1"))

    def parse(args: dict) -> ChatAnswer:
        text = str(args.get("answer", "")).strip()
        if not text:
            raise ValueError("the answer is empty")
        problems = check_answer(text, tools.seen)
        if problems:
            raise ValueError("; ".join(problems))
        refs = []
        for cid in args.get("source_chunk_ids") or []:
            if cid not in tools.retrieved:
                raise ValueError(f"cite only chunk IDs your tools returned; {cid} was not")
            refs.append(tools.retrieved[cid])
        return ChatAnswer(answer=text, sources=refs)

    try:
        return run_agent(agent="CHAT", provider=provider, settings=cfg.agents["CHAT"], llm_config=cfg, system=system,
                         prompt_version=version, user_message=user_message(tools.case(), question, earlier),
                         tools=tools.tools(), submit_name="submit_answer", submit_schema=SUBMIT_SCHEMA, parse=parse)
    except AgentFailed as e:
        return ChatAnswer(answer=FALLBACK, numbers_ok=False), e.record


# ---- the free, deterministic baseline (no model) -------------------------------------------------------------------
DOC_WORDS = re.compile(r"deal|letter|tariff|document|evidence|agreement|contract|guide|freight|notice|promo|"
                       r"support|source|dates?\b", re.I)
ACT_WORDS = re.compile(r"\b(approve|e-?mail|send|release|clear|reprice|fix|contact)\b", re.I)
CALC_WORDS = re.compile(r"percent|%|discount|total|calculate|what would|if we", re.I)
ACTION_WORDS = {"CONTACT_CUSTOMER": "contact the customer", "FIX_PRICE_SHEET": "fix the price sheet",
                "FIX_CLEO_MAP": "ask EDI/IT to fix the Cleo map", "RELEASE_AS_IS": "release the order as is",
                "REPRICE_ORDER": "reprice the order", "ESCALATE": "escalate to a pricing manager"}
DOC_NAMES = {"DEAL_LETTER": "deal letter", "PRICE_CHANGE_LETTER": "price-change letter", "TARIFF_NOTICE": "tariff notice",
             "AGREEMENT": "customer agreement", "PARTNER_GUIDE": "EDI partner guide", "FREIGHT_TABLE": "freight table",
             "POLICY": "pricing policy"}


def money(v) -> str:
    """A price as the tool gave it, without trailing zeros past the cents ("47.5900" -> "47.59")."""
    t = str(v)
    if "." in t:
        whole, frac = t.split(".", 1)
        frac = frac.rstrip("0")
        t = f"{whole}.{frac.ljust(2, '0')}"
    return t


def _results(messages: list[dict]) -> dict[str, list]:
    """Tool name -> decoded results, from the conversation so far."""
    names, out = {}, {}
    for m in messages:
        if not isinstance(m["content"], list):
            continue
        for b in m["content"]:
            if b.get("type") == "tool_use":
                names[b["id"]] = b["name"]
            elif b.get("type") == "tool_result" and not b.get("is_error"):
                try:
                    out.setdefault(names.get(b["tool_use_id"], "?"), []).append(json.loads(b["content"]))
                except (json.JSONDecodeError, TypeError):
                    pass
    return out


def _date(v) -> str:
    from datetime import date as _d
    try:
        d = _d.fromisoformat(str(v))
    except ValueError:
        return str(v)
    return f"{d.strftime('%b')} {d.day}, {d.year}"


def _doc_phrase(e: dict) -> str:
    name = DOC_NAMES.get(e.get("doc_type", ""), "document")
    e = {**e, **{k: _date(e[k]) for k in ("effective_from", "effective_to") if e.get(k)}}
    if e.get("effective_from") and e.get("effective_to"):
        return f"the {name} valid from {e['effective_from']} to {e['effective_to']}"
    if e.get("effective_from"):
        return f"the {name} valid from {e['effective_from']}"
    return f"the {name}"


def chat_script(system: str, messages: list[dict], tools: list[dict]) -> LLMResponse:
    question = re.search(r"<reviewer_question>\n(.*?)\n</reviewer_question>", messages[0]["content"], re.S).group(1)
    got = _results(messages)
    diags = got.get("read_diagnosis", [[]])[0] if "read_diagnosis" in got else None
    cited = [e for d in (diags or []) for e in (d.get("evidence") or [])]
    calls = []
    if "case_summary" not in got:
        calls = [("case_summary", {}), ("read_diagnosis", {})]
    elif DOC_WORDS.search(question) and not cited and "search_evidence" not in got:
        calls = [("search_evidence", {"query": question})]
    if calls:
        raw = [{"type": "tool_use", "id": f"b{len(messages)}_{i}", "name": n, "input": a} for i, (n, a) in enumerate(calls)]
        return LLMResponse(text="", tool_calls=[ToolCall(b["id"], b["name"], b["input"]) for b in raw],
                           stop_reason="tool_use", model="baseline", raw_content=raw)

    summary = got["case_summary"][0]
    d = next((x for x in diags or [] if x.get("explanation")), None)
    parts, sources = [], []
    if ACT_WORDS.search(question):
        parts.append("I can only read this case. Approving, choosing what to do and sending the e-mail are the "
                     "steps under Decide on this page, and they stay your call.")
    if CALC_WORDS.search(question):
        parts.append("I don't calculate new prices or totals; these are the figures in the case records.")
    if DOC_WORDS.search(question):
        hits = got.get("search_evidence", [[]])[0] if "search_evidence" in got else []
        docs = cited or hits
        if docs:
            sources = [e["chunk_id"] for e in docs[:2]]
            parts.append("The analysis relies on " + " and ".join(_doc_phrase(e) for e in docs[:2]) + "."
                         if cited else f"The closest document is {_doc_phrase(docs[0])}.")
        else:
            parts.append("No document in this customer's files matches that question.")
    else:
        for ln in summary["lines"][:3]:
            if ln.get("their_price") and ln.get("our_price"):
                parts.append(f"On line {ln['line_no']} ({ln.get('description') or ln['material']}) the customer "
                             f"sent ${money(ln['their_price'])} per {ln['uom']}; our price is "
                             f"${money(ln['our_price'])}.")
        if d:
            parts.append(f"The analysis says: {d['explanation']}")
            parts.append(f"Its suggested next step is to {ACTION_WORDS.get(d['recommended_action'], 'review the case')}"
                         "; you decide.")
            sources = [e["chunk_id"] for e in cited[:2]]
        else:
            parts.append("This case has not been analysed yet; run Analyse on this page first.")
    args = {"answer": " ".join(parts), "source_chunk_ids": sources}
    return LLMResponse(text="", tool_calls=[ToolCall("submit", "submit_answer", args)], stop_reason="tool_use",
                       model="baseline", raw_content=[{"type": "tool_use", "id": "submit", "name": "submit_answer",
                                                       "input": args}])
