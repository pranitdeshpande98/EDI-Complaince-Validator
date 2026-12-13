"""
Tool specifications — EDI Price-Compliance System (draft v1)

All tools are deterministic code. Agents call them; tools never call LLMs.
Every tool:
  * takes customer_id from the CASE CONTEXT (injected by the runtime), never from the LLM
  * runs under the calling agent's DB role (RLS limits rows to that customer)
  * is logged to ops.tool_calls with an args hash
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from pydantic import BaseModel

from edi_price.domain.state import EvidenceRef, HumanQuestion, RuleCheck, Waterfall


# ---------------------------------------------------------------------------
# I/O models
# ---------------------------------------------------------------------------
class PartyResolution(BaseModel):
    customer_id: str | None
    ship_to_id: str | None
    unknown_duns: list[str] = []              # -> UNKNOWN_PARTY question


class MaterialResolution(BaseModel):
    material: str | None
    matched_by: Literal["CUSTOMER_ITEM", "GTIN", "VENDOR_ITEM"] | None


class UomConversion(BaseModel):
    value: Decimal
    factor: Decimal                           # from MARM, never guessed
    from_uom: str
    to_uom: str


class PriceRowRef(BaseModel):
    price_row_id: UUID
    sheet_version: int
    ship_to_specific: bool
    valid_from: date
    valid_to: date


class PriceCandidate(BaseModel):
    """One hypothesis that explains the customer's price, tested in code."""
    hypothesis: Literal[
        "EXACT_MATCH", "UOM_CONVERTED", "WITHOUT_TARIFF", "WITH_EXPIRED_ALLOWANCE",
        "WITHOUT_ALLOWANCE", "PICKUP_ALLOWANCE_ON_DELIVERED", "OTHER_SHIP_TO_PRICE",
        "PREVIOUS_SHEET_VERSION", "WITHIN_ROUNDING", "EACH_PRICE_ROUNDED", "ALLOWANCE_IN_EDI_NOT_IN_SAP",
        "MAP_UOM_CONVERSION", "COMBINED", "NO_EXPLANATION"]
    matches: bool
    implied_net: Decimal
    delta_to_customer: Decimal
    detail: dict


class PriceVersion(BaseModel):
    price_row_id: UUID
    sheet_version: int
    valid_from: date
    valid_to: date
    maintained_on: str
    net: Decimal


class EvidenceHit(BaseModel):
    ref: EvidenceRef
    content: str                              # wrapped as UNTRUSTED DATA in prompts
    score: float


class MemoryHit(BaseModel):
    memory_id: UUID
    memory_type: Literal["EPISODIC", "SEMANTIC", "PROCEDURAL"]
    content: str
    valid_from: date | None
    valid_to: date | None


class SheetChange(BaseModel):
    row_id: UUID
    source_row_no: int
    ship_to_id: str | None
    material: str
    condition_code: str
    old_amount: Decimal | None
    new_amount: Decimal | None
    pct_change: Decimal | None


class AnomalyScore(BaseModel):
    row_id: UUID
    score: float                              # higher = more unusual
    top_reasons: list[str]


class DeductionRisk(BaseModel):
    case_line_id: UUID
    probability: float
    top_factors: list[str]
    model_version: str


class PartnerRules(BaseModel):
    supports_855: bool
    accepts_price_change_status: bool
    notes: list[str]


class RenderedEmail(BaseModel):
    subject: str
    body: str
    template_id: str


# ---------------------------------------------------------------------------
# Tool interfaces
# ---------------------------------------------------------------------------
class Tools(Protocol):
    # --- matching / master data -------------------------------------------
    def resolve_parties(self, bill_to_duns: str, ship_to_duns: str) -> PartyResolution: ...
    def resolve_material(self, qualifier: str, product_id: str) -> MaterialResolution: ...
    def convert_uom(self, material: str, value: Decimal, from_uom: str,
                    to_uom: str, kind: Literal["QTY", "PRICE"]) -> UomConversion: ...

    # --- pricing (all arithmetic lives here) -------------------------------
    def lookup_price_row(self, ship_to_id: str | None, material: str,
                         pricing_date: date) -> PriceRowRef | None: ...
    def build_waterfall(self, price_row_id: UUID, is_pickup: bool) -> Waterfall: ...
    def test_price_hypotheses(self, case_line_id: UUID) -> list[PriceCandidate]: ...
    def price_history(self, ship_to_id: str | None, material: str,
                      date_from: date, date_to: date) -> list[PriceVersion]: ...

    # --- knowledge ---------------------------------------------------------
    def search_evidence(self, query: str, as_of_date: date,
                        doc_types: list[str] | None = None,
                        k: int = 6) -> list[EvidenceHit]: ...          # runtime caps k at 10
    def read_memory(self, query: str, as_of_date: date,
                    types: list[str] | None = None, k: int = 5) -> list[MemoryHit]: ...

    # --- price sheet -------------------------------------------------------
    def sheet_diff(self, sheet_id: UUID, previous_sheet_id: UUID) -> list[SheetChange]: ...
    def anomaly_scores(self, sheet_id: UUID) -> list[AnomalyScore]: ...

    # --- billing -----------------------------------------------------------
    def deduction_risk(self, case_line_id: UUID) -> DeductionRisk: ...

    # --- comms -------------------------------------------------------------
    def partner_rules(self) -> PartnerRules: ...
    def render_template(self, template_id: str, fields: dict) -> RenderedEmail: ...

    # --- judge (code checks run BEFORE the LLM judge) ----------------------
    def verify_numbers(self, numbers_used: dict[str, Decimal],
                       tool_result_ids: list[UUID]) -> RuleCheck: ...
    def verify_citations(self, evidence: list[EvidenceRef], po_date: date | None) -> list[RuleCheck]: ...
    def leakage_scan(self, text: str) -> RuleCheck: ...
    def email_policy_check(self, draft_id: UUID) -> list[RuleCheck]: ...

    # --- human in the loop -------------------------------------------------
    def ask_human(self, question: HumanQuestion) -> UUID: ...   # triggers LangGraph interrupt


# ---------------------------------------------------------------------------
# Allowlist per agent (enforced by the runtime; anything else = rejected + audited)
# ---------------------------------------------------------------------------
TOOL_ALLOWLIST: dict[str, set[str]] = {
    "ROOT_CAUSE": {
        "convert_uom", "lookup_price_row", "build_waterfall", "test_price_hypotheses",
        "price_history", "search_evidence", "find_tariff_notices", "find_deals", "find_price_change_letters",
        "get_customer_documents", "read_memory", "ask_human",
    },
    "SHEET_REVIEW": {
        "sheet_diff", "anomaly_scores", "price_history", "search_evidence", "find_tariff_notices", "find_deals",
        "get_customer_documents", "read_memory", "ask_human",
    },
    "COMMS": {
        "partner_rules", "render_template", "ask_human",
    },
    "CHAT": {                    # read-only, one case; no tool that changes anything
        "case_summary", "read_diagnosis", "case_history", "search_evidence", "price_history",
    },
    "JUDGE": {
        "verify_numbers", "verify_citations", "leakage_scan", "email_policy_check",
    },
}
# resolve_parties / resolve_material run in INGESTION (service code), not by agents.
# deduction_risk runs in the BILLING workflow node; its result is passed to ROOT_CAUSE.

TOOL_DB_ROLE = {
    "ROOT_CAUSE": "agent_root_cause",
    "SHEET_REVIEW": "agent_sheet_review",
    "COMMS": "agent_comms",
    "JUDGE": "agent_judge",
}

# Hard limits per agent run
RUN_LIMITS = {
    "max_tool_calls": 15,
    "max_llm_turns": 8,
    "timeout_seconds": 120,
    "max_output_tokens": 2000,
}
