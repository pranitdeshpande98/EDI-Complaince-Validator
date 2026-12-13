"""Price-sheet review agent (A1): explains and prioritises the code's candidate findings for one customer."""
from __future__ import annotations

import re
import uuid
from datetime import timedelta
from decimal import Decimal

from edi_price.agents.root_cause import parse_number
from edi_price.agents.runtime import RunRecord, Tool, dumps, run_agent
from edi_price.domain.state import EvidenceRef, SheetFinding, SheetFindings
from edi_price.domain.tools import EvidenceHit
from edi_price.evidence.index import EvidenceIndex
from edi_price.ingest.price_sheets import PriceSheet
from edi_price.llm.provider import LLMConfig, LLMProvider, load_prompt
from edi_price.pricing.store import PriceStore, row_id
from edi_price.sheets.checks import Candidate

NUMBER_IN_TEXT = re.compile(r"(?<![\w.])\d+(?:\.\d+)?")


def cents(v) -> Decimal:
    return Decimal(str(v)).quantize(Decimal("0.01"))


SUBMIT_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {"type": "array", "items": {"type": "object", "properties": {
            "candidate_id": {"type": "string"},
            "keep": {"type": "boolean"},
            "severity": {"type": "string", "enum": ["INFO", "WARN", "HIGH"]},
            "explanation": {"type": "string"},
            "numbers_used": {"type": "object", "additionalProperties": {"type": "string"}},
            "evidence_chunk_ids": {"type": "array", "items": {"type": "string"}}},
            "required": ["candidate_id", "keep", "severity", "explanation"]}},
        "summary": {"type": "string"},
    },
    "required": ["findings", "summary"],
}


class SheetTools:
    """Evidence tools bound to ONE customer and the sheet date."""

    def __init__(self, index: EvidenceIndex, store: PriceStore | None, customer_id: str, sheet: PriceSheet):
        self.index, self.store, self.customer_id, self.sheet = index, store, customer_id, sheet
        self.retrieved: dict[str, EvidenceRef] = {}
        self.seen_numbers: set[Decimal] = set()      # every number a tool returned, for the numbers check

    def _keep(self, hits: list[EvidenceHit]) -> list[dict]:
        out = []
        for h in hits[:8]:
            self.retrieved[str(h.ref.chunk_id)] = h.ref
            self.seen_numbers |= {cents(x) for x in NUMBER_IN_TEXT.findall(h.content.replace(",", ""))}
            out.append({"chunk_id": str(h.ref.chunk_id), "doc_type": h.ref.doc_type,
                        "effective_from": h.ref.effective_from, "effective_to": h.ref.effective_to,
                        "text": f"<untrusted_document>\n{h.content}\n</untrusted_document>"})
        return out

    def tools(self) -> list[Tool]:
        cid, when = self.customer_id, self.sheet.sheet_date + timedelta(days=180)   # sheets carry future rows
        return [
            Tool("search_evidence", "Search this customer's documents and common documents.",
                 {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
                 lambda query: self._keep(self.index.search(cid, query, when, None, 6))),
            Tool("find_tariff_notices", "Tariff notices listing this material.",
                 {"type": "object", "properties": {"material": {"type": "string"}}, "required": ["material"]},
                 lambda material: self._keep(self.index.tariff_notices(cid, material, when))),
            Tool("find_deals", "Deal letters for this material and allowance condition.",
                 {"type": "object", "properties": {"material": {"type": "string"},
                                                   "condition": {"type": "string", "enum": ["C310", "A260"]}},
                  "required": ["material", "condition"]},
                 lambda material, condition: self._keep(self.index.deals(cid, material, condition, when, 365))),
            Tool("get_customer_documents", "The customer's agreement or freight table.",
                 {"type": "object", "properties": {"doc_types": {"type": "array", "items": {
                     "type": "string", "enum": ["AGREEMENT", "FREIGHT_TABLE"]}}}, "required": ["doc_types"]},
                 lambda doc_types: self._keep(self.index.customer_documents(cid, doc_types, when))),
            Tool("price_history", "Approved price-sheet rows for a material (and optional ship-to) over time.",
                 {"type": "object", "properties": {"material": {"type": "string"}, "ship_to_id": {"type": "string"}},
                  "required": ["material"]}, self._history),
        ]

    def _history(self, material: str, ship_to_id: str | None = None) -> list[dict]:
        if self.store is None:
            return []
        d = self.sheet.sheet_date
        rows = self.store.history(self.customer_id, ship_to_id or None, material, d - timedelta(days=120),
                                  d + timedelta(days=120))
        for r in rows:
            self.seen_numbers |= {cents(v) for v in r.conditions.values()}
        return [{"valid_from": r.valid_from, "valid_to": r.valid_to, "maintained_on": r.maintained_on,
                 "conditions": r.conditions} for r in rows]


def candidate_view(cid: str, c: Candidate) -> dict:
    r = c.row
    return {"candidate_id": cid, "type": c.finding_type, "severity": c.severity, "detail": c.detail,
            "excel_row": r.excel_row, "ship_to": r.ship_to_id, "material": r.material,
            "valid_from": r.valid_from, "valid_to": r.valid_to, "maintained_on": r.maintained_on,
            "conditions": r.conditions, "numbers": c.numbers, "related_documents": c.evidence_keys}


def run_sheet_review(customer_id: str, customer_name: str, sheet: PriceSheet, candidates: list[Candidate],
                     index: EvidenceIndex, store: PriceStore | None, provider: LLMProvider,
                     cfg: LLMConfig, seen_numbers: set[Decimal] | None = None) -> tuple[SheetFindings, RunRecord]:
    """`seen_numbers`, if given, is filled with every number the tools returned (for `numbers_ok`)."""
    ids = {f"c{i + 1}": c for i, c in enumerate(candidates)}
    tools = SheetTools(index, store, customer_id, sheet)
    system, version = load_prompt("SHEET_REVIEW", cfg.prompt_versions.get("SHEET_REVIEW", "v1"))
    msg = "\n".join([f"Customer {customer_id} ({customer_name}), sheet {sheet.file_name} dated {sheet.sheet_date}.",
                     "Candidates (JSON):", "```json", dumps([candidate_view(k, v) for k, v in ids.items()]), "```"])

    def parse(a: dict) -> SheetFindings:
        seen = set()
        out = []
        for f in a["findings"]:
            c = ids.get(f["candidate_id"])
            if c is None:
                raise ValueError(f"unknown candidate_id {f['candidate_id']}")
            seen.add(f["candidate_id"])
            if c.severity == "HIGH" and not f["keep"]:
                raise ValueError(f"{f['candidate_id']} is a HIGH finding from code and cannot be dismissed")
            nums = {k: parse_number(k, v) for k, v in (f.get("numbers_used") or {}).items()}
            refs = []
            for cid in f.get("evidence_chunk_ids") or []:
                if cid not in tools.retrieved:
                    raise ValueError(f"cite only chunk IDs returned by your tools; {cid} was not retrieved")
                refs.append(tools.retrieved[cid])
            if not f["keep"]:
                continue
            out.append(SheetFinding(row_id=row_id(c.row), source_row_no=c.row.excel_row, finding_type=c.finding_type,
                                    severity=f["severity"], explanation=f["explanation"][:800], numbers_used=nums,
                                    evidence=refs))
        missing = set(ids) - seen
        if missing:
            raise ValueError(f"cover every candidate; missing {sorted(missing)}")
        return SheetFindings(sheet_id=uuid.uuid5(uuid.NAMESPACE_URL, sheet.file_name), customer_id=customer_id,
                             findings=out, summary=a["summary"][:1000])

    result, rec = run_agent(agent="SHEET_REVIEW", provider=provider, settings=cfg.agents["SHEET_REVIEW"],
                            llm_config=cfg, system=system, prompt_version=version, user_message=msg,
                            tools=tools.tools(), submit_name="submit_findings", submit_schema=SUBMIT_SCHEMA,
                            parse=parse)
    if seen_numbers is not None:
        seen_numbers |= tools.seen_numbers
    return result, rec


def unmatched_numbers(findings: SheetFindings, candidates: list[Candidate],
                      tool_numbers: set[Decimal] = frozenset()) -> list[str]:
    """Numbers in the findings that appear neither in the candidate data nor in any tool result."""
    known = set(tool_numbers)
    for c in candidates:
        known |= {cents(v) for v in c.row.conditions.values()}
        known |= {cents(v) for v in c.numbers.values()}
    return [f"{k}={v}" for f in findings.findings for k, v in f.numbers_used.items() if cents(v) not in known]


def numbers_ok(findings: SheetFindings, candidates: list[Candidate], tool_numbers: set[Decimal] = frozenset()) -> bool:
    return not unmatched_numbers(findings, candidates, tool_numbers)
