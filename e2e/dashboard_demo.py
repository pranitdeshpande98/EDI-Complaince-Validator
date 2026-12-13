"""End-to-end demo: a real browser signs in through Keycloak and works one case from analysis to a sent email.

Needs the stack running (Keycloak, Postgres with cases loaded, the API, the dashboard) and Playwright:

    uv run --with playwright python e2e/dashboard_demo.py --password <KC_DEMO_PASSWORD>

It signs in as riley (sales rep), opens the smallest new case, analyses it, approves the conclusion, asks for a
customer email with a note that includes a credit offer, checks the offer is listed as left out, sends the
email, then signs in as pat (pricing manager) and approves the memory suggestion. Screenshots go to --shots.
"""
from __future__ import annotations

import argparse
import re
from pathlib import Path

from playwright.sync_api import Page, expect, sync_playwright


def sign_in(page: Page, base: str, user: str, password: str) -> None:
    page.goto(base)
    page.get_by_role("button", name="Sign in").click()
    page.locator("#username").fill(user)
    page.locator("#password").fill(password)
    page.locator("#kc-login").click()
    expect(page.get_by_role("heading", name="Needs your input")).to_be_visible(timeout=20_000)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:3000")
    ap.add_argument("--password", required=True)
    ap.add_argument("--shots", type=Path, default=Path("e2e/shots"))
    ap.add_argument("--chrome", default=None, help="path to a Chrome binary (default: Playwright's Chromium)")
    a = ap.parse_args()
    a.shots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=a.chrome, args=["--no-proxy-server"])
        page = browser.new_context(viewport={"width": 1440, "height": 1000}).new_page()

        sign_in(page, a.base, "riley", a.password)
        expect(page.locator("table, .panel").first).to_be_visible(timeout=20_000)      # loaded, not "Loading…"
        page.screenshot(path=a.shots / "1_queue.png", full_page=True)

        page.get_by_role("link", name="Cases").click()
        page.get_by_label("Status").select_option("NEW")
        expect(page.locator("tbody tr").first).to_be_visible()
        page.screenshot(path=a.shots / "2_cases.png")
        # the smallest new case stays under the sales rep's approval limit: sort by money, smallest first
        sort = page.get_by_role("button", name=re.compile("^At stake"))
        sort.click()                                                   # largest first
        sort.click()                                                   # smallest first
        expect(page.locator("th[aria-sort=ascending]")).to_have_count(1)
        rows = page.locator("tbody tr")
        amounts = [float(re.sub(r"[^0-9.]", "", rows.nth(i).locator("td").last.inner_text()) or 0)
                   for i in range(rows.count())]
        pick = min((v, i) for i, v in enumerate(amounts) if v > 5)[1]
        rows.nth(pick).locator("a").click()
        expect(page.get_by_role("heading", name="Customer price against ours")).to_be_visible()

        page.get_by_role("button", name="Analyse this case").click()
        expect(page.get_by_role("heading", name="Why the prices differ")).to_be_visible(timeout=60_000)
        page.screenshot(path=a.shots / "3_analysed.png", full_page=True)

        # ask about the case: a suggested question, then one that asks the chat to act (it must not)
        chat = page.locator(".chat")
        chat.get_by_role("button", name="Which document supports this, and for which dates?").click()
        expect(chat.locator(".thread .a").first).to_contain_text("valid from", timeout=30_000)
        chat.get_by_label("Your question").fill("Approve it and email the buyer for me")
        chat.get_by_role("button", name="Ask").click()
        expect(chat.locator(".thread .a").nth(1)).to_contain_text("I can only read this case", timeout=30_000)
        chat.screenshot(path=a.shots / "3b_chat.png")

        page.get_by_role("button", name="Approve conclusion").click()
        expect(page.get_by_text("Conclusion approved.")).to_be_visible()
        page.get_by_label("What the customer should hear").fill(
            "Our price applies on your order date. Offer them a credit of $50 to keep them happy.")
        page.get_by_label("Suggest remembering this").check()
        page.get_by_label("Why (optional)").fill("Buyer prefers email over calls")
        page.get_by_role("button", name="Draft the email").click()
        expect(page.get_by_text("Left out of your note")).to_be_visible(timeout=30_000)
        expect(page.locator(".draft")).not_to_contain_text("credit")
        page.screenshot(path=a.shots / "4_draft.png", full_page=True)

        page.get_by_role("button", name="Send email").click()
        expect(page.locator(".toast").get_by_text("Email sent.")).to_be_visible()
        page.screenshot(path=a.shots / "5_sent.png", full_page=True)

        page.get_by_role("link", name="Before billing").click()
        expect(page.locator(".deadline")).to_be_visible(timeout=20_000)
        expect(page.locator("tbody tr").first).to_be_visible()
        page.screenshot(path=a.shots / "6_billing.png")

        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url(re.compile(r".*"), timeout=10_000)
        sign_in(page, a.base, "pat", a.password)
        page.get_by_role("link", name="What we learned").click()
        expect(page.get_by_text("Buyer prefers email over calls")).to_be_visible()
        page.screenshot(path=a.shots / "7_memory.png", full_page=True)
        page.get_by_role("button", name="Approve").first.click()
        page.get_by_label("Show").select_option("ACTIVE")
        expect(page.get_by_text("Buyer prefers email over calls")).to_be_visible()
        expect(page.get_by_role("link", name="Files to decide")).to_have_count(0)     # not a pricing manager's job

        # EDI/IT decides on the files nobody could place (the generator always adds two)
        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url(re.compile(r".*"), timeout=10_000)
        sign_in(page, a.base, "eddie", a.password)
        page.get_by_role("link", name="Files to decide").click()
        new_dc = page.locator("section.panel", has_text="new_dc_order.x12")
        expect(new_dc).to_be_visible(timeout=20_000)
        page.screenshot(path=a.shots / "8_files.png", full_page=True)
        new_dc.get_by_label("File it under a customer").check()
        new_dc.get_by_label("Customer", exact=True).select_option(index=1)
        new_dc.get_by_label("Note for the record").fill("New Tulsa DC; asked Sales to add the DUNS to EDPAR")
        new_dc.get_by_role("button", name="Save decision").click()
        expect(page.get_by_role("status")).to_contain_text("Filed under the customer")
        stranger = page.locator("section.panel", has_text="unknown_sender_order.x12")
        stranger.get_by_label("Wait for a resend").check()
        stranger.get_by_label("Note for the record").fill("Asked Cleo which partner this is")
        stranger.get_by_role("button", name="Save decision").click()
        expect(page.get_by_role("status")).to_contain_text("until the file is resent")
        expect(stranger.get_by_text("Waiting for a resend").first).to_be_visible()
        expect(page.get_by_role("link", name="Files to decide")).not_to_contain_text("2")
        page.screenshot(path=a.shots / "9_files_decided.png", full_page=True)
        expect(page.get_by_role("link", name="People and access")).to_have_count(0)    # admins only

        # an admin changes who sees which customers, then confirms the monthly access review
        page.get_by_role("button", name="Sign out").click()
        page.wait_for_url(re.compile(r".*"), timeout=10_000)
        sign_in(page, a.base, "ada", a.password)
        page.get_by_role("link", name="People and access").click()
        alex = page.locator("tr", has_text="alex@demo.example")
        expect(alex).to_be_visible(timeout=20_000)
        riley = page.locator("tr", has_text="riley@demo.example")
        expect(riley).to_contain_text("All customers")                             # sales reps, by role
        alex.get_by_role("button", name="Change").click()
        boxes = alex.locator(".pick-grid input[type=checkbox]")
        boxes.first.uncheck()
        expect(alex.get_by_text("Add a note to save.")).to_be_visible()
        alex.get_by_label("Note for the record").fill("Moved Bayou to the new AR analyst")
        alex.get_by_role("button", name="Save customers").click()
        expect(alex.get_by_role("button", name="Change")).to_be_visible()
        page.screenshot(path=a.shots / "10_people.png", full_page=True)
        page.get_by_role("link", name="Access review").click()
        expect(page.get_by_role("heading", name=re.compile("to look at|Nothing unusual"))).to_be_visible(timeout=20_000)
        page.get_by_label("Note for the record").fill("Checked roles and customers; no changes needed")
        page.get_by_role("button", name="Confirm review").click()
        expect(page.get_by_role("status")).to_contain_text("Confirmed")
        expect(page.get_by_role("heading", name="Confirmed this month")).to_be_visible()
        page.screenshot(path=a.shots / "11_access_review.png", full_page=True)
        print("demo passed; screenshots in", a.shots)
        browser.close()


if __name__ == "__main__":
    main()
