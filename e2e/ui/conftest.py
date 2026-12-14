"""Browser tests for the dashboard: every button and form, against the real stack.

They need Keycloak, Postgres with cases loaded, the API (free `baseline` agent) and the dashboard running, then:

    uv run --group ui pytest e2e/ui            # or: make test-ui

Settings (environment):
    UI_PASSWORD       demo users' Keycloak password (default: KC_DEMO_PASSWORD from .env); skipped without it
    UI_BASE_URL       dashboard, default http://localhost:3000
    UI_DATABASE_URL   Postgres as an owner, for test data set-up only (default: DATABASE_URL)
    UI_DATA_DIR       the API's data folder, for file tests (default: DATA_DIR, else data/)
    UI_CHROME         a Chrome binary to use instead of Playwright's Chromium (optional)
    UI_HEADED=1       watch the browser

Each test makes its own data (a fresh case, a new file issue, a new person), so tests run in any order and
can be rerun without resetting the database. A failing test leaves a screenshot and a Playwright trace in
e2e/ui/artifacts/ (open the trace with `uv run --group ui playwright show-trace <file>`).
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright
from ui_helpers import ARTIFACTS, PASSWORD, sign_in


def pytest_collection_modifyitems(config, items):
    if not PASSWORD:
        skip = pytest.mark.skip(reason="set UI_PASSWORD (the demo users' Keycloak password) to run the browser tests")
        for item in items:
            item.add_marker(skip)


expect.set_options(timeout=20_000)


# ------------------------------------------------------------------ browser
@pytest.fixture(scope="session")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=os.environ.get("UI_CHROME") or None,
                              headless=os.environ.get("UI_HEADED") != "1", args=["--no-proxy-server"])
        yield b
        b.close()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if rep.when == "call":
        item.failed_call = rep.failed


@pytest.fixture
def new_page(browser, request):
    """A fresh browser context per call (one per person in a test); traces kept for failed tests."""
    made = []

    def make(width: int = 1440, height: int = 1000) -> Page:
        ctx = browser.new_context(viewport={"width": width, "height": height})
        ctx.tracing.start(screenshots=True, snapshots=True)
        made.append(ctx)
        return ctx.new_page()

    yield make
    failed = getattr(request.node, "failed_call", False)
    for i, ctx in enumerate(made):
        if failed:
            ARTIFACTS.mkdir(exist_ok=True)
            name = re.sub(r"[^\w.-]", "_", request.node.name)[:80]
            for p in ctx.pages:
                p.screenshot(path=ARTIFACTS / f"{name}_{i}.png", full_page=True)
            ctx.tracing.stop(path=ARTIFACTS / f"{name}_{i}.zip")
        else:
            ctx.tracing.stop()
        ctx.close()


@pytest.fixture
def as_user(new_page):
    """as_user("riley") -> a page signed in as that demo user (desktop size unless given)."""
    def go(user: str, width: int = 1440, height: int = 1000) -> Page:
        page = new_page(width, height)
        sign_in(page, user)
        return page
    return go


# ---------------------------------------------------------------- test data
@pytest.fixture(scope="session")
def db():
    import psycopg
    url = os.environ.get("UI_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("set UI_DATABASE_URL (Postgres as an owner) for test data set-up")
    conn = psycopg.connect(url.replace("postgresql+psycopg://", "postgresql://"), autocommit=True)
    yield conn
    conn.close()


@pytest.fixture
def fresh_case(db):
    """fresh_case(max_usd=..., min_usd=..., case_type=..., amount=...) -> a NEW case nobody has analysed.

    Taken with SKIP LOCKED-style claiming (status stays NEW until the browser acts). `amount` sets the case's
    amount at stake for limit tests (test data only)."""
    taken: list[str] = []
    restore: list[tuple[str, object]] = []

    def pick(max_usd: float = 900, min_usd: float = 5, case_type: str | None = None,
             amount: float | None = None) -> dict:
        row = db.execute(
            "SELECT c.case_id::text, c.case_ref, c.po_number, c.customer_id, c.amount_at_stake "
            "FROM cases.cases c WHERE c.status = 'NEW' AND c.amount_at_stake BETWEEN %s AND %s "
            "AND (%s::text IS NULL OR c.case_type = %s) AND NOT (c.case_id::text = ANY(%s)) "
            "AND NOT EXISTS (SELECT 1 FROM cases.diagnoses d WHERE d.case_id = c.case_id) "
            "AND NOT EXISTS (SELECT 1 FROM cases.decisions x WHERE x.case_id = c.case_id) "
            "ORDER BY random() LIMIT 1",
            (min_usd, max_usd, case_type, case_type, taken)).fetchone()
        if row is None:
            pytest.skip(f"no unused NEW case between ${min_usd} and ${max_usd}: reload the demo data")
        case = dict(zip(["case_id", "case_ref", "po_number", "customer_id", "amount"], row, strict=True))
        if amount is not None:
            restore.append((case["case_id"], case["amount"]))
            db.execute("UPDATE cases.cases SET amount_at_stake = %s WHERE case_id = %s", (amount, case["case_id"]))
            case["amount"] = amount
        taken.append(case["case_id"])
        return case
    yield pick
    for case_id, amount in restore:                    # put test amounts back so other tests see real data
        db.execute("UPDATE cases.cases SET amount_at_stake = %s WHERE case_id = %s", (amount, case_id))


@pytest.fixture
def file_issue(db):
    """A new EDI file nobody can place, raised the real way: written to landing/, quarantined by the router and
    copied into ops.file_issues, so a decision in the browser is carried out on a real file.

    Needs UI_DATA_DIR (the API's DATA_DIR). Each file gets its own unknown bill-to DUNS."""
    from edi_price.config.models import load_partner_configs
    from edi_price.ingest.router import Router
    from edi_price.ingest.sap_exports import MasterData
    from edi_price.paths import Layout, project_root
    from edi_price.store.db import connect
    from edi_price.store.file_issues import sync

    root = Path(os.environ.get("UI_DATA_DIR") or os.environ.get("DATA_DIR") or project_root() / "data")
    if not root.is_absolute():
        root = project_root() / root
    lay = Layout(root).check()
    router = Router(lay, load_partner_configs(project_root() / "config" / "partners"), MasterData(lay.sap_exports))
    url = os.environ.get("UI_DATABASE_URL") or os.environ["DATABASE_URL"]
    tags: list[str] = []

    def make() -> dict:
        source = next(iter(sorted(lay.customers.glob("*/edi/**/*.x12"))), None)
        if source is None:
            pytest.skip("no routed EDI files in the data folder")
        text = source.read_text(encoding="ascii")
        el, term = text[3], text[105]
        bill_to = next(seg.split(el)[4] for seg in text.split(term) if seg.strip().startswith(f"N1{el}BT"))
        tag = uuid.uuid4().hex[:8]
        duns = f"09{int(tag, 16) % 10**8:08d}"
        name = f"ui_test_{tag}.x12"
        (lay.landing / name).write_text(text.replace(bill_to, duns), encoding="ascii")
        router.route_landing()
        issue = next((i for i in router.open_issues() if i.file_name == name), None)
        assert issue is not None, f"the router placed {name}; expected it in quarantine"
        with connect(url) as conn:
            sync(conn, router)
        tags.append(tag)
        return {"issue_id": issue.issue_id, "file_name": name, "customers": issue.candidates or [], "bill_to": duns}

    yield make
    for tag in tags:                                   # leave the demo data as it was
        for f in root.rglob(f"*{tag}*"):         # the file wherever the decision moved it
            f.unlink()
        for f in lay.quarantine.rglob("*.json"):        # issue records are named by issue id, not file name
            if f"ui_test_{tag}" in f.read_text(encoding="utf-8"):
                f.unlink()
        db.execute("DELETE FROM ops.file_issues WHERE file_name = %s", (f"ui_test_{tag}.x12",))
    if tags and router.assign_path.exists():            # "file it under a customer" is recorded here too
        kept = {k: v for k, v in router.assignments().items() if not any(t in k for t in tags)}
        router.assign_path.write_text(json.dumps(kept, indent=2), encoding="utf-8")
