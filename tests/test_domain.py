from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from edi_price.domain.state import (
    CaseState,
    CaseStatus,
    CaseType,
    Diagnosis,
    EvidenceRef,
    JudgeVerdict,
    RecommendedAction,
    RootCause,
    RuleCheck,
    Verdict,
)
from edi_price.domain.tools import TOOL_ALLOWLIST


def _diag(**kw):
    base = dict(case_line_id=uuid4(), categories=[RootCause.MISSING_TARIFF],
                explanation="Customer price $22.70 matches the pre-tariff price; ZOKT $1.20 is missing.",
                recommended_action=RecommendedAction.CONTACT_CUSTOMER,
                numbers_used={"customer_net": Decimal("22.70"), "ZOKT": Decimal("1.20")},
                evidence=[EvidenceRef(doc_id=uuid4(), chunk_id=uuid4(), doc_type="TARIFF_NOTICE")],
                confidence=0.9)
    base.update(kw)
    return Diagnosis(**base)


def test_valid_diagnosis():
    assert _diag().categories == [RootCause.MISSING_TARIFF]


def test_diagnosis_needs_evidence_or_reason():
    with pytest.raises(ValidationError):
        _diag(evidence=[])
    assert _diag(evidence=[], no_evidence_reason="No agreement on file").no_evidence_reason


def test_escalate_requires_question():
    with pytest.raises(ValidationError):
        _diag(recommended_action=RecommendedAction.ESCALATE)


def test_judge_cannot_pass_failed_checks():
    with pytest.raises(ValidationError):
        JudgeVerdict(target_type="DIAGNOSIS", target_id=uuid4(),
                     rule_checks=[RuleCheck(name="numbers_match_tools", passed=False)], verdict=Verdict.PASS)


def test_case_state_machine():
    s = CaseState(case_id=uuid4(), case_ref="C-1", customer_id="100101", case_type=CaseType.EARLY_WARNING,
                  status=CaseStatus.NEW, lock_version=1)
    s.transition(CaseStatus.MATCHING)
    with pytest.raises(ValueError):
        s.transition(CaseStatus.SENT)


def test_comms_cannot_reach_pricing_tools():
    assert "build_waterfall" not in TOOL_ALLOWLIST["COMMS"]
    assert "search_evidence" not in TOOL_ALLOWLIST["COMMS"]
    assert not any(t.startswith("send") for tools in TOOL_ALLOWLIST.values() for t in tools)
