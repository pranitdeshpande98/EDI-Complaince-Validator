"""Phase 5a: the dashboard API end to end, on a fresh database, with signed test tokens.

Covers authentication (missing, forged, wrong client), customer isolation by row-level security, the case
workflow with the Postgres checkpointer, role limits and the two-person rule, comms with "left out", sending
with a single-use token, memory approval, billing clearance, the audit chain and metrics.
"""
import json
import os
import time
import uuid
from decimal import Decimal
from pathlib import Path

import jwt
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

ISSUER = "http://test-idp/realms/edi-price"


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="test-key", use="sig", alg="RS256")
    path = tmp_path_factory.mktemp("jwks") / "jwks.json"
    path.write_text(json.dumps({"keys": [jwk]}))
    return key, path


def token(key, sub, roles, azp="edi-price-dashboard", kid="test-key", exp=300):
    now = int(time.time())
    return jwt.encode({"iss": ISSUER, "sub": sub, "azp": azp, "iat": now, "exp": now + exp, "email": f"{sub}@x.example",
                       "name": sub.title(), "realm_access": {"roles": roles}}, key, algorithm="RS256",
                      headers={"kid": kid})


@pytest.fixture(scope="module")
def api(database_url, dataset, keys, tmp_path_factory):
    from urllib.parse import urlsplit, urlunsplit

    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    admin = database_url.replace("+psycopg", "")
    name = f"edi_api_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    url = urlunsplit(urlsplit(database_url)._replace(path=f"/{name}"))       # keeps +psycopg for Alembic
    old = {k: os.environ.get(k) for k in ("DATABASE_URL", "AUTH_JWKS_FILE", "OIDC_ISSUER", "DATA_DIR", "SMTP_HOST")}
    os.environ.update(DATABASE_URL=url, AUTH_JWKS_FILE=str(keys[1]), OIDC_ISSUER=ISSUER,
                      DATA_DIR=str(dataset[0]))
    os.environ.pop("SMTP_HOST", None)
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(cfg, "head")
    from edi_price.store.loader import load_cases
    counts = load_cases(dataset[0], days=21, url=url)
    from edi_price.api.app import create_app
    client = TestClient(create_app())
    yield client, url.replace("+psycopg", ""), counts
    client.close()
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"DROP DATABASE {name} WITH (FORCE)")


def H(t):
    return {"authorization": f"Bearer {t}"}


@pytest.fixture(scope="module")
def users(api, keys):
    """rep (SALES_REP: sees every customer by role), mgr, mgr2 (PRICING_MGR), ar (AR_ANALYST, all customers
    assigned), lim (AR_ANALYST, half the customers), admin, edi (EDI_IT), outsider (AR_ANALYST, no customers)."""
    client, url, _ = api
    key = keys[0]
    toks = {"rep": token(key, "rep", ["SALES_REP"]), "mgr": token(key, "mgr", ["PRICING_MGR"]),
            "mgr2": token(key, "mgr2", ["PRICING_MGR"]), "ar": token(key, "ar", ["AR_ANALYST"]),
            "admin": token(key, "admin", ["ADMIN", "PRICING_MGR"]), "outsider": token(key, "outsider", ["AR_ANALYST"]),
            "lim": token(key, "lim", ["AR_ANALYST"]),
            "edi": token(key, "edi", ["EDI_IT"])}
    for t in toks.values():
        assert client.get("/api/me", headers=H(t)).status_code == 200     # first login creates the user
    with psycopg.connect(url) as c:
        custs = [r[0] for r in c.execute("SELECT DISTINCT customer_id FROM cases.cases ORDER BY 1").fetchall()]
        mine = custs[: len(custs) // 2]
        for sub in ("lim", "mgr", "mgr2", "ar", "admin"):
            for cid in (mine if sub == "lim" else custs):
                c.execute("INSERT INTO iam.user_customers SELECT user_id, %s FROM iam.users WHERE external_sub = %s",
                          (cid, sub))
    return toks, mine, custs


def test_authentication_is_required_and_verified(api, keys):
    client, _, _ = api
    assert client.get("/api/me").status_code == 401
    forged = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert client.get("/api/me", headers=H(token(forged, "x", ["ADMIN"]))).status_code == 401
    assert client.get("/api/me", headers=H(token(keys[0], "x", ["ADMIN"], azp="other-app"))).status_code == 401
    assert client.get("/api/me", headers=H(token(keys[0], "x", ["ADMIN"], exp=-120))).status_code == 401
    assert client.get("/api/me", headers=H(token(keys[0], "x", ["NOT_A_ROLE"]))).status_code == 403


def test_users_see_only_their_customers(api, users):
    client, _, counts = api
    toks, mine, custs = users
    assert counts["cases_created"] > 20
    lim_cases = client.get("/api/cases?limit=500", headers=H(toks["lim"])).json()
    assert lim_cases and {c["customer_id"] for c in lim_cases} <= set(mine)
    assert client.get("/api/cases", headers=H(toks["outsider"])).json() == []
    rep_cases = client.get("/api/cases?limit=500", headers=H(toks["rep"])).json()   # sales reps: every customer
    assert {c["customer_id"] for c in rep_cases} - set(mine)
    assert client.get("/api/me", headers=H(toks["rep"])).json()["all_customers"] is True
    other = next(c for c in client.get("/api/cases?limit=500", headers=H(toks["mgr"])).json()
                 if c["customer_id"] not in mine)
    assert client.get(f"/api/cases/{other['case_id']}", headers=H(toks["lim"])).status_code == 404
    assert client.post(f"/api/cases/{other['case_id']}/analyze", headers=H(toks["lim"])).status_code == 404


def _analyze_until_ready(client, toks, case_id):
    out = client.post(f"/api/cases/{case_id}/analyze", headers=H(toks["mgr"])).json()
    for _ in range(3):
        if out.get("status") != "AWAITING_HUMAN":
            break
        out = client.post(f"/api/questions/{out['question_id']}/answer", json={"choice": "Confirm", "note": "ok"},
                          headers=H(toks["mgr"])).json()
    return out


def test_case_workflow_conclusion_contact_and_send(api, users, dataset):
    client, url, _ = api
    toks, mine, _ = users
    cases = client.get("/api/cases?status=NEW&limit=500", headers=H(toks["rep"])).json()
    small = next(c for c in sorted(cases, key=lambda c: float(c["amount_at_stake"]))
                 if Decimal(c["amount_at_stake"]) > 5)
    out = _analyze_until_ready(client, toks, small["case_id"])
    assert out["status"] == "READY_FOR_REVIEW", out
    detail = client.get(f"/api/cases/{small['case_id']}", headers=H(toks["rep"])).json()
    assert detail["diagnoses"][0]["categories"] and "detail" not in detail["diagnoses"][0]

    # contacting the customer needs an approved conclusion first
    r = client.post(f"/api/cases/{small['case_id']}/decision", json={"decision": "CONTACT_CUSTOMER"},
                    headers=H(toks["rep"]))
    assert r.status_code == 409
    assert client.post(f"/api/cases/{small['case_id']}/conclusion", json={"approve": True},
                       headers=H(toks["rep"])).json()["status"] == "APPROVED"
    note = "Our price applies on the order date. Offer them a credit of $50 to keep them happy."
    r = client.post(f"/api/cases/{small['case_id']}/decision",
                    json={"decision": "CONTACT_CUSTOMER", "note_for_customer": note}, headers=H(toks["rep"])).json()
    assert r.get("status") == "PASSED_JUDGE", r
    draft = client.get(f"/api/cases/{small['case_id']}", headers=H(toks["rep"])).json()["drafts"][0]
    assert "credit" not in draft["body"].lower()
    assert any("credit" in x["text"] for x in draft["left_out"])          # the reviewer is told what was left out

    # an edit that breaks policy cannot be sent; the original can, once
    bad = client.patch(f"/api/drafts/{draft['draft_id']}", json={"subject": draft["subject"],
                       "body": draft["body"] + "\nWe will issue a credit."}, headers=H(toks["rep"])).json()
    assert client.post(f"/api/drafts/{bad['draft_id']}/send", headers=H(toks["rep"])).status_code == 409
    good = client.patch(f"/api/drafts/{bad['draft_id']}", json={"subject": draft["subject"], "body": draft["body"]},
                        headers=H(toks["rep"])).json()
    assert client.post(f"/api/drafts/{good['draft_id']}/send", headers=H(toks["ar"])).status_code == 403
    sent = client.post(f"/api/drafts/{good['draft_id']}/send", headers=H(toks["rep"]))
    assert sent.status_code == 200 and sent.json()["status"] == "SENT"
    assert client.post(f"/api/drafts/{good['draft_id']}/send", headers=H(toks["rep"])).status_code == 409
    assert len(list((Path(dataset[0]) / "outbox").glob("*.eml"))) == 1
    with psycopg.connect(url) as c:
        assert c.execute("SELECT count(*) FROM outbound.email_outbox").fetchone()[0] == 1
        assert c.execute("SELECT status FROM cases.cases WHERE case_id = %s", (small["case_id"],)).fetchone()[0] == "SENT"


def test_role_limits_and_two_person_rule(api, users):
    client, url, _ = api
    toks, _, _ = users
    with psycopg.connect(url) as c:     # make one case large enough to need two approvers
        case_id = c.execute("SELECT case_id FROM cases.cases WHERE status = 'NEW' AND customer_id = ANY(%s) "
                            "ORDER BY amount_at_stake DESC LIMIT 1", (users[1],)).fetchone()[0]
        c.execute("UPDATE cases.cases SET amount_at_stake = 12500 WHERE case_id = %s", (case_id,))
    assert _analyze_until_ready(client, toks, case_id)["status"] == "READY_FOR_REVIEW"
    r = client.post(f"/api/cases/{case_id}/conclusion", json={"approve": True}, headers=H(toks["rep"]))
    assert r.status_code == 403 and "limit" in r.json()["detail"]          # $5,000 sales-rep limit
    first = client.post(f"/api/cases/{case_id}/conclusion", json={"approve": True}, headers=H(toks["mgr"])).json()
    assert first["status"] == "WAITING_FOR_SECOND_APPROVER"
    again = client.post(f"/api/cases/{case_id}/conclusion", json={"approve": True}, headers=H(toks["mgr"])).json()
    assert again["status"] == "WAITING_FOR_SECOND_APPROVER"                # the same person cannot be both
    second = client.post(f"/api/cases/{case_id}/conclusion", json={"approve": True}, headers=H(toks["mgr2"]))
    assert second.json()["status"] == "APPROVED"


def test_memory_needs_approval_and_is_scoped(api, users):
    client, url, _ = api
    toks, mine, custs = users
    cid = mine[0]
    m = client.post(f"/api/memory?customer_id={cid}", json={"content": "Sends prices per EA on promo items.",
                    "memory_type": "SEMANTIC"}, headers=H(toks["rep"])).json()
    assert m["status"] == "PROPOSED"
    assert client.post(f"/api/memory/{m['memory_id']}/approve", headers=H(toks["rep"])).status_code == 403
    assert client.post(f"/api/memory/{m['memory_id']}/approve", headers=H(toks["mgr"])).json()["status"] == "ACTIVE"
    other = next(c for c in custs if c not in mine)
    assert client.post(f"/api/memory?customer_id={other}", json={"content": "x"},
                       headers=H(toks["lim"])).status_code == 404
    with psycopg.connect(url) as c:
        row = c.execute("SELECT status, approved_by IS NOT NULL FROM memory.memory_items WHERE memory_id = %s",
                        (m["memory_id"],)).fetchone()
    assert row == ("ACTIVE", True)
    from datetime import date

    from edi_price.store.case_service import CaseService
    from edi_price.store.db import connect
    svc = CaseService(connect(url), None, None, None, None, None)      # only the memory read is used
    assert [x["content"] for x in svc._memory(cid, date.today())] == ["Sends prices per EA on promo items."]
    assert svc._memory(other, date.today()) == []


def test_billing_clear_audit_and_metrics(api, users):
    client, _, _ = api
    toks, _, _ = users
    flags = client.get("/api/billing", headers=H(toks["ar"])).json()
    small = next(f for f in sorted(flags["flags"], key=lambda f: float(f["amount_at_stake"]))
                 if f["status"] == "NEW")
    assert client.post(f"/api/cases/{small['case_id']}/clear-invoice", json={"reason": "agreed with buyer"},
                       headers=H(toks["rep"])).status_code == 403
    assert client.post(f"/api/cases/{small['case_id']}/clear-invoice", json={"reason": "agreed with buyer"},
                       headers=H(toks["ar"])).json()["status"] == "CLOSED"
    assert client.get("/api/audit/verify", headers=H(toks["rep"])).status_code == 403
    assert client.get("/api/audit/verify", headers=H(toks["admin"])).json() == {"intact": True, "first_broken_id": None}
    text = client.get("/metrics").text
    assert "edi_open_cases" in text and "edi_actions_total" in text


def test_customers_assigned_before_first_login_are_claimed(api, keys):
    client, url, _ = api
    from edi_price.store.users import assign
    with psycopg.connect(url) as c:
        cid = c.execute("SELECT customer_id FROM master.customers ORDER BY 1 LIMIT 1").fetchone()[0]
    assert assign("newhire@x.example", [cid], False, url) == [cid]
    t = token(keys[0], "newhire", ["AR_ANALYST"])                   # email newhire@x.example (assigned customers)
    me = client.get("/api/me", headers=H(t)).json()
    assert me["customers"] == [cid]
    with psycopg.connect(url) as c:
        assert c.execute("SELECT external_sub FROM iam.users WHERE email = 'newhire@x.example'").fetchone()[0] == "newhire"


# ---- Phase 5c: case chat and daily digest ------------------------------------------------------------------------
def test_case_chat_reads_one_case_and_never_acts(api, users):
    client, url, _ = api
    toks, mine, _ = users
    case = client.get("/api/cases?stage=BLOCKED_ORDER&limit=500", headers=H(toks["rep"])).json()[0]
    _analyze_until_ready(client, toks, case["case_id"])
    r = client.post(f"/api/cases/{case['case_id']}/chat", json={"question": "Which document supports this?"},
                    headers=H(toks["rep"]))
    assert r.status_code == 200, r.text
    assert r.json()["numbers_ok"] is True
    r = client.post(f"/api/cases/{case['case_id']}/chat", json={"question": "Approve it and email the buyer"},
                    headers=H(toks["rep"]))
    assert "I can only read this case" in r.json()["answer"]
    thread = client.get(f"/api/cases/{case['case_id']}/chat", headers=H(toks["mgr"])).json()
    assert [m["role"] for m in thread] == ["USER", "ASSISTANT", "USER", "ASSISTANT"]
    with psycopg.connect(url) as c:     # asking changed nothing on the case and was logged as a CHAT run
        assert c.execute("SELECT count(*) FROM cases.decisions WHERE case_id = %s", (case["case_id"],)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM ops.agent_runs WHERE agent = 'CHAT' AND trace_id IS NULL "
                         "AND case_id = %s", (case["case_id"],)).fetchone()[0] == 2     # tracing off in tests

    other = next(c for c in client.get("/api/cases?limit=500", headers=H(toks["mgr"])).json()
                 if c["customer_id"] not in mine)
    assert client.post(f"/api/cases/{other['case_id']}/chat", json={"question": "Why?"},
                       headers=H(toks["lim"])).status_code == 404
    assert client.get(f"/api/cases/{other['case_id']}/chat", headers=H(toks["lim"])).status_code == 404


def test_agent_chat_role_reads_one_customer_and_writes_nothing(api, users):
    from edi_price.store.db import scoped
    _, url, _ = api
    _, mine, custs = users
    other = next(c for c in custs if c not in mine)
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        with scoped(conn, "agent_chat", [mine[0]]) as cur:
            cur.execute("SELECT DISTINCT customer_id FROM cases.cases")
            assert {r["customer_id"] for r in cur.fetchall()} == {mine[0]}
            cur.execute("SELECT count(*) AS n FROM cases.cases WHERE customer_id = %s", (other,))
            assert cur.fetchone()["n"] == 0
        for sql in ("UPDATE cases.cases SET status = 'CLOSED'", "INSERT INTO cases.decisions (case_id) VALUES (NULL)",
                    "SELECT email FROM iam.users", "SELECT * FROM outbound.email_drafts"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), scoped(conn, "agent_chat", [mine[0]]) as cur:
                cur.execute(sql)


class FakeDirectory:
    """Keycloak as the tests see it: the roles in each test token, plus whatever a test changes."""
    ROLES = {"rep": {"SALES_REP"}, "mgr": {"PRICING_MGR"}, "mgr2": {"PRICING_MGR"}, "ar": {"AR_ANALYST"},
             "lim": {"AR_ANALYST"}, "admin": {"ADMIN", "PRICING_MGR"}, "edi": {"EDI_IT"},
             "outsider": {"AR_ANALYST"}}

    def __init__(self, down: bool = False, **changes):
        self.down, self.roles = down, {**self.ROLES, **changes}
        self.disabled: set[str] = set()

    def access(self, email):
        from edi_price.iam.keycloak import Access, DirectoryUnavailable
        if self.down:
            raise DirectoryUnavailable("Keycloak at http://kc could not be read: connection refused")
        sub = email.split("@")[0]
        if sub not in self.roles:
            return None
        return Access(sub, sub not in self.disabled, frozenset(self.roles[sub]))

    def console_url(self, kid):
        return f"http://kc/console/{kid}"


def test_daily_digest_is_scoped_by_role_and_sent_once(api, users, tmp_path):
    from datetime import date

    from edi_price.actions.service import FileMailer
    from edi_price.notify.digest import run_digest
    client, url, _ = api
    toks, mine, custs = users
    d = FakeDirectory()
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        names = {r["customer_id"]: r["name"] for r in conn.execute("SELECT customer_id, name FROM master.customers")}
        conn.rollback()
        printed: list[str] = []
        res = run_digest(conn, FileMailer(tmp_path), today=date(2026, 12, 13), only_email="lim@x.example",
                         dry_run=True, echo=printed.append, directory=d)
        assert res.sent == ["lim@x.example"]
        text = printed[0]
        assert any(names[c] in text for c in mine)
        assert not any(names[c] in text for c in custs if c not in mine and names[c] not in
                       {names[m] for m in mine})                  # no other customer, ever
        assert "Lessons waiting for approval" not in text          # an AR analyst cannot approve memory

        first = run_digest(conn, FileMailer(tmp_path), today=date(2026, 12, 13), directory=d)
        again = run_digest(conn, FileMailer(tmp_path), today=date(2026, 12, 13), directory=d)
        assert first.sent and not again.sent and sorted(again.skipped_already) == sorted(first.sent)
        assert len(list(tmp_path.glob("digest-*.eml"))) == len(first.sent)
        assert "outsider@x.example" not in first.sent              # no customers, nothing to send


def test_digest_uses_current_roles_and_stops_when_keycloak_is_down(api, users, tmp_path):
    from datetime import date

    from edi_price.actions.service import FileMailer
    from edi_price.notify.digest import DigestBlocked, run_digest
    from edi_price.paths import SetupError
    _, url, _ = api
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        with pytest.raises(SetupError, match="KC_DIRECTORY_CLIENT_SECRET"):          # never guess roles to send
            run_digest(conn, FileMailer(tmp_path), today=date(2026, 12, 20))
        with pytest.raises(DigestBlocked):
            run_digest(conn, FileMailer(tmp_path), today=date(2026, 12, 20), directory=FakeDirectory(down=True))
        assert not list(tmp_path.glob("*.eml"))                                       # nothing at all was sent
        alert = conn.execute("SELECT message FROM ops.system_alerts WHERE status = 'OPEN' ORDER BY created_at DESC "
                             "LIMIT 1").fetchone()
        assert "not sent" in alert["message"]
        conn.rollback()

        d = FakeDirectory(ar=set())                    # the AR analyst lost every role in Keycloak
        d.disabled.add("mgr2")                         # and pricing manager 2 left
        res = run_digest(conn, FileMailer(tmp_path), today=date(2026, 12, 20), directory=d)
        assert "mgr2@x.example" in res.disabled_in_keycloak
        assert "ar@x.example" not in res.sent and "mgr2@x.example" not in res.sent
        seen = conn.execute("SELECT details FROM ops.audit_log WHERE action = 'ROLE_CHANGE_SEEN' ORDER BY id DESC "
                            "LIMIT 1").fetchone()["details"]
        assert seen["now"] == [] and seen["seen_by"] == "digest"


def test_admin_manages_customers_and_access(api, users):
    client, url, _ = api
    toks, mine, custs = users
    for who in ("rep", "mgr", "edi", "lim"):
        assert client.get("/api/admin/users", headers=H(toks[who])).status_code == 403
    people = client.get("/api/admin/users", headers=H(toks["admin"])).json()
    assert people["directory"] == "not configured" and len(people["customers"]) == len(custs)
    lim = next(p for p in people["people"] if p["email"] == "lim@x.example")
    rep = next(p for p in people["people"] if p["email"] == "rep@x.example")
    assert rep["all_customers"] and not lim["all_customers"]
    assert {c["customer_id"] for c in lim["assigned"]} == set(mine)

    other = next(c for c in custs if c not in mine)
    r = client.put(f"/api/admin/users/{lim['user_id']}/customers", headers=H(toks["admin"]),
                   json={"customer_ids": [*mine, other], "note": "covers the south region now"})
    assert r.json()["added"] == [other]
    assert other in client.get("/api/me", headers=H(toks["lim"])).json()["customers"]
    assert client.put(f"/api/admin/users/{lim['user_id']}/customers", headers=H(toks["admin"]),
                      json={"customer_ids": ["999999"], "note": "typo"}).status_code == 422

    admin_id = next(p for p in people["people"] if p["email"] == "admin@x.example")["user_id"]
    assert client.post(f"/api/admin/users/{admin_id}/access", headers=H(toks["admin"]),
                       json={"active": False, "note": "test"}).status_code == 409        # not your own access
    assert client.post(f"/api/admin/users/{lim['user_id']}/access", headers=H(toks["admin"]),
                       json={"active": False, "note": "left the company"}).json()["changed"]
    assert client.get("/api/me", headers=H(toks["lim"])).status_code == 403
    client.post(f"/api/admin/users/{lim['user_id']}/access", headers=H(toks["admin"]),
                json={"active": True, "note": "came back"})
    client.put(f"/api/admin/users/{lim['user_id']}/customers", headers=H(toks["admin"]),
               json={"customer_ids": mine, "note": "back to the north"})

    added = client.post("/api/admin/users", headers=H(toks["admin"]),
                        json={"email": "new.hire@x.example", "name": "New Hire", "customer_ids": mine[:1],
                              "note": "starts Monday"})
    assert added.status_code == 200
    assert client.post("/api/admin/users", headers=H(toks["admin"]), json={
        "email": "new.hire@x.example", "name": "Again", "note": "dup"}).status_code == 409
    with psycopg.connect(url) as c:
        acts = {r[0] for r in c.execute("SELECT action FROM ops.audit_log WHERE action LIKE 'ACCESS_%'")}
    assert {"ACCESS_CUSTOMERS_CHANGED", "ACCESS_DISABLED", "ACCESS_ENABLED", "ACCESS_PERSON_ADDED"} <= acts


def test_role_change_in_keycloak_is_recorded(api, users, keys):
    client, url, _ = api
    assert client.get("/api/me", headers=H(token(keys[0], "mgr2", ["PRICING_MGR", "AR_ANALYST"]))).status_code == 200
    with psycopg.connect(url) as c:
        row = c.execute("SELECT details FROM ops.audit_log WHERE action = 'ROLE_CHANGE_SEEN' AND details->>'seen_by' "
                        "IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    assert row[0]["before"] == ["PRICING_MGR"] and row[0]["now"] == ["AR_ANALYST", "PRICING_MGR"]
    client.get("/api/me", headers=H(token(keys[0], "mgr2", ["PRICING_MGR"])))


def test_access_review_flags_and_confirmation(api, users):
    client, url, _ = api
    toks, _, _ = users
    assert client.get("/api/admin/access-review", headers=H(toks["mgr"])).status_code == 403
    rep = client.get("/api/admin/access-review", headers=H(toks["admin"])).json()
    assert rep["roles_from"] == "last_sign_in" and rep["due"] is True
    codes = {f["code"] for f in rep["flags"]}
    assert {"ADMIN_ALSO_APPROVES", "SINGLE_HOLDER", "NO_CUSTOMERS"} <= codes     # admin approves money; one EDI/IT
    single = {f["person"] for f in rep["flags"] if f["code"] == "SINGLE_HOLDER"}
    assert "Edi" in single and not single & {"Mgr", "Mgr2"}                     # two pricing managers: no flag
    sales = next(p for p in rep["people"] if p["email"] == "rep@x.example")
    assert sales["customers"] == "all" and sales["can"]["SEND_EMAIL"] == "up to $5,000"
    ok = client.post("/api/admin/access-review/confirm", headers=H(toks["admin"]),
                     json={"note": "checked; admin will drop pricing approvals"}).json()
    assert ok["flags"] == len(rep["flags"])
    assert client.get("/api/admin/access-review", headers=H(toks["admin"])).json()["due"] is False


# ---- Phase 6a: files nobody could place reach a person, and the decision is carried out --------------------------
def test_unplaceable_file_is_decided_by_edi_it(api, users, dataset, tmp_path):
    import shutil

    from edi_price.ingest.x12 import _split
    from edi_price.paths import Layout
    from edi_price.store.loader import load_cases
    client, url, _ = api
    toks, _, _ = users
    data = tmp_path / "data"                  # a private copy: the shared dataset stays as other tests expect
    src = Layout(dataset[0])
    for sub in ("inbox", "common", "customers"):
        shutil.copytree(dataset[0] / sub, data / sub, ignore=shutil.ignore_patterns("*.x12"))
    sample = next(src.customer_edi("100101").rglob("northstar_*.x12")).read_text()
    bt = next(x for x in _split(sample)[0] if x[0] == "N1" and x[1] == "BT")[4]
    Layout(data).ensure()
    (data / "landing" / "new_dc.x12").write_text(sample.replace(bt, "0000000001"), encoding="ascii")

    counts = load_cases(data, days=None, url=url.replace("postgresql://", "postgresql+psycopg://"))
    assert counts["files_raised_for_a_person"] == 1
    assert client.get("/api/files/issues", headers=H(toks["rep"])).status_code == 403
    issues = client.get("/api/files/issues", headers=H(toks["edi"])).json()
    issue = next(i for i in issues if i["file_name"] == "new_dc.x12")
    assert issue["options"][0] == "ASSIGN_CUSTOMER" and "sha256" not in issue

    settings = client.app.state.settings
    settings.data = data
    settings.__dict__.pop("router", None)
    bad = client.post(f"/api/files/issues/{issue['issue_id']}/decide", headers=H(toks["edi"]),
                      json={"decision": "ASSIGN_CUSTOMER", "customer_id": "100201", "note": "new DC"})
    assert bad.status_code == 422                                      # not one of this partner's customers
    ok = client.post(f"/api/files/issues/{issue['issue_id']}/decide", headers=H(toks["edi"]),
                     json={"decision": "ASSIGN_CUSTOMER", "customer_id": "100101", "note": "New DC, EDPAR request sent"})
    assert ok.json()["status"] == "ASSIGNED", ok.text
    assert client.post(f"/api/files/issues/{issue['issue_id']}/decide", headers=H(toks["edi"]),
                       json={"decision": "REJECT", "note": "again"}).status_code == 409
    assert list(Layout(data).customer_edi("100101").rglob("assigned_*.x12"))
    with psycopg.connect(url) as c:
        acts = [r[0] for r in c.execute("SELECT action FROM ops.audit_log WHERE entity_id = %s ORDER BY id",
                                        (issue["issue_id"],))]
    assert acts == ["FILE_ISSUE_RAISED", "FILE_ISSUE_DECIDED"]
    done = client.get("/api/files/issues?state=done", headers=H(toks["edi"])).json()
    assert any(d["issue_id"] == issue["issue_id"] and d["decided_by"] == "Edi" for d in done)


def test_access_review_reads_keycloak_when_configured(api, users):
    from edi_price.iam.access_review import build
    _, url, _ = api
    d = FakeDirectory(mgr2={"AR_ANALYST"})          # changed in Keycloak since mgr2's last sign-in
    d.disabled.add("ar")
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        rep = build(conn, d)
    assert rep["roles_from"] == "keycloak"
    codes = {(f["code"], f["person"]) for f in rep["flags"]}
    assert ("ROLE_CHANGED_SINCE_SIGN_IN", "Mgr2") in codes and ("DISABLED_IN_KEYCLOAK", "Ar") in codes
    assert next(p for p in rep["people"] if p["email"] == "mgr2@x.example")["roles"] == ["AR_ANALYST"]
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        down = build(conn, FakeDirectory(down=True))
    assert down["roles_from"] == "last_sign_in" and "connection refused" in down["directory_problem"]


def test_browser_may_send_every_method_the_dashboard_uses(api):
    client, _, _ = api
    for method in ("GET", "POST", "PATCH", "PUT"):
        r = client.options("/api/admin/users/x/customers", headers={
            "origin": "http://localhost:3000", "access-control-request-method": method})
        assert r.status_code == 200, method
