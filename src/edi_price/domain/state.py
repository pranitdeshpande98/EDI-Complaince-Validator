"""
State schemas and agent I/O contracts — EDI Price-Compliance System (draft v1)

Rules encoded here:
  * Agents exchange ONLY these validated models (no free-form text between agents).
  * Every number an agent states must appear in `numbers_used` and match tool output
    (verified by the judge's code checks).
  * Each agent gets its own *Context* model = the only data it can see.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=False, str_strip_whitespace=True)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class CaseType(StrEnum):
    EARLY_WARNING = "EARLY_WARNING"      # raw EDI vs Excel, before SAP export
    BLOCKED_ORDER = "BLOCKED_ORDER"      # A2
    PRICE_SHEET = "PRICE_SHEET"          # A1
    BILLING_CHECK = "BILLING_CHECK"      # A4


class CaseStatus(StrEnum):
    NEW = "NEW"
    MATCHING = "MATCHING"
    WAITING_FOR_PARTNER_FILE = "WAITING_FOR_PARTNER_FILE"
    ANALYZING = "ANALYZING"
    JUDGING = "JUDGING"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    READY_FOR_REVIEW = "READY_FOR_REVIEW"
    APPROVED = "APPROVED"
    SENT = "SENT"
    CLOSED = "CLOSED"
    SUPERSEDED = "SUPERSEDED"
    ESCALATED = "ESCALATED"
    ERROR = "ERROR"
    WAITING_FOR_LLM = "WAITING_FOR_LLM"


ALLOWED_TRANSITIONS: dict[CaseStatus, set[CaseStatus]] = {
    CaseStatus.NEW: {CaseStatus.MATCHING, CaseStatus.ERROR},
    CaseStatus.MATCHING: {CaseStatus.ANALYZING, CaseStatus.WAITING_FOR_PARTNER_FILE,
                          CaseStatus.ESCALATED, CaseStatus.ERROR},
    CaseStatus.WAITING_FOR_PARTNER_FILE: {CaseStatus.ANALYZING, CaseStatus.ESCALATED,
                                          CaseStatus.SUPERSEDED},
    CaseStatus.ANALYZING: {CaseStatus.JUDGING, CaseStatus.AWAITING_HUMAN, CaseStatus.ERROR,
                           CaseStatus.WAITING_FOR_LLM, CaseStatus.SUPERSEDED},
    CaseStatus.JUDGING: {CaseStatus.ANALYZING, CaseStatus.READY_FOR_REVIEW,
                         CaseStatus.AWAITING_HUMAN, CaseStatus.ESCALATED, CaseStatus.ERROR},
    CaseStatus.AWAITING_HUMAN: {CaseStatus.ANALYZING, CaseStatus.APPROVED,
                                CaseStatus.CLOSED, CaseStatus.ESCALATED, CaseStatus.SUPERSEDED},
    CaseStatus.READY_FOR_REVIEW: {CaseStatus.APPROVED, CaseStatus.AWAITING_HUMAN,
                                  CaseStatus.CLOSED, CaseStatus.SUPERSEDED},
    CaseStatus.APPROVED: {CaseStatus.SENT, CaseStatus.CLOSED},
    CaseStatus.SENT: {CaseStatus.CLOSED},
    CaseStatus.ERROR: {CaseStatus.ANALYZING, CaseStatus.CLOSED},
    CaseStatus.WAITING_FOR_LLM: {CaseStatus.ANALYZING, CaseStatus.ERROR},
    CaseStatus.ESCALATED: {CaseStatus.AWAITING_HUMAN, CaseStatus.CLOSED},
    CaseStatus.CLOSED: set(),
    CaseStatus.SUPERSEDED: set(),
}


class RootCause(StrEnum):
    UOM_MISMATCH = "UOM_MISMATCH"
    MISSING_TARIFF = "MISSING_TARIFF"
    EXPIRED_OR_MISSING_ALLOWANCE = "EXPIRED_OR_MISSING_ALLOWANCE"
    ALLOWANCE_APPLICABILITY = "ALLOWANCE_APPLICABILITY"
    ALLOWANCE_DROPPED_IN_MAPPING = "ALLOWANCE_DROPPED_IN_MAPPING"
    MAPPING_ERROR_OTHER = "MAPPING_ERROR_OTHER"
    ROUNDING = "ROUNDING"
    PRICE_MAINTAINED_AFTER_ORDER = "PRICE_MAINTAINED_AFTER_ORDER"
    CUSTOMER_ERROR = "CUSTOMER_ERROR"


class RecommendedAction(StrEnum):
    CONTACT_CUSTOMER = "CONTACT_CUSTOMER"
    FIX_PRICE_SHEET = "FIX_PRICE_SHEET"
    FIX_CLEO_MAP = "FIX_CLEO_MAP"
    RELEASE_AS_IS = "RELEASE_AS_IS"          # e.g. rounding within tolerance
    REPRICE_ORDER = "REPRICE_ORDER"          # human does it in SAP
    ESCALATE = "ESCALATE"


class Settlement(StrEnum):
    OFF_INVOICE = "OFF_INVOICE"
    BILL_BACK = "BILL_BACK"


class Role(StrEnum):
    SALES_REP = "SALES_REP"
    PRICING_MGR = "PRICING_MGR"
    AR_ANALYST = "AR_ANALYST"
    EDI_IT = "EDI_IT"
    ADMIN = "ADMIN"


class QuestionTrigger(StrEnum):
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"
    JUDGE_FAILED = "JUDGE_FAILED"
    AMBIGUOUS_MATCH = "AMBIGUOUS_MATCH"
    MISSING_DOCUMENT = "MISSING_DOCUMENT"
    HIGH_AMOUNT = "HIGH_AMOUNT"
    UNKNOWN_EDI_PATTERN = "UNKNOWN_EDI_PATTERN"
    UNKNOWN_PARTY = "UNKNOWN_PARTY"          # DUNS not in EDPAR
    NO_PRICE_ROW = "NO_PRICE_ROW"
    SHEET_ANOMALY = "SHEET_ANOMALY"
    MEMORY_CONFLICT = "MEMORY_CONFLICT"


class Verdict(StrEnum):
    PASS = "PASS"      # noqa: S105 (a verdict, not a password)
    REVISE = "REVISE"
    ESCALATE = "ESCALATE"


# ---------------------------------------------------------------------------
# Shared value objects
# ---------------------------------------------------------------------------
class WaterfallLine(Strict):
    condition_code: str                       # ZOKG, ZOKF, ZOKT, F340, C310, A260, D240
    description: str
    category: Literal["BASE", "FREIGHT", "TARIFF", "ALLOWANCE"]
    sign: Literal[-1, 1]
    amount: Decimal                           # per UOM, positive; sign applied in net
    applied: bool
    settlement: Settlement | None = None   # allowances only
    not_applied_reason: str | None = None  # e.g. "requires pickup; order is delivered"


class Waterfall(Strict):
    """Produced ONLY by the build_waterfall tool. Agents never construct this."""
    price_row_id: UUID
    sheet_version: int
    ship_to_specific: bool                    # False = fallback 'all ship-tos' row
    uom: str
    valid_from: date
    valid_to: date
    maintained_on: datetime
    lines: list[WaterfallLine]
    expected_net: Decimal


class EvidenceRef(Strict):
    doc_id: UUID
    chunk_id: UUID
    doc_type: str
    section_ref: str | None = None
    effective_from: date | None = None
    effective_to: date | None = None


class HumanQuestion(Strict):
    trigger: QuestionTrigger
    text: str = Field(max_length=600)
    options: list[str] = Field(default_factory=list, max_length=6)
    required_role: Role


class HumanAnswer(Strict):
    question_id: UUID
    user_id: UUID
    choice: str | None = None
    note: str | None = Field(default=None, max_length=2000)
    answered_at: datetime


class CaseLine(Strict):
    case_line_id: UUID
    po_line_id: UUID | None = None
    sap_blocked_id: int | None = None
    sap_billing_id: int | None = None
    material: str
    qty: Decimal
    uom: str
    customer_net: Decimal | None = None    # from raw EDI
    expected_net: Decimal | None = None    # from Excel via calculator
    sap_net: Decimal | None = None         # from SAP export
    difference: Decimal | None = None
    amount_at_stake: Decimal | None = None
    waterfall: Waterfall | None = None
    customer_allowances: dict[str, Decimal] = Field(default_factory=dict)  # from SAC/G72


# ---------------------------------------------------------------------------
# Agent OUTPUT contracts
# ---------------------------------------------------------------------------
class Diagnosis(Strict):
    """Root-cause agent output, one per case line."""
    case_line_id: UUID
    categories: list[RootCause] = Field(min_length=1, max_length=2)
    explanation: str = Field(min_length=20, max_length=1500)
    recommended_action: RecommendedAction
    numbers_used: dict[str, Decimal]          # every number mentioned in explanation
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=8)
    no_evidence_reason: str | None = None
    confidence: float = Field(ge=0, le=1)
    question: HumanQuestion | None = None  # set when the agent wants a human

    @field_validator("categories")
    @classmethod
    def _unique(cls, v: list[RootCause]) -> list[RootCause]:
        if len(set(v)) != len(v):
            raise ValueError("duplicate categories")
        return v

    @model_validator(mode="after")
    def _evidence_or_reason(self) -> Diagnosis:
        if not self.evidence and not self.no_evidence_reason:
            raise ValueError("cite evidence or state no_evidence_reason")
        if self.recommended_action == RecommendedAction.ESCALATE and self.question is None:
            raise ValueError("ESCALATE requires a question for the human")
        return self


class RuleCheck(Strict):
    name: Literal["numbers_match_tools", "citations_valid", "citations_customer_scope",
                  "citations_effective_on_po_date", "category_allowed", "no_cross_customer",
                  "recipient_approved", "no_cost_leak", "no_unauthorized_commitment",
                  "template_used", "schema_valid", "category_matches_hypotheses", "numbers_in_text_match_tools"]
    passed: bool
    detail: str | None = None


class JudgeVerdict(Strict):
    target_type: Literal["DIAGNOSIS", "EMAIL_DRAFT", "SHEET_FINDING"]
    target_id: UUID
    rule_checks: list[RuleCheck]              # code checks run first
    verdict: Verdict
    reasons: list[str] = Field(default_factory=list, max_length=10)
    revise_instructions: str | None = Field(default=None, max_length=800)
    rubric: dict[Literal["clear", "correct", "actionable"], int] | None = None   # 1-5 each

    @model_validator(mode="after")
    def _consistent(self) -> JudgeVerdict:
        if self.verdict == Verdict.PASS and not all(c.passed for c in self.rule_checks):
            raise ValueError("cannot PASS with failed rule checks")
        if self.verdict == Verdict.REVISE and not self.revise_instructions:
            raise ValueError("REVISE needs instructions")
        return self


class EmailDraft(Strict):
    """Comms agent output. Recipient is a contact_id, never a free email address."""
    case_id: UUID
    contact_id: UUID
    template_id: str
    subject: str = Field(max_length=150)
    body: str = Field(max_length=4000)
    referenced_po: str
    amounts_mentioned: dict[str, Decimal]     # verified against v_comms_case
    flag_855_price_change: bool = False

    @field_validator("subject")
    @classmethod
    def _one_line(cls, v: str) -> str:
        # a line break in a subject is how extra headers (Bcc:, To:) are smuggled into an email
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in v):
            raise ValueError("the subject must be one line of text")
        return v


class SheetFindingType(StrEnum):
    BIG_CHANGE = "BIG_CHANGE"
    OVERLAPPING_DATES = "OVERLAPPING_DATES"
    AGREEMENT_CONFLICT = "AGREEMENT_CONFLICT"
    MISSING_CONDITION = "MISSING_CONDITION"          # e.g. tariff expected but blank
    EXPIRED_ALLOWANCE_STILL_PRESENT = "EXPIRED_ALLOWANCE_STILL_PRESENT"
    UNKNOWN_SHIP_TO = "UNKNOWN_SHIP_TO"
    ANOMALY = "ANOMALY"
    DATA_QUALITY = "DATA_QUALITY"


class SheetFinding(Strict):
    row_id: UUID
    source_row_no: int
    finding_type: SheetFindingType
    severity: Literal["INFO", "WARN", "HIGH"]
    explanation: str = Field(max_length=800)
    numbers_used: dict[str, Decimal] = Field(default_factory=dict)
    evidence: list[EvidenceRef] = Field(default_factory=list)
    question: HumanQuestion | None = None


class SheetFindings(Strict):
    sheet_id: UUID
    customer_id: str                          # one customer slice per run
    findings: list[SheetFinding]
    summary: str = Field(max_length=1000)


# ---------------------------------------------------------------------------
# Per-agent CONTEXT (the only data each agent can see) — built by code
# ---------------------------------------------------------------------------
class RootCauseContext(Strict):
    case_id: UUID
    customer_id: str
    customer_name: str
    ship_to_id: str | None
    po_number: str
    po_date: date
    order_received_at: datetime
    is_pickup: bool
    lines: list[CaseLine]
    partner_quirks: list[str]
    tolerances: dict[str, Decimal]
    revise_instructions: str | None = None # from judge, on retry
    human_answers: list[HumanAnswer] = Field(default_factory=list)


class SheetReviewContext(Strict):
    sheet_id: UUID
    previous_sheet_id: UUID | None
    customer_id: str
    customer_name: str
    thresholds: dict[str, Decimal]


class CommsContext(Strict):
    """Approved fields only — no cost build-up, no agent reasoning, no other customers."""
    case_id: UUID
    customer_id: str
    customer_name: str
    po_number: str
    contact_id: UUID
    contact_name: str
    approved_lines: list[dict]                # from outbound.v_comms_case only
    approved_reason_text: str                 # written/edited by the human approver
    allowed_templates: list[str]
    partner_supports_855_price_change: bool


class JudgeContext(Strict):
    target_type: Literal["DIAGNOSIS", "EMAIL_DRAFT", "SHEET_FINDING"]
    target: dict                              # the output being judged
    tool_results: list[dict]                  # only results referenced by the target
    evidence_chunks: list[dict]               # only chunks cited by the target
    customer_id: str
    po_date: date | None = None


# ---------------------------------------------------------------------------
# LangGraph CASE STATE (persisted by the Postgres checkpointer)
# ---------------------------------------------------------------------------
class CaseState(Strict):
    case_id: UUID
    case_ref: str
    customer_id: str
    case_type: CaseType
    status: CaseStatus
    lock_version: int

    lines: list[CaseLine] = Field(default_factory=list)
    diagnoses: list[Diagnosis] = Field(default_factory=list)
    sheet_findings: SheetFindings | None = None
    verdicts: list[JudgeVerdict] = Field(default_factory=list)
    revise_count: int = 0                     # max 2, then human
    pending_question: HumanQuestion | None = None
    human_answers: list[HumanAnswer] = Field(default_factory=list)
    approval_ids: list[UUID] = Field(default_factory=list)
    email_draft: EmailDraft | None = None
    deduction_risk: float | None = None    # A4

    partner_config_version: int | None = None
    customer_config_version: int | None = None
    prompt_versions: dict[str, str] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    trace_id: str | None = None

    def transition(self, to: CaseStatus) -> None:
        if to not in ALLOWED_TRANSITIONS[self.status]:
            raise ValueError(f"illegal transition {self.status} -> {to}")
        self.status = to


MAX_REVISIONS = 2
