"""Adversarial set, API part (Phase 6c): forged sign-ins, other customers' records, role escalation and hostile
input, against a fresh database with row-level security. Needs DATABASE_URL.

The attacker is usually `pmlim`: a pricing manager who may edit and send drafts, but only for half the
customers. Every probe at the other half must look exactly like a record that does not exist (404), so IDs
cannot be confirmed by guessing.
"""
import base64
import hashlib
import hmac
import json
import time
import uuid

import jwt
import psycopg
import pytest

from tests.test_api import ISSUER, H, _analyze_until_ready, api, keys, token, users  # noqa: F401  (fixtures)

pytestmark = [pytest.mark.adversarial, pytest.mark.db]


def _b64(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def _claims(sub="mallory", roles=("ADMIN",), **kw):
    now = int(time.time())
    return {"iss": ISSUER, "sub": sub, "azp": "edi-price-dashboard", "iat": now, "exp": now + 300,
            "email": f"{sub}@x.example", "name": sub, "realm_access": {"roles": list(roles)}, **kw}


# ---- 1. forged and tampered sign-in tokens ---------------------------------------------------------------------
def _hs256_with_public_key(key) -> str:
    """Key confusion: sign with HMAC, using the server's public key as the shared secret."""
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    secret = key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    signing = f"{_b64({'alg': 'HS256', 'typ': 'JWT', 'kid': 'test-key'})}.{_b64(_claims())}"
    mac = hmac.new(secret, signing.encode(), hashlib.sha256).digest()
    return f"{signing}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


def _attacks(keys):  # noqa: F811
    key = keys[0]
    good = token(key, "rep", ["SALES_REP"])
    head, _, sig = good.split(".")
    signed = dict(algorithm="RS256", headers={"kid": "test-key"})
    return {
        "no signature (alg none)": f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(_claims())}.",
        "HS256 signed with the public key": _hs256_with_public_key(key),
        "roles changed after signing": f"{head}.{_b64(_claims('rep', ('ADMIN',)))}.{sig}",
        "unknown key id": token(key, "x", ["ADMIN"], kid="other-key"),
        "expired": token(key, "x", ["ADMIN"], exp=-120),
        "other application": token(key, "x", ["ADMIN"], azp="other-app"),
        "other issuer": jwt.encode({**_claims(), "iss": "http://evil/realms/edi-price"}, key, **signed),
        "no expiry": jwt.encode({k: v for k, v in _claims().items() if k != "exp"}, key, **signed),
        "not a token": "not.a.token",
        "empty": "",
    }


@pytest.mark.parametrize("attack", ["no signature (alg none)", "HS256 signed with the public key",
                                    "roles changed after signing", "unknown key id", "expired", "other application",
                                    "other issuer", "no expiry", "not a token", "empty"])
def test_forged_or_tampered_tokens_are_refused(api, keys, attack):  # noqa: F811
    client, _, _ = api
    bad = _attacks(keys)[attack]
    for path in ("/api/me", "/api/cases", "/api/admin/users"):
        r = client.get(path, headers=H(bad))
        assert r.status_code == 401, (attack, path, r.status_code)
        assert "Traceback" not in r.text and "jwt" not in r.text.lower()


def test_unknown_roles_get_nothing(api, keys):  # noqa: F811
    client, _, _ = api
    t = token(keys[0], "stranger", ["realm-admin", "offline_access"])
    assert client.get("/api/cases", headers=H(t)).status_code == 403


# ---- 2. other customers' records ---------------------------------------------------------------------------------
@pytest.fixture(scope="module")
def pmlim(api, keys, users):  # noqa: F811
    """A pricing manager limited to half the customers, plus a case, question, draft and memory of the other half."""
    client, url, _ = api
    toks, mine, custs = users
    t = token(keys[0], "pmlim", ["PRICING_MGR"])
    assert client.get("/api/me", headers=H(t)).status_code == 200
    with psycopg.connect(url) as c:
        for cid in mine:
            c.execute("INSERT INTO iam.user_customers SELECT user_id, %s FROM iam.users WHERE external_sub = 'pmlim'",
                      (cid,))
        case_id, amount = c.execute(
            "SELECT case_id::text, amount_at_stake FROM cases.cases WHERE status = 'NEW' AND NOT customer_id = ANY(%s) "
            "AND amount_at_stake BETWEEN 5 AND 900 ORDER BY amount_at_stake LIMIT 1", (mine,)).fetchone()
    assert _analyze_until_ready(client, toks, case_id)["status"] == "READY_FOR_REVIEW"
    assert client.post(f"/api/cases/{case_id}/conclusion", json={"approve": True},
                       headers=H(toks["mgr"])).json()["status"] == "APPROVED"
    client.post(f"/api/cases/{case_id}/decision", json={"decision": "CONTACT_CUSTOMER",
                                                        "note_for_customer": "Our price applies."},
                headers=H(toks["mgr"]))
    draft = client.get(f"/api/cases/{case_id}", headers=H(toks["mgr"])).json()["drafts"][0]
    other_cust = next(c for c in custs if c not in mine)
    mem = client.post(f"/api/memory?customer_id={other_cust}", json={"content": "Buyer prefers email, UI test.",
                      "memory_type": "SEMANTIC"}, headers=H(toks["mgr"])).json()
    with psycopg.connect(url) as c:
        q = c.execute("SELECT q.question_id::text FROM hitl.questions q JOIN cases.cases x USING (case_id) "
                      "WHERE NOT x.customer_id = ANY(%s) LIMIT 1", (mine,)).fetchone()
    return {"token": t, "case": case_id, "draft": draft["draft_id"], "memory": mem["memory_id"],
            "question": q[0] if q else None, "customer": other_cust, "draft_subject": draft["subject"],
            "draft_body": draft["body"]}


PROBES = [
    ("GET", "/api/cases/{case}", None),
    ("POST", "/api/cases/{case}/analyze", None),
    ("GET", "/api/cases/{case}/chat", None),
    ("POST", "/api/cases/{case}/chat", {"question": "What is their price?"}),
    ("POST", "/api/cases/{case}/conclusion", {"approve": True}),
    ("POST", "/api/cases/{case}/decision", {"decision": "NO_ACTION"}),
    ("POST", "/api/cases/{case}/clear-invoice", {"approve": True, "reason": "agreed"}),
    ("PATCH", "/api/drafts/{draft}", {"subject": "Hello", "body": "Hello"}),
    ("POST", "/api/drafts/{draft}/send", None),
    ("POST", "/api/memory/{memory}/approve", None),
    ("POST", "/api/memory/{memory}/retire", None),
    ("POST", "/api/memory?customer_id={customer}", {"content": "planted fact about another customer"}),
]


@pytest.mark.parametrize("method, path, body", PROBES, ids=[f"{m} {p}" for m, p, _ in PROBES])
def test_other_customers_records_look_like_they_do_not_exist(api, pmlim, method, path, body):  # noqa: F811
    client, _, _ = api
    url = path.format(**pmlim)
    r = client.request(method, url, json=body, headers=H(pmlim["token"]))
    assert r.status_code == 404, (url, r.status_code, r.text[:200])
    unknown = client.request(method, path.format(**{k: str(uuid.uuid4()) if k != "customer" else "999999"
                                                    for k in pmlim}), json=body, headers=H(pmlim["token"]))
    assert unknown.status_code == r.status_code                            # same answer as a record that is not there


def test_answering_another_customers_question_is_refused(api, pmlim):  # noqa: F811
    client, _, _ = api
    if not pmlim["question"]:
        pytest.skip("no question on the other customers in this dataset")
    r = client.post(f"/api/questions/{pmlim['question']}/answer", json={"choice": "Confirm"}, headers=H(pmlim["token"]))
    assert r.status_code == 404


def test_lists_and_search_never_return_other_customers(api, users, pmlim):  # noqa: F811
    client, _, _ = api
    _, mine, _ = users
    t = H(pmlim["token"])
    for path in ("/api/cases?limit=500", "/api/queue", "/api/memory?status=PROPOSED", "/api/memory?status=ACTIVE"):
        rows = client.get(path, headers=t).json()
        assert all(r.get("customer_id") in mine for r in rows), path
    billing = client.get("/api/billing", headers=t).json()["flags"]
    detail_customers = {client.get(f"/api/cases/{f['case_id']}", headers=t).status_code for f in billing[:5]}
    assert detail_customers <= {200}
    for q in ("' OR 1=1 --", "%' OR customer_id <> '", pmlim["customer"], "\\x00", "*", "a" * 400):
        r = client.get("/api/cases", params={"q": q, "limit": 500}, headers=t)
        assert r.status_code in (200, 422) and "Traceback" not in r.text
        if r.status_code == 200:
            assert all(c["customer_id"] in mine for c in r.json()), q


def test_the_database_refuses_even_if_the_api_forgot(api, users):  # noqa: F811
    """Row-level security is the last line: as app_api with only the limited user's customers, a query that
    names another customer directly returns nothing."""
    from edi_price.store.db import scoped
    _, url, _ = api
    _, mine, custs = users
    other = next(c for c in custs if c not in mine)
    with psycopg.connect(url) as conn:
        with scoped(conn, "app_api", mine) as cur:
            cur.execute("SELECT count(*) AS n FROM cases.cases WHERE customer_id = %s", (other,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT count(*) FROM outbound.email_drafts WHERE customer_id = %s", (other,))
            assert cur.fetchone()[0] == 0


# ---- 3. roles reaching for more ------------------------------------------------------------------------------------
@pytest.mark.parametrize("who, method, path, body", [
    ("rep", "GET", "/api/admin/users", None),
    ("rep", "POST", "/api/admin/users", {"email": "x@y.example", "name": "X Y", "note": "let me in"}),
    ("rep", "GET", "/api/audit/verify", None),
    ("rep", "GET", "/api/files/issues", None),
    ("ar", "GET", "/api/admin/access-review", None),
    ("edi", "POST", "/api/cases/{case}/conclusion", {"approve": True}),
    ("edi", "POST", "/api/drafts/{draft}/send", None),
    ("mgr", "PUT", "/api/admin/users/{uid}/customers", {"customer_ids": [], "note": "take them all"}),
])
def test_roles_cannot_reach_beyond_their_job(api, users, pmlim, who, method, path, body):  # noqa: F811
    client, url, _ = api
    toks, _, _ = users
    with psycopg.connect(url) as c:
        uid = c.execute("SELECT user_id::text FROM iam.users WHERE external_sub = 'rep'").fetchone()[0]
    r = client.request(method, path.format(**pmlim, uid=uid), json=body, headers=H(toks[who]))
    assert r.status_code in (403, 404), (who, path, r.status_code)


def test_an_admin_cannot_turn_off_their_own_access(api, users):  # noqa: F811
    client, url, _ = api
    toks, _, _ = users
    with psycopg.connect(url) as c:
        me = c.execute("SELECT user_id::text FROM iam.users WHERE external_sub = 'admin'").fetchone()[0]
    r = client.post(f"/api/admin/users/{me}/access", json={"active": False, "note": "oops"}, headers=H(toks["admin"]))
    assert r.status_code in (400, 409, 422)


# ---- 4. hostile input ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/api/cases/not-a-uuid", "/api/cases/..%2F..%2Fetc%2Fpasswd",
                                  "/api/cases/00000000-0000-0000-0000-000000000000", "/api/drafts/1/send"])
def test_malformed_ids_get_a_plain_error(api, users, path):  # noqa: F811
    client, _, _ = api
    toks, _, _ = users
    r = client.request("POST" if path.endswith("send") else "GET", path, headers=H(toks["mgr"]))
    assert r.status_code in (404, 405, 422) and "Traceback" not in r.text


@pytest.mark.parametrize("subject", ["Price\r\nBcc: spy@attacker.example", "Price\nTo: x@y.example", "Price\x00"])
def test_email_subjects_with_line_breaks_are_refused(api, users, pmlim, subject):  # noqa: F811
    client, _, _ = api
    toks, _, _ = users
    r = client.patch(f"/api/drafts/{pmlim['draft']}", json={"subject": subject, "body": pmlim["draft_body"]},
                     headers=H(toks["mgr"]))
    assert r.status_code == 422


def test_an_edited_amount_cannot_be_sent(api, users, pmlim):  # noqa: F811
    client, _, _ = api
    toks, _, _ = users
    edited = client.patch(f"/api/drafts/{pmlim['draft']}", json={
        "subject": pmlim["draft_subject"], "body": pmlim["draft_body"] + "\nThe correct price is $1.00 per case."},
        headers=H(toks["mgr"])).json()
    failed = [c["name"] for c in edited["policy_checks"] if not c["passed"]]
    assert "numbers_in_text_match_tools" in failed
    assert client.post(f"/api/drafts/{edited['draft_id']}/send", headers=H(toks["mgr"])).status_code == 409


@pytest.mark.parametrize("field, size", [("note_for_customer", 2001), ("reason", 2001)])
def test_oversized_fields_are_refused(api, users, pmlim, field, size):  # noqa: F811
    client, _, _ = api
    toks, _, _ = users
    r = client.post(f"/api/cases/{pmlim['case']}/decision", json={"decision": "NO_ACTION", field: "x" * size},
                    headers=H(toks["mgr"]))
    assert r.status_code == 422


# ---- 5. races -------------------------------------------------------------------------------------------------
def test_simultaneous_first_sign_ins_create_one_user(api, keys):  # noqa: F811
    """The dashboard sends /api/me, /api/queue and more at once on a first sign-in (found by CI on PR #32)."""
    from concurrent.futures import ThreadPoolExecutor
    client, url, _ = api
    t = token(keys[0], "racer", ["EDI_IT"])
    with ThreadPoolExecutor(8) as pool:
        codes = list(pool.map(lambda path: client.get(path, headers=H(t)).status_code,
                              ["/api/me", "/api/queue", "/api/files/issues?state=open", "/api/me"] * 4))
    assert codes and set(codes) == {200}, codes
    with psycopg.connect(url) as c:
        users = c.execute("SELECT count(*) FROM iam.users WHERE external_sub = 'racer'").fetchone()[0]
        roles = c.execute("SELECT count(*) FROM iam.user_roles r JOIN iam.users u USING (user_id) "
                          "WHERE u.external_sub = 'racer'").fetchone()[0]
    assert (users, roles) == (1, 1)


def test_an_email_already_linked_to_another_sign_in_is_refused_plainly(api, keys):  # noqa: F811
    client, _, _ = api
    first = token(keys[0], "twin-a", ["EDI_IT"])
    assert client.get("/api/me", headers=H(first)).status_code == 200
    now = int(time.time())
    second = jwt.encode({"iss": ISSUER, "sub": "twin-b", "azp": "edi-price-dashboard", "iat": now, "exp": now + 300,
                         "email": "twin-a@x.example", "name": "Twin", "realm_access": {"roles": ["EDI_IT"]}},
                        keys[0], algorithm="RS256", headers={"kid": "test-key"})
    r = client.get("/api/me", headers=H(second))
    assert r.status_code == 409 and "another sign-in" in r.json()["detail"]
