"""The case list and every step on a case: analyse, answer, approve, decide, draft, edit, send.

After each save the page is reloaded to check the change was stored, not only shown."""
import re

import pytest
from playwright.sync_api import Page, expect
from ui_helpers import BASE, sign_in, toast

pytestmark = pytest.mark.ui


def open_case(page: Page, case: dict) -> None:
    page.goto(f"{BASE}/cases/{case['case_id']}")
    if page.get_by_role("button", name="Sign in with your company account").is_visible():
        sign_in(page, page.context.user)                                    # set by as_case_user
        page.goto(f"{BASE}/cases/{case['case_id']}")
    expect(page.get_by_role("heading", name="Customer price against ours")).to_be_visible()


@pytest.fixture
def as_case_user(as_user):
    def go(user: str) -> Page:
        page = as_user(user)
        page.context.user = user
        return page
    return go


def reload(page: Page) -> None:
    """Reload keeps nothing in memory; the tab's sign-in survives a reload."""
    page.reload()
    expect(page.get_by_role("heading", name="Customer price against ours")).to_be_visible()


def step(page: Page, name: str):
    return page.locator("ol.steps > li", has=page.get_by_role("heading", name=name))


def analyse(page: Page) -> None:
    """Analyse the case and, when the analysis asks a question this person may answer (two explanations fit,
    low confidence), answer it as a reviewer would, so the case is ready for review. A question for another
    role skips the test: the case cannot go further as this person."""
    page.get_by_role("button", name="Analyse this case").click()
    expect(page.get_by_role("heading", name="Why the prices differ")).to_be_visible(timeout=60_000)
    toast(page, re.compile("Analysis finished|has a question for you"))
    question = step(page, "Answer questions").locator(".notice.wait")
    if question.count():
        if question.get_by_role("button").count() == 0:
            pytest.skip("the analysis asked a question for another role")
        question.get_by_label("Note (optional)").fill("Checked by the UI test")
        question.get_by_role("button").first.click()
        toast(page, "Answer saved.")
    expect(page.get_by_role("button", name="Approve conclusion")).to_be_enabled()


# ---------------------------------------------------------------- case list
def test_search_filters_sorts_and_pages_the_case_list(as_user, fresh_case):
    case = fresh_case(max_usd=5000)
    page = as_user("riley")
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Cases").click()
    rows = page.locator("tbody tr")
    expect(rows).to_have_count(25)                                          # 25 per page
    pager = page.get_by_role("button", name="Next")
    pager.click()
    expect(page.get_by_role("button", name="Previous")).to_be_enabled()
    page.get_by_role("button", name="Previous").click()
    expect(page.get_by_role("button", name="Previous")).to_be_disabled()

    sort = page.get_by_role("button", name=re.compile("^At stake"))
    sort.click()
    expect(page.locator("th[aria-sort=descending]")).to_have_count(1)
    sort.click()
    expect(page.locator("th[aria-sort=ascending]")).to_have_count(1)
    amounts = [float(re.sub(r"[^0-9.]", "", t) or 0) for t in rows.locator("td.num").all_inner_texts()]
    assert amounts == sorted(amounts)

    page.get_by_role("searchbox", name="Search by PO or customer").fill(case["po_number"])
    expect(rows.filter(has_text=case["case_ref"])).to_have_count(1)
    page.get_by_label("Status").select_option("NEW")
    page.get_by_label("Stage").select_option(index=0)
    expect(rows.filter(has_text=case["case_ref"])).to_have_count(1)
    rows.filter(has_text=case["case_ref"]).locator("td").nth(1).click()    # the whole row opens the case
    expect(page).to_have_url(re.compile(case["case_id"]))

    page.go_back()
    page.get_by_role("searchbox", name="Search by PO or customer").fill("no such order zzz")
    expect(page.get_by_text("No cases match these filters.")).to_be_visible()


# ----------------------------------------------------------- case, happy path
def test_analyse_approve_draft_edit_and_send(as_case_user, fresh_case):
    case = fresh_case(max_usd=900)
    page = as_case_user("riley")
    open_case(page, case)
    expect(page.get_by_role("button", name="Approve conclusion")).to_be_disabled()     # nothing to approve yet
    expect(page.get_by_role("button", name="Draft the email")).to_be_disabled()

    analyse(page)
    reload(page)
    expect(step(page, "Analyse")).to_contain_text("Done")

    page.get_by_role("button", name="Approve conclusion").click()
    toast(page, "Conclusion approved.")
    reload(page)
    expect(step(page, "Approve the conclusion")).to_contain_text("Approved.")

    page.get_by_label("What the customer should hear").fill(
        "Our price applies on your order date. Offer them a credit of $50.")
    page.get_by_role("button", name="Draft the email").click()
    toast(page, "Draft ready below.")
    expect(page.get_by_text("Left out of your note")).to_be_visible()        # the credit offer was not drafted
    expect(page.locator(".draft")).not_to_contain_text("credit")
    reload(page)
    expect(step(page, "Choose what to do")).to_contain_text("Contact the customer")
    expect(page.locator(".draft")).to_be_visible()

    page.get_by_role("button", name="Edit").click()
    page.get_by_label("Subject").fill("Your order: price check")
    page.get_by_role("button", name="Cancel").click()                      # cancel keeps the old version
    expect(page.locator(".draft")).to_be_visible()
    page.get_by_role("button", name="Edit").click()
    page.get_by_label("Subject").fill("Your order: price check")
    page.get_by_role("button", name="Save changes").click()
    toast(page, "Saved. The checks ran again on your version.")
    reload(page)
    expect(step(page, "Review and send the email")).to_contain_text("Your order: price check")

    page.get_by_role("button", name="Send email").click()
    toast(page, "Email sent.")
    reload(page)
    expect(step(page, "Review and send the email")).to_contain_text("Sent to the customer")
    expect(page.locator("ol.timeline")).to_contain_text("Email sent")


def test_record_a_decision_without_contacting_the_customer(as_case_user, fresh_case):
    case = fresh_case(max_usd=900)
    page = as_case_user("riley")
    open_case(page, case)
    analyse(page)
    page.get_by_label("Decision").select_option("NO_ACTION")
    expect(page.get_by_label("What the customer should hear")).to_have_count(0)
    page.get_by_label("Why (optional)").fill("Customer already agreed on the phone")
    page.get_by_role("button", name="Record decision").click()
    toast(page, "Decision recorded.")
    reload(page)
    expect(step(page, "Choose what to do")).to_contain_text("Customer already agreed on the phone")
    expect(page.get_by_role("button", name="Record decision")).to_have_count(0)
    expect(page.get_by_role("button", name="Approve conclusion")).to_have_count(0)    # the case is closed
    expect(step(page, "Approve the conclusion")).to_contain_text("Not needed: the case is closed.")


# ------------------------------------------------------- questions and limits
def test_high_amount_question_is_answered_by_a_pricing_manager_only(as_case_user, fresh_case):
    case = fresh_case(min_usd=1200, max_usd=4000)
    rep = as_case_user("riley")
    open_case(rep, case)
    rep.get_by_role("button", name="Analyse this case").click()
    toast(rep, "The analysis has a question for you.")
    expect(step(rep, "Answer questions")).to_contain_text("A pricing manager answers this one.")
    expect(rep.get_by_role("button", name="Approve conclusion")).to_be_disabled()      # open question first

    mgr = as_case_user("pat")
    mgr.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Needs your input")).click()
    mgr.locator("tbody tr", has_text=case["case_ref"]).get_by_role("link").click()
    expect(mgr.get_by_role("heading", name="Customer price against ours")).to_be_visible()
    mgr.get_by_label("Note (optional)").fill("Checked against the July sheet")
    mgr.get_by_role("button", name="Confirm").click()
    toast(mgr, "Answer saved.")
    reload(mgr)
    expect(step(mgr, "Answer questions")).to_contain_text("Answered “Confirm”")
    expect(mgr.get_by_role("button", name="Approve conclusion")).to_be_enabled()


def test_over_the_reps_limit_the_approval_is_refused_with_a_reason(as_case_user, fresh_case):
    case = fresh_case(max_usd=900, amount=7000)                            # sales rep limit is $5,000
    rep = as_case_user("riley")
    open_case(rep, case)
    analyse(rep)
    rep.get_by_role("button", name="Approve conclusion").click()
    expect(rep.locator("main").get_by_role("alert")).to_contain_text(re.compile("limit|5000|5,000", re.I))
    reload(rep)
    expect(step(rep, "Approve the conclusion")).not_to_contain_text("Approved.")

    mgr = as_case_user("pat")                                              # a pricing manager has no limit
    open_case(mgr, case)
    mgr.get_by_role("button", name="Approve conclusion").click()
    toast(mgr, "Conclusion approved.")


def test_over_ten_thousand_two_different_people_must_approve(as_case_user, fresh_case):
    case = fresh_case(max_usd=900, amount=10_500)
    first = as_case_user("pat")
    open_case(first, case)
    analyse(first)
    first.get_by_role("button", name="Approve conclusion").click()
    toast(first, "A second approver must also approve.")
    first.locator(".toast-close").first.click()
    first.get_by_role("button", name="Approve conclusion").click()        # the same person again: still waiting
    toast(first, "A second approver must also approve.")
    reload(first)
    expect(step(first, "Approve the conclusion")).not_to_contain_text("Approved.")

    second = as_case_user("morgan")
    open_case(second, case)
    second.get_by_role("button", name="Approve conclusion").click()
    toast(second, "Conclusion approved.")
    reload(second)
    expect(step(second, "Approve the conclusion")).to_contain_text("Approved.")


def test_toasts_can_be_dismissed(as_case_user, fresh_case):
    case = fresh_case(max_usd=900)
    page = as_case_user("riley")
    open_case(page, case)
    page.get_by_role("button", name="Analyse this case").click()
    shown = page.locator(".toast").first
    expect(shown).to_be_visible(timeout=60_000)
    shown.get_by_role("button", name="Dismiss").click()
    expect(page.locator(".toast")).to_have_count(0)
