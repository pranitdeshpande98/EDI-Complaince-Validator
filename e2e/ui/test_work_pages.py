"""Before billing, Files to decide, What we learned, People and access, Access review."""
import re

import pytest
from playwright.sync_api import Page, expect
from ui_helpers import toast, unique

pytestmark = pytest.mark.ui


def go(page: Page, link: str) -> None:
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile(f"^{link}")).click()
    expect(page.locator(".skeleton")).to_have_count(0)


# ------------------------------------------------------------- before billing
def test_invoice_as_is_needs_a_reason_and_removes_the_order(as_user):
    page = as_user("alex")
    go(page, "Before billing")
    expect(page.locator(".deadline")).to_contain_text("next billing run")
    sort = page.get_by_role("button", name=re.compile("^At risk"))
    sort.click()
    sort.click()                                                           # smallest first: under every limit
    expect(page.locator("th[aria-sort=ascending]")).to_have_count(1)
    row = page.locator("tbody tr").filter(has=page.get_by_role("button", name="Invoice as is")).first
    ref = row.locator("td").first.inner_text().strip()
    row.get_by_role("button", name="Invoice as is").click()
    form = page.locator(".inline-decision")
    save = form.get_by_role("button", name="Invoice as is")
    expect(save).to_be_disabled()
    expect(form).to_contain_text("Say why to continue.")
    form.get_by_role("button", name="Cancel").click()
    expect(form).to_have_count(0)

    row = page.locator("tbody tr", has_text=ref)
    row.get_by_role("button", name="Invoice as is").click()
    page.get_by_label(f"Why invoice {ref} as SAP has it?").fill("Customer confirmed the new price by phone")
    page.locator(".inline-decision").get_by_role("button", name="Invoice as is").click()
    toast(page, f"{ref} will be invoiced as SAP has it.")
    page.reload()
    expect(page.locator(".deadline")).to_be_visible()
    expect(page.locator("tbody tr", has_text=ref)).to_have_count(0)


def test_sales_reps_see_billing_but_cannot_clear_invoices(as_user):
    page = as_user("riley")
    go(page, "Before billing")
    expect(page.locator("tbody tr").first).to_be_visible()
    expect(page.get_by_role("button", name="Invoice as is")).to_have_count(0)


# ------------------------------------------------------------ files to decide
@pytest.mark.parametrize("choice, needs_customer, message, after", [
    ("File it under a customer", True, "Filed under the customer", "Filed under a customer"),
    ("Try again", False, "routed again at the next load run", "Sent to be checked again"),
    ("Reject", False, "Kept out of processing", "Rejected"),
])
def test_file_decisions_need_a_note_and_are_stored(as_user, file_issue, choice, needs_customer, message, after):
    issue = file_issue()
    page = as_user("eddie")
    go(page, "Files to decide")
    panel = page.locator("section.panel", has_text=issue["file_name"])
    save = panel.get_by_role("button", name="Save decision")
    expect(save).to_be_disabled()
    expect(panel).to_contain_text("Choose what should happen to save.")
    panel.get_by_label(choice).check()
    if needs_customer:
        expect(panel).to_contain_text("Choose a customer to save.")
        panel.get_by_label("Customer", exact=True).select_option(issue["customers"][0]["customer_id"])
    expect(panel).to_contain_text("Add a note to save.")
    panel.get_by_label("Note for the record").fill("UI test decision")
    expect(save).to_be_enabled()
    save.click()
    toast(page, re.compile(message, re.I))
    page.get_by_label("Show").select_option("done")
    done = page.locator("section.panel", has_text=issue["file_name"])
    expect(done).to_contain_text(after)
    expect(done).to_contain_text("UI test decision")
    page.reload()
    page.get_by_label("Show").select_option("done")
    expect(page.locator("section.panel", has_text=issue["file_name"])).to_contain_text("UI test decision")


def test_waiting_for_a_resend_keeps_the_file_open_and_updates_the_count(as_user, file_issue):
    issue = file_issue()
    page = as_user("eddie")
    go(page, "Files to decide")
    link = page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile("^Files to decide"))
    before = int(re.sub(r"\D", "", link.inner_text()) or 0)
    panel = page.locator("section.panel", has_text=issue["file_name"])
    panel.get_by_label("Wait for a resend").check()
    panel.get_by_label("Note for the record").fill("Asked Cleo to resend")
    panel.get_by_role("button", name="Save decision").click()
    toast(page, "until the file is resent")
    expect(panel.get_by_text("Waiting for a resend").first).to_be_visible()
    expect(panel.get_by_label("Wait for a resend")).to_have_count(0)       # cannot wait twice
    expect(link).to_have_text(re.compile(f"Files to decide{before - 1 or ''}$"))


# ------------------------------------------------------------ what we learned
def test_suggest_approve_and_retire_a_fact(as_user):
    fact = unique("Sends promo items priced per each, not per case. UI test")
    rep = as_user("riley")
    go(rep, "What we learned")
    suggest = rep.get_by_role("button", name="Suggest")
    expect(suggest).to_be_disabled()
    rep.get_by_label("Customer").select_option(index=1)
    rep.get_by_label("Fact", exact=True).fill("too short")
    expect(suggest).to_be_disabled()
    rep.get_by_label("Fact", exact=True).fill(fact)
    suggest.click()
    toast(rep, "Suggested.")
    item = rep.locator(".panel", has_text=fact)
    expect(item).to_be_visible()
    expect(item.get_by_role("button", name="Approve")).to_have_count(0)   # a sales rep cannot approve

    mgr = as_user("pat")
    go(mgr, "What we learned")
    mgr.locator(".panel", has_text=fact).get_by_role("button", name="Approve").click()
    toast(mgr, "Approved.")
    mgr.get_by_label("Show").select_option("ACTIVE")
    active = mgr.locator(".panel", has_text=fact)
    expect(active).to_contain_text("Approved by")
    active.get_by_role("button", name="Retire").click()
    toast(mgr, "Retired.")
    mgr.get_by_label("Show").select_option("RETIRED")
    expect(mgr.locator(".panel", has_text=fact)).to_be_visible()
    mgr.reload()
    go(mgr, "What we learned")
    mgr.get_by_label("Show").select_option("RETIRED")
    expect(mgr.locator(".panel", has_text=fact)).to_be_visible()


# ---------------------------------------------------------- people and access
def test_add_a_person_change_customers_and_turn_access_off_and_on(as_user):
    tag = unique("UI").split()[1]
    email, name = f"ui-{tag}@demo.example", f"UI Tester {tag}"
    page = as_user("ada")
    go(page, "People and access")
    add = page.locator("section.panel", has=page.get_by_role("heading", name="Add a person before their first sign-in"))
    button = add.get_by_role("button", name="Add person")
    expect(button).to_be_disabled()
    expect(add).to_contain_text("Add an e-mail address.")
    add.get_by_label("E-mail (as in Keycloak)").fill(email)
    add.get_by_label("Name").fill(name)
    add.locator(".pick-grid input[type=checkbox]").first.check()
    expect(add).to_contain_text("Add a note to save.")
    add.get_by_label("Note for the record").fill("New AR analyst, UI test")
    button.click()
    toast(page, f"{name} added.")
    person = page.locator("tbody tr", has_text=email)
    expect(person).to_contain_text("Not yet")

    person.get_by_role("button", name="Change").click()
    boxes = person.locator(".pick-grid input[type=checkbox]")
    boxes.nth(1).check()
    save = person.get_by_role("button", name="Save customers")
    expect(save).to_be_disabled()
    person.get_by_label("Note for the record").fill("Covers a second customer")
    save.click()
    toast(page, f"Customers updated for {name}.")
    page.reload()
    person = page.locator("tbody tr", has_text=email)
    expect(person.get_by_role("button", name="Change")).to_be_visible()
    assert person.locator("td").nth(2).inner_text().count(",") == 1         # two customers stored

    person.get_by_role("button", name="Turn off access").click()
    turn_off = person.get_by_role("button", name="Turn off", exact=True)
    expect(turn_off).to_be_disabled()
    person.get_by_label(f"Reason for {name}").fill("Test finished")
    turn_off.click()
    toast(page, "can no longer use this application")
    page.reload()
    person = page.locator("tbody tr", has_text=email)
    expect(person).to_contain_text("Off")
    person.get_by_role("button", name="Turn access back on").click()
    person.get_by_label(f"Reason for {name}").fill("Back for the next test")
    person.get_by_role("button", name="Turn on", exact=True).click()
    toast(page, "can use this application again")
    person.get_by_role("button", name="Turn off access").click()          # leave it off
    person.get_by_label(f"Reason for {name}").fill("UI test cleanup")
    person.get_by_role("button", name="Turn off", exact=True).click()
    toast(page, "can no longer use this application")


def test_admins_cannot_turn_off_their_own_access(as_user):
    page = as_user("ada")
    go(page, "People and access")
    me = page.locator("tbody tr", has_text="ada@demo.example")
    expect(me).to_contain_text("Your own access")
    expect(me.get_by_role("button", name="Turn off access")).to_have_count(0)


def test_sales_reps_get_every_customer_by_role(as_user):
    page = as_user("ada")
    go(page, "People and access")
    expect(page.locator("tbody tr", has_text="riley@demo.example")).to_contain_text("All customers")


def test_confirm_the_monthly_access_review(as_user):
    page = as_user("ada")
    go(page, "People and access")
    page.get_by_role("link", name="Access review").click()
    expect(page.get_by_role("heading", name=re.compile("to look at|Nothing unusual"))).to_be_visible()
    confirm = page.get_by_role("button", name="Confirm review")
    expect(confirm).to_be_disabled()
    note = unique("Checked roles and customers, UI test")
    page.get_by_label("Note for the record").fill(note)
    confirm.click()
    toast(page, "Confirmed with")
    expect(page.get_by_role("heading", name="Confirmed this month")).to_be_visible()
    page.reload()
    expect(page.locator(".history-list")).to_contain_text(note)
