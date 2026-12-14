"""Sign-in, sign-out, the menu per role, phone layout, accessibility basics and API failures."""
import re

import pytest
from playwright.sync_api import expect
from ui_helpers import BASE, sign_in

pytestmark = pytest.mark.ui


def test_sign_in_page_explains_the_tool_and_signs_in(new_page):
    page = new_page()
    page.goto(BASE)
    expect(page.get_by_role("heading", level=1)).to_contain_text("checked against ours")
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
    sign_in(page, "riley")
    expect(page.get_by_role("heading", name="Needs your input")).to_be_visible()
    expect(page.get_by_role("navigation", name="Main")).to_contain_text("Sales rep")


def test_wrong_password_stays_on_keycloak(new_page):
    page = new_page()
    sign_in(page, "riley", password="not-the-password")
    expect(page.locator("#input-error, .kc-feedback-text, [id*=error]").first).to_be_visible()
    expect(page.locator("#kc-login")).to_be_visible()                      # still on the sign-in form


def test_sign_out_returns_to_the_sign_in_page(as_user):
    page = as_user("riley")
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("button", name="Sign in with your company account")).to_be_visible()
    page.goto(f"{BASE}/cases")                                             # a deep link needs signing in again
    expect(page.get_by_role("button", name="Sign in with your company account")).to_be_visible()


def test_a_broken_callback_offers_to_try_again(new_page):
    page = new_page()
    page.goto(f"{BASE}/callback?state=nothing&code=bad")
    expect(page.get_by_role("heading", name="Sign-in did not finish")).to_be_visible()
    page.get_by_role("link", name="Try again").click()
    expect(page.get_by_role("button", name="Sign in with your company account")).to_be_visible()


MENU = {
    "riley": ({"Needs your input", "Cases", "Before billing", "What we learned"}, {"Files to decide", "People and access"}),
    "pat": ({"Cases", "What we learned"}, {"Files to decide", "People and access"}),
    "alex": ({"Cases", "Before billing"}, {"Files to decide", "People and access"}),
    "eddie": ({"Files to decide"}, {"People and access"}),
    "ada": ({"Files to decide", "People and access"}, set()),
}


@pytest.mark.parametrize("user", MENU)
def test_menu_shows_what_the_role_may_use(as_user, user):
    page = as_user(user)
    nav = page.get_by_role("navigation", name="Main")
    shown, hidden = MENU[user]
    for name in shown:
        expect(nav.get_by_role("link", name=re.compile(f"^{name}"))).to_be_visible()
    for name in hidden:
        expect(nav.get_by_role("link", name=re.compile(f"^{name}"))).to_have_count(0)


@pytest.mark.parametrize("path, text", [("/files", "Files are handled by EDI/IT and admins."),
                                        ("/admin", "People and access is for admins."),
                                        ("/admin/review", "The access review is for admins.")])
def test_pages_for_other_roles_say_so_instead_of_showing_data(as_user, path, text):
    page = as_user("riley")
    page.goto(f"{BASE}{path}")
    sign_in_again = page.get_by_role("button", name="Sign in with your company account")
    if sign_in_again.is_visible():                                         # tab storage is per page load
        sign_in(page, "riley")
        page.goto(f"{BASE}{path}")
    expect(page.get_by_text(text)).to_be_visible()


def test_every_page_has_one_heading_and_labelled_controls(as_user):
    page = as_user("ada")
    for name in ["Needs your input", "Cases", "Before billing", "What we learned", "Files to decide",
                 "People and access"]:
        page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile(f"^{name}")).click()
        expect(page.get_by_role("heading", level=1)).to_have_count(1)
        expect(page.locator(".skeleton")).to_have_count(0)
        unlabelled = page.evaluate("""() => [...document.querySelectorAll('main input, main select, main textarea')]
            .filter(e => e.type !== 'hidden' && !e.labels?.length && !e.getAttribute('aria-label')
                         && !e.closest('label')).map(e => e.outerHTML.slice(0, 80))""")
        assert unlabelled == [], f"{name}: controls without a label: {unlabelled}"


def test_skip_link_moves_focus_to_the_content(as_user):
    page = as_user("riley")
    page.keyboard.press("Tab")
    skip = page.get_by_role("link", name="Skip to content")
    expect(skip).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("main#main")).to_be_focused()


def test_phone_menu_opens_closes_and_tables_become_cards(as_user):
    page = as_user("riley", width=390, height=844)
    menu = page.get_by_role("button", name=re.compile("^Menu"))
    nav = page.locator("nav#nav")
    expect(nav).not_to_be_in_viewport()
    expect(page.get_by_role("navigation", name="Main")).to_have_count(0)  # closed: hidden from screen readers too
    menu.click()
    expect(page.get_by_role("button", name="Close")).to_have_attribute("aria-expanded", "true")
    expect(page.get_by_role("navigation", name="Main")).to_be_in_viewport()
    page.keyboard.press("Escape")
    expect(page.get_by_role("button", name=re.compile("^Menu"))).to_have_attribute("aria-expanded", "false")
    menu.click()
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Cases").click()
    expect(page.get_by_role("heading", name="Cases")).to_be_visible()
    expect(nav).not_to_be_in_viewport()                                    # following a link closes it
    first = page.locator("tbody tr").first
    expect(first).to_be_visible()
    assert page.locator("thead").evaluate("e => getComputedStyle(e).display") == "none" or \
        page.locator("thead").evaluate("e => e.getBoundingClientRect().height") <= 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "page scrolls sideways"


def test_an_api_failure_shows_a_message_not_a_blank_page(as_user):
    page = as_user("riley")
    page.route(re.compile(r".*/api/cases\?.*"), lambda route: route.fulfill(
        status=500, content_type="application/json", body='{"detail": "database is not reachable"}'))
    page.get_by_role("navigation", name="Main").get_by_role("link", name="Cases").click()
    expect(page.locator("main").get_by_role("alert")).to_contain_text("database is not reachable")
    expect(page.get_by_role("heading", name="Cases")).to_be_visible()
