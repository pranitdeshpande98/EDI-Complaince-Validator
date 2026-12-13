"""Root-cause agent: explains a price mismatch from tool output and evidence, cites, recommends."""
from __future__ import annotations

import re
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from edi_price.agents.context import CaseInput
from edi_price.agents.runtime import RunRecord, Tool, dumps, run_agent
from edi_price.domain.state import Diagnosis, EvidenceRef, HumanQuestion, RootCause
from edi_price.domain.tools import EvidenceHit
from edi_price.evidence.index import EvidenceIndex
from edi_price.llm.provider import LLMConfig, LLMProvider, load_prompt
from edi_price.pricing.store import PriceStore

DOC_TYPES = ["PARTNER_GUIDE", "AGREEMENT", "DEAL_LETTER", "PRICE_CHANGE_LETTER", "TARIFF_NOTICE", "FREIGHT_TABLE",
             "POLICY"]

SUBMIT_SCHEMA = {
    "type": "object",
    "properties": {
        "categories": {"type": "array", "items": {"type": "string", "enum": [c.value for c in RootCause]},
                       "minItems": 1, "maxItems": 2},
        "explanation": {"type": "string", "description": "2-4 plain sentences for a Sales reviewer"},
        "recommended_action": {"type": "string", "enum": ["CONTACT_CUSTOMER", "FIX_PRICE_SHEET", "FIX_CLEO_MAP",
                                                          "RELEASE_AS_IS", "REPRICE_ORDER", "ESCALATE"]},
        "numbers_used": {"type": "object", "additionalProperties": {"type": "string"},
                         "description": "every number in the explanation: label -> plain number as a string, "
                                        "no $ or units, e.g. {'ZOKT': '1.20', 'expected_net': '23.90'}"},
        "evidence_chunk_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "no_evidence_reason": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "question": {"type": "object", "properties": {
            "trigger": {"type": "string", "enum": ["LOW_CONFIDENCE", "CONFLICTING_EVIDENCE", "MISSING_DOCUMENT",
                                                   "UNKNOWN_EDI_PATTERN"]},
            "text": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}}},
            "required": ["trigger", "text"]},
    },
    "required": ["categories", "explanation", "recommended_action", "numbers_used", "confidence"],
}


NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def parse_number(label: str, value) -> Decimal:
    """Accept 1.2, "1.20", "$1.20", "1,234.50", "1.20 per CS"; reject anything without exactly one number."""
    text = str(value).replace(",", "").replace("$", "").strip()
    found = NUMBER.findall(text)
    if len(found) != 1:
        raise ValueError(f"numbers_used['{label}'] must be one plain number like '1.20', got {value!r}")
    try:
        return Decimal(found[0])
    except InvalidOperation as e:
        raise ValueError(f"numbers_used['{label}'] is not a number: {value!r}") from e


class EvidenceTools:
    """Evidence tools bound to ONE case: customer and PO date come from the case, never from the model."""

    def __init__(self, index: EvidenceIndex, store: PriceStore, case: CaseInput, memory: list[dict] | None = None):
        self.index, self.store, self.case = index, store, case
        self.retrieved: dict[str, EvidenceRef] = {}
        # approved long-term memory for THIS customer, valid on the PO date, newest first; fetched by the
        # service under the agent's database role (row-level security), never chosen by the model
        self.memory = memory or []

    def _keep(self, hits: list[EvidenceHit]) -> list[dict]:
        out = []
        for h in hits[:8]:
            self.retrieved[str(h.ref.chunk_id)] = h.ref
            out.append({"chunk_id": str(h.ref.chunk_id), "doc_type": h.ref.doc_type,
                        "effective_from": h.ref.effective_from, "effective_to": h.ref.effective_to,
                        "text": f"<untrusted_document>\n{h.content}\n</untrusted_document>"})
        return out

    def tools(self) -> list[Tool]:
        c = self.case
        return [
            Tool("search_evidence", "Hybrid keyword + semantic search over this customer's documents and common "
                 "documents (tariff notices, pricing policy) valid on the PO date.",
                 {"type": "object", "properties": {"query": {"type": "string"},
                                                   "doc_types": {"type": "array", "items": {"type": "string", "enum": DOC_TYPES}},
                                                   "k": {"type": "integer", "minimum": 1, "maximum": 10}},
                  "required": ["query"]},
                 lambda query, doc_types=None, k=6: self._keep(self.index.search(c.customer_id, query, c.po_date, doc_types, k))),
            Tool("find_tariff_notices", "Tariff notices that list this material, newest first.",
                 {"type": "object", "properties": {"material": {"type": "string"}}, "required": ["material"]},
                 lambda material: self._keep(self.index.tariff_notices(c.customer_id, material, c.po_date))),
            Tool("find_deals", "Deal letters for this material and allowance condition, active on the PO date or "
                 "ended in the last 30 days.",
                 {"type": "object", "properties": {"material": {"type": "string"},
                                                   "condition": {"type": "string", "enum": ["C310", "A260"]}},
                  "required": ["material", "condition"]},
                 lambda material, condition: self._keep(self.index.deals(c.customer_id, material, condition, c.po_date))),
            Tool("find_price_change_letters", "Price-change letters for this material effective in the last 45 days.",
                 {"type": "object", "properties": {"material": {"type": "string"}}, "required": ["material"]},
                 lambda material: self._keep(self.index.price_change_letters(c.customer_id, material, c.po_date))),
            Tool("get_customer_documents", "The customer's agreement, freight table or partner implementation guide.",
                 {"type": "object", "properties": {"doc_types": {"type": "array", "items": {
                     "type": "string", "enum": ["AGREEMENT", "FREIGHT_TABLE", "PARTNER_GUIDE", "POLICY"]}}},
                  "required": ["doc_types"]},
                 lambda doc_types: self._keep(self.index.customer_documents(c.customer_id, doc_types, c.po_date))),
            Tool("price_history", "Price-sheet rows for this line's customer, ship-to row and material over the last "
                 "N days, with net prices per row.",
                 {"type": "object", "properties": {"days_back": {"type": "integer", "minimum": 1, "maximum": 120}}},
                 self._history),
        ] + ([Tool("read_memory", "What reviewers approved about this customer from past cases (facts, habits, "
                   "handling rules), newest first. Memory is a hint: documents and tool results decide.",
                   {"type": "object", "properties": {"query": {"type": "string"},
                                                     "types": {"type": "array", "items": {"type": "string", "enum": [
                                                         "EPISODIC", "SEMANTIC", "PROCEDURAL"]}}},
                    "required": ["query"]}, self._memory)] if self.memory else [])

    def _memory(self, query: str, types: list[str] | None = None, k: int = 5) -> list[dict]:
        words = {w for w in query.lower().split() if len(w) > 2}
        items = [m for m in self.memory if not types or m["memory_type"] in types]
        items.sort(key=lambda m: -len(words & set(m["content"].lower().split())))      # stable: newest first
        return [{"memory_type": m["memory_type"], "content": m["content"], "valid_from": m.get("valid_from"),
                 "approved_on": m.get("approved_at")} for m in items[:k]]

    def _history(self, days_back: int = 60) -> list[dict]:
        c = self.case
        key_ship = c.ship_to_id if (c.waterfall or {}).get("ship_to_specific") else None
        rows = self.store.history(c.customer_id, key_ship, c.material, c.po_date - timedelta(days=days_back), c.po_date)
        return [{"valid_from": r.valid_from, "valid_to": r.valid_to, "maintained_on": r.maintained_on,
                 "conditions": r.conditions} for r in rows]


def user_message(case: CaseInput, revise_instructions: str | None, human_answers: list[dict]) -> str:
    parts = ["Case data (JSON):", "```json", dumps(case.for_agent()), "```"]
    if revise_instructions:
        parts += ["", "The judge asked for a revision:", revise_instructions]
    if human_answers:
        parts += ["", "The reviewer answered your question:", dumps(human_answers)]
    return "\n".join(parts)


def run_root_cause(case: CaseInput, case_line_id: uuid.UUID, ev: EvidenceTools, provider: LLMProvider,
                   cfg: LLMConfig, revise_instructions: str | None = None,
                   human_answers: list[dict] | None = None) -> tuple[Diagnosis, RunRecord]:
    system, version = load_prompt("ROOT_CAUSE", cfg.prompt_versions.get("ROOT_CAUSE", "v1"))

    def parse(args: dict) -> Diagnosis:
        refs = []
        for cid in args.get("evidence_chunk_ids", []) or []:
            if cid not in ev.retrieved:
                raise ValueError(f"cite only chunk IDs returned by your tools; {cid} was not retrieved")
            refs.append(ev.retrieved[cid])
        q = args.get("question")
        return Diagnosis(
            case_line_id=case_line_id, categories=args["categories"], explanation=args["explanation"],
            recommended_action=args["recommended_action"],
            numbers_used={k: parse_number(k, v) for k, v in (args.get("numbers_used") or {}).items()},
            evidence=refs, no_evidence_reason=args.get("no_evidence_reason"), confidence=args["confidence"],
            question=HumanQuestion(trigger=q["trigger"], text=q["text"], options=q.get("options", []),
                                   required_role="SALES_REP") if q else None)

    return run_agent(agent="ROOT_CAUSE", provider=provider, settings=cfg.agents["ROOT_CAUSE"], llm_config=cfg,
                     system=system, prompt_version=version,
                     user_message=user_message(case, revise_instructions, human_answers or []),
                     tools=ev.tools(), submit_name="submit_diagnosis", submit_schema=SUBMIT_SCHEMA, parse=parse)

