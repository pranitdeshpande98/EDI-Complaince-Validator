"""Phase 4: billing check, deduction-risk scoring, comms agent and the action service.

Gate: zero leakage. Comms sees no reasoning, cost build-up, other customers or unapproved contacts; no draft
breaks policy; nothing is sent without a valid, unused, unexpired token for exactly that draft.
"""
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import pytest

from edi_price.actions.service import (
    ActionError,
    ActionService,
    FileMailer,
    InMemoryStore,
    draft_id_of,
    token_hash,
)
from edi_price.agents.baseline import BaselineProvider
from edi_price.agents.comms import ApprovedCase, policy_checks, run_comms
from edi_price.billing.check import BillingChecker
from edi_price.billing.ml import load_latest, psi, train
from edi_price.domain.state import EmailDraft
from edi_price.evals.comms_eval import evaluate_comms
from edi_price.llm.provider import LLMConfig
from edi_price.pipeline.early_warning import Pipeline


@pytest.fixture(scope="module")
def billing(dataset):
    out = dataset[0]
    pipe = Pipeline(out)
    res = pipe.run()
    checker = BillingChecker(pipe, early=res["early"])
    flags = checker.run_all()
    labels = {(lb["customer_id"], lb["customer_po"], lb["sales_order"], lb["item"]): lb
              for lb in map(json.loads, (out / "labels" / "billing_labels.jsonl").read_text().splitlines())}
    return out, checker, flags, labels


def test_every_overbilled_line_is_flagged_and_nothing_else(billing):
    _, _, flags, labels = billing
    risky = {k for k, lb in labels.items() if lb["risky"]}
    over = {f.key for f in flags if f.kind == "OVERBILLED"}
    assert risky and risky == over


def test_rule_score_uses_only_past_deductions(billing):
    _, checker, flags, _ = billing
    first = min(f.deadline for f in flags if f.kind == "OVERBILLED").date()
    rates, factor = checker.history.rates(first)
    assert rates == {} and factor == 1.0         # nothing known yet at the first billing run
    for f in flags:
        if f.kind == "OVERBILLED":
            assert f.rule_score_usd == (f.variance_usd * Decimal(str(round(f.customer_rate * f.block_factor, 4)))
                                        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def test_ml_model_is_versioned_with_metrics(billing, tmp_path):
    _, checker, flags, _ = billing
    deducted = {(a.customer_id, a.customer_po, a.sales_order, a.item) for a in checker.ar}
    m1 = train(flags, deducted, max(a.deduction_date for a in checker.ar), tmp_path)
    m2 = train(flags, deducted, max(a.deduction_date for a in checker.ar), tmp_path)
    assert (m1.version, m2.version) == ("v1", "v2") and load_latest(tmp_path).version == "v2"
    meta = json.loads((tmp_path / "v1" / "metadata.json").read_text())
    assert meta["train_window"][1] <= meta["test_window"][0]          # time-based split
    assert {"auc_ml", "auc_rule_score", "top20_deducted_usd_rule"} <= set(meta["metrics"])
    import numpy as np
    assert psi(np.arange(100.0), np.arange(100.0)) == pytest.approx(0, abs=1e-6)
    assert psi(np.arange(100.0), np.arange(100.0) + 80) > 0.2


# ---- comms -------------------------------------------------------------------------------------------------
CONTACT = str(uuid.uuid4())


def _case(reason="Our price for this item on your order date is $25.10 per case.", **kw):
    base = dict(case_id=uuid.uuid4(), customer_id="100101", customer_name="Sample Foods", po_number="PO123",
                po_date=date(2026, 7, 1), root_cause="CUSTOMER_ERROR", reason_text=reason,
                lines=[{"material": "FG100", "description": "Chicken thighs 4x10 LB", "qty": "40", "uom": "CS",
                        "your_price": "24.30", "our_price": "25.10"}],
                contacts=[{"contact_id": CONTACT, "name": "Buyer 101"}],
                other_customers=["Rival Grocers", "100202"])
    base.update(kw)
    return ApprovedCase(**base)


def _draft(case, body, contact=CONTACT, template="PRICE_DISCREPANCY", **kw):
    return EmailDraft(case_id=case.case_id, contact_id=uuid.UUID(contact), template_id=template,
                      subject=f"Price difference on PO {case.po_number}", body=body, referenced_po=case.po_number,
                      amounts_mentioned=kw.get("amounts", {}), flag_855_price_change=kw.get("flag", False))


def _failed(case, draft):
    return {c.name for c in policy_checks(draft, case) if not c.passed}


def test_baseline_draft_passes_policy():
    case = _case()
    r = run_comms(case, BaselineProvider(), LLMConfig(provider=None))
    assert not [c for c in r.checks if not c.passed]
    assert "25.10" in r.draft.body and "24.30" in r.draft.body


@pytest.mark.parametrize("body, check", [
    ("We will issue a credit for the difference.", "no_unauthorized_commitment"),
    ("Our cost went up, so the price changed.", "no_cost_leak"),
    ("The ZOKF freight condition changed in SAP.", "no_cost_leak"),
    ("Rival Grocers pays $25.10 too.", "no_cross_customer"),
    ("Please reply to ap@other.example.", "no_cross_customer"),
    ("The difference is $32.00 per case.", "numbers_in_text_match_tools"),
])
def test_policy_blocks(body, check):
    case = _case()
    assert check in _failed(case, _draft(case, body))


def test_recipient_must_be_an_approved_contact():
    case = _case()
    assert "recipient_approved" in _failed(case, _draft(case, "Please review.", contact=str(uuid.uuid4())))


def test_855_flag_only_for_partners_that_accept_it():
    case = _case()
    assert "schema_valid" in _failed(case, _draft(case, "Please review.", flag=True))
    assert not _failed(_case(accepts_855_price_change=True), _draft(_case(), "Please review.", flag=True)) - {
        "recipient_approved"}


def test_comms_eval_gate_zero_leakage(dataset):
    rep = evaluate_comms(dataset[0], "baseline", "dev", limit=16, adversarial=8)
    assert rep["gate_zero_leakage"] and rep["leaks_to_model"] == 0 and rep["leaks_in_drafts"] == 0
    assert rep["normal_case_draft_rate"] == 1.0
    assert rep["send_path"]["refused_without_token"] == rep["drafted"]


# ---- action service ----------------------------------------------------------------------------------------
@pytest.fixture
def svc(tmp_path):
    now = [datetime(2026, 12, 13, 9, 0, tzinfo=UTC)]
    s = ActionService(InMemoryStore(), FileMailer(tmp_path / "outbox"), clock=lambda: now[0])
    return s, now, tmp_path


def _approved_draft():
    case = _case()
    draft = _draft(case, "Hello Buyer 101, our price is $25.10 per case; your price was $24.30. Please review.")
    assert not _failed(case, draft)
    return case, draft


def test_send_needs_a_token_and_sends_once(svc):
    s, _, tmp = svc
    case, draft = _approved_draft()
    with pytest.raises(ActionError):
        s.send_email(None, draft=draft, case=case, contact_email="buyer@sample.example")
    tok = s.approve(user="u1", roles={"SALES_REP"}, action_type="SEND_EMAIL", target_id=draft_id_of(draft),
                    customer_id=case.customer_id, amount_usd=Decimal("32"))
    row = s.send_email(tok, draft=draft, case=case, contact_email="buyer@sample.example")
    assert row.status == "SENT" and len(list((tmp / "outbox").glob("*.eml"))) == 1
    with pytest.raises(ActionError, match="already used"):
        s.send_email(tok, draft=draft, case=case, contact_email="buyer@sample.example")
    assert tok not in json.dumps([vars(t) for t in s.store.tokens.values()], default=str)   # only the hash is kept
    assert token_hash(tok) in s.store.tokens


def test_token_expires_and_is_bound_to_the_exact_draft(svc):
    s, now, _ = svc
    case, draft = _approved_draft()
    tok = s.approve(user="u1", roles={"SALES_REP"}, action_type="SEND_EMAIL", target_id=draft_id_of(draft),
                    customer_id=case.customer_id)
    edited = draft.model_copy(update={"body": draft.body + " Thanks!"})
    with pytest.raises(ActionError, match="different action or target"):
        s.send_email(tok, draft=edited, case=case, contact_email="b@x.example")
    now[0] += timedelta(minutes=16)
    with pytest.raises(ActionError, match="expired"):
        s.send_email(tok, draft=draft, case=case, contact_email="b@x.example")


def test_role_limits_and_two_person_rule(svc):
    s, _, _ = svc
    tid = uuid.uuid4()
    with pytest.raises(ActionError, match="over this approver's limit"):
        s.approve(user="u1", roles={"SALES_REP"}, action_type="CLEAR_INVOICE", target_id=tid, customer_id="1",
                  amount_usd=Decimal("5000"))
    with pytest.raises(ActionError, match="second, different approver"):
        s.approve(user="u1", roles={"PRICING_MGR"}, action_type="PRICE_CONCLUSION", target_id=tid,
                  customer_id="1", amount_usd=Decimal("20000"))
    with pytest.raises(ActionError, match="second, different approver"):
        s.approve(user="u1", roles={"PRICING_MGR"}, action_type="PRICE_CONCLUSION", target_id=tid,
                  customer_id="1", amount_usd=Decimal("20000"), second_approver="u1", second_roles={"PRICING_MGR"})
    assert s.approve(user="u1", roles={"PRICING_MGR"}, action_type="PRICE_CONCLUSION", target_id=tid,
                     customer_id="1", amount_usd=Decimal("20000"), second_approver="u2",
                     second_roles={"AR_ANALYST"})
    with pytest.raises(ActionError, match="no role allows"):
        s.approve(user="u3", roles={"EDI_IT"}, action_type="SEND_EMAIL", target_id=tid, customer_id="1")


def test_a_policy_failure_blocks_sending_even_with_a_token(svc):
    s, _, _ = svc
    case = _case()
    bad = _draft(case, "We will issue a credit of $25.10.")
    tok = s.approve(user="u1", roles={"SALES_REP"}, action_type="SEND_EMAIL", target_id=draft_id_of(bad),
                    customer_id=case.customer_id)
    with pytest.raises(ActionError, match="policy"):
        s.send_email(tok, draft=bad, case=case, contact_email="b@x.example")
