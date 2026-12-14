"""Shared settings and helpers for the browser tests (fixtures are in conftest.py)."""
from __future__ import annotations

import os
import uuid
from pathlib import Path

from dotenv import load_dotenv
from playwright.sync_api import Page, expect

# the same .env as the rest of the project: KC_DEMO_PASSWORD, DATABASE_URL, DATA_DIR
load_dotenv(Path(__file__).resolve().parents[2] / ".env")
PASSWORD = os.environ.get("UI_PASSWORD") or os.environ.get("KC_DEMO_PASSWORD")
BASE = os.environ.get("UI_BASE_URL", "http://localhost:3000").rstrip("/")
ARTIFACTS = Path(__file__).parent / "artifacts"
USERS = {"riley": "SALES_REP", "pat": "PRICING_MGR", "morgan": "PRICING_MGR", "alex": "AR_ANALYST",
         "eddie": "EDI_IT", "ada": "ADMIN"}


def sign_in(page: Page, user: str, password: str | None = None) -> None:
    page.goto(BASE)
    page.get_by_role("button", name="Sign in with your company account").click()
    page.locator("#username").fill(user)
    page.locator("#password").fill(password or PASSWORD)
    page.locator("#kc-login").click()
    if password is None:
        expect(page.locator("main#main")).to_be_visible()             # the menu is hidden on phones



def unique(prefix: str) -> str:
    return f"{prefix} {uuid.uuid4().hex[:6]}"


def toast(page: Page, text) -> None:
    """A confirmation toast with this text (str or compiled regex). Up to three show at once."""
    expect(page.locator(".toast").filter(has_text=text).first).to_be_visible()
