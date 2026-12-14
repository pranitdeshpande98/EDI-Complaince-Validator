"""API hardening (Phase 6c): body size, rate limits, security headers and plain errors, on a small app."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from edi_price.api import hardening


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("API_RATE_PER_MIN", "30")
    monkeypatch.setenv("API_COSTLY_RATE_PER_MIN", "3")
    app = FastAPI()
    hardening.install(app, lambda r: r.headers.get("x-test-user"))

    @app.post("/api/cases/{case_id}/analyze")
    def analyze(case_id: str):
        return {"ok": case_id}

    @app.post("/echo")
    def echo(body: dict):
        return {"n": len(str(body))}

    @app.get("/boom")
    def boom():
        raise RuntimeError("password=hunter2 at /srv/app/secret.py line 12")

    return TestClient(app, raise_server_exceptions=False)


def test_security_headers_on_every_response(client):
    r = client.get("/no-such-page")
    for header in ("X-Content-Type-Options", "X-Frame-Options", "Content-Security-Policy", "Cache-Control",
                   "Referrer-Policy"):
        assert header in r.headers, header
    assert "Strict-Transport-Security" not in r.headers                  # only over https
    assert "Strict-Transport-Security" in client.get("/no-such-page", headers={"x-forwarded-proto": "https"}).headers


def test_large_bodies_are_refused(client):
    big = "x" * (hardening.MAX_BODY_BYTES + 1)
    assert client.post("/echo", content=f'{{"a": "{big}"}}', headers={"content-type": "application/json"}
                       ).status_code == 413
    chunks = (b'{"a": "' + b"x" * 1024 for _ in range(100))               # no content-length: measured
    r = client.post("/echo", content=chunks, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert client.post("/echo", json={"a": "small"}).status_code == 200


def test_bad_content_length_is_refused(client):
    assert client.post("/echo", content=b"{}", headers={"content-length": "-1", "content-type": "application/json"}
                       ).status_code in (400, 413)


def test_model_calls_are_limited_per_person(client):
    codes = [client.post("/api/cases/c1/analyze", headers={"x-test-user": "riley"}).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
    r = client.post("/api/cases/c1/analyze", headers={"x-test-user": "riley"})
    assert int(r.headers["Retry-After"]) >= 1
    assert client.post("/api/cases/c1/analyze", headers={"x-test-user": "pat"}).status_code == 200   # own bucket


def test_every_client_is_limited(client):
    codes = [client.get("/no-such-page").status_code for _ in range(35)]
    assert codes.count(429) >= 4 and codes[0] == 404


def test_errors_never_show_internals(client):
    r = client.get("/boom")
    assert r.status_code == 500
    text = r.text
    assert "hunter2" not in text and "secret.py" not in text and "Traceback" not in text
    assert "error" in r.json()["detail"]


def test_buckets_refill_over_time():
    now = [0.0]
    b = hardening.Buckets(60, clock=lambda: now[0])                       # one a second
    assert all(b.take("k") == 0 for _ in range(60))
    assert b.take("k") > 0
    now[0] += 1.0
    assert b.take("k") == 0
