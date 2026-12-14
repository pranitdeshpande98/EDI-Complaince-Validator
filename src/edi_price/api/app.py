"""Dashboard API (FastAPI). Every request runs as app_api, limited by row-level security to the user's customers.

The reviewer decides; the API records decisions and asks the action service to carry out approved ones.
Nothing is sent, approved or remembered without a person's request and an approval token.

    uv run edi-price-api            # http://localhost:8000/docs
"""
from __future__ import annotations

import hmac
import json
import os
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import cached_property
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field

from edi_price.actions.pg_store import PgActionStore
from edi_price.actions.service import (
    ROLE_LIMITS,
    TWO_PERSON_USD,
    ActionError,
    ActionService,
    default_mailer,
    token_hash,
)
from edi_price.agents.comms import (
    AgentFailed,
    approved_case_from_view,
    compliant_part,
    policy_checks,
    run_comms,
)
from edi_price.api.auth import User, current_claims, user_from_claims
from edi_price.api.hardening import install as install_hardening
from edi_price.config.models import load_condition_types, load_partner_configs
from edi_price.domain.state import EmailDraft
from edi_price.llm.provider import LLMConfig
from edi_price.obs.tracing import current_trace_id, setup_tracing, span
from edi_price.paths import Layout, data_dir
from edi_price.store import audit
from edi_price.store.db import connect, scoped

REPO = Path(__file__).resolve().parents[3]
DECISIONS = ["CONTACT_CUSTOMER", "RELEASE_AS_IS", "FIX_PRICE_SHEET", "FIX_CLEO_MAP", "REPRICE_ORDER", "NO_ACTION"]

REQUESTS = Counter("edi_api_requests_total", "API requests", ["route", "status"])
LATENCY = Histogram("edi_api_latency_seconds", "API latency", ["route"])
ACTIONS = Counter("edi_actions_total", "Approved actions carried out", ["action"])
REFUSED = Counter("edi_actions_refused_total", "Actions refused", ["action", "reason"])
ANALYSES = Counter("edi_case_analyses_total", "Root-cause runs", ["outcome"])
CHATS = Counter("edi_chat_answers_total", "Case chat answers", ["outcome"])
CHAT_PER_HOUR = int(os.environ.get("CHAT_MAX_PER_HOUR", "30"))       # per person; keeps model spend bounded
OPEN_CASES = Gauge("edi_open_cases", "Open cases", ["status"])
OPEN_USD = Gauge("edi_open_usd_at_stake", "Dollars at stake on open cases")
OPEN_QUESTIONS = Gauge("edi_open_questions", "Questions waiting for a person")


class Settings:
    """Wiring from the environment. Heavy objects load once, on first use."""

    def __init__(self):
        self.data = data_dir()
        self.agent_provider = os.environ.get("AGENT_PROVIDER", "baseline")   # baseline costs nothing
        self.lock = threading.Lock()                                          # one agent run at a time

    @cached_property
    def partners(self):
        return load_partner_configs(REPO / "config" / "partners")

    @cached_property
    def llm(self) -> LLMConfig:
        return LLMConfig(provider=None if self.agent_provider == "baseline" else self.agent_provider)

    @cached_property
    def provider(self):
        if self.agent_provider == "baseline":
            from edi_price.agents.baseline import BaselineProvider
            return BaselineProvider()
        from edi_price.llm.provider import make_provider
        return make_provider(self.llm)

    @cached_property
    def index(self):
        from edi_price.evidence.documents import load_layout_documents
        from edi_price.evidence.embeddings import default_embedder
        from edi_price.evidence.index import EvidenceIndex
        docs = load_layout_documents(Layout(self.data)).documents     # problem documents stay out of search
        return EvidenceIndex(docs, default_embedder(cache_dir=self.data / ".cache"))

    @cached_property
    def price_store(self):
        from edi_price.pricing.store import PriceStore
        codes = [t.code for t in load_condition_types(REPO / "config" / "condition_types.yaml").condition_types]
        return PriceStore.from_folder(Layout(self.data).price_sheets, codes)

    @cached_property
    def directory(self):
        from edi_price.iam.keycloak import directory_from_env
        return directory_from_env()

    @cached_property
    def router(self):
        from edi_price.config.models import load_partner_configs
        from edi_price.ingest.router import Router
        from edi_price.ingest.sap_exports import MasterData
        lay = Layout(self.data)
        return Router(lay, load_partner_configs(REPO / "config" / "partners"), MasterData(lay.sap_exports))

    @cached_property
    def saver(self):
        from edi_price.store.case_service import checkpointer
        return checkpointer()[0]

    def case_service(self, conn):
        from edi_price.store.case_service import CaseService
        return CaseService(conn, self.index, self.price_store, self.provider, self.llm, self.saver)

    def other_customers(self, customer_id: str) -> list[str]:
        out = []
        for p in self.partners.values():
            for s in p.sold_to:
                if s.customer_id != customer_id:
                    out += [s.customer_id, s.name]
        return out


# ---- request scaffolding -------------------------------------------------------------------------------------
def get_conn():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def get_user(claims: dict = Depends(current_claims), conn=Depends(get_conn)) -> User:
    user = user_from_claims(claims)
    if not user.roles:
        raise HTTPException(403, "no role in this application")
    with scoped(conn, "app_api", []) as cur:
        # the dashboard sends several requests at once; on a first sign-in each would create the user and its
        # roles. One person's requests take turns here (until this transaction ends); different people do not wait.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 7204))", (f"user:{user.sub}",))
        cur.execute("SELECT user_id, is_active FROM iam.users WHERE external_sub = %s", (user.sub,))
        row = cur.fetchone()
        if row is None:     # an admin may have assigned customers before the first login: claim that row
            cur.execute("UPDATE iam.users SET external_sub = %s, display_name = %s WHERE email = %s AND "
                        "external_sub = %s RETURNING user_id, is_active",
                        (user.sub, user.name, user.email, f"pending:{user.email}"))
            row = cur.fetchone()
        if row is None:
            cur.execute("INSERT INTO iam.users (external_sub, email, display_name) VALUES (%s,%s,%s) "
                        "ON CONFLICT DO NOTHING RETURNING user_id, is_active",
                        (user.sub, user.email, user.name))
            row = cur.fetchone() or {"user_id": None, "is_active": True}
            if row["user_id"] is None:
                cur.execute("SELECT user_id, is_active FROM iam.users WHERE external_sub = %s", (user.sub,))
                row = cur.fetchone()
            if row is None:     # the e-mail belongs to another Keycloak account (e.g. re-created): never merge
                raise HTTPException(409, "This e-mail is already linked to another sign-in. Ask an admin to "
                                         "check People and access.")
        if not row["is_active"]:
            raise HTTPException(403, "your access to this application was turned off by an admin")
        user.user_id = row["user_id"]
        # roles as of this sign-in, kept for the audit trail and the access review; the token decides here
        cur.execute("SELECT role_code FROM iam.user_roles WHERE user_id = %s", (user.user_id,))
        before = {r["role_code"] for r in cur.fetchall()}
        if before != user.roles:
            cur.execute("DELETE FROM iam.user_roles WHERE user_id = %s", (user.user_id,))
            cur.execute("INSERT INTO iam.user_roles (user_id, role_code) SELECT %s, role_code FROM iam.roles "
                        "WHERE role_code = ANY(%s)", (user.user_id, sorted(user.roles)))
            if before:          # not the first sign-in: a role changed in Keycloak
                audit.append(cur, actor_type="SERVICE", actor_id="keycloak", action="ROLE_CHANGE_SEEN",
                             entity_type="user", entity_id=user.user_id,
                             details={"before": sorted(before), "now": sorted(user.roles)})
        cur.execute("UPDATE iam.users SET last_seen_at = now() WHERE user_id = %s AND (last_seen_at IS NULL OR "
                    "last_seen_at < now() - interval '5 minutes')", (user.user_id,))
        # which customers: every customer for a role with all_customers (sales reps), else the assigned ones
        cur.execute("SELECT iam.customers_for(%s, %s) AS c", (user.user_id, sorted(user.roles)))
        user.customers = list(cur.fetchone()["c"])
        cur.execute("SELECT bool_or(all_customers) AS a FROM iam.roles WHERE role_code = ANY(%s)", (sorted(user.roles),))
        user.all_customers = bool(cur.fetchone()["a"])
    return user


def _case_customer(conn, user: User, case_id: uuid.UUID) -> dict:
    with scoped(conn, "app_api", user.customers) as cur:
        cur.execute("SELECT * FROM cases.cases WHERE case_id = %s", (case_id,))
        c = cur.fetchone()
    if c is None:
        raise HTTPException(404, "case not found")            # also when it belongs to another customer
    return c


def _require(user: User, *roles: str) -> None:
    if not user.has(*roles):
        raise HTTPException(403, f"needs one of: {', '.join(roles)}")


def _limits(conn) -> dict[str, dict[str, Decimal | None]]:
    with scoped(conn, "app_api", []) as cur:
        cur.execute("SELECT role_code, action_type, max_amount_usd FROM iam.role_limits")
        out: dict = {}
        for r in cur.fetchall():
            out.setdefault(r["role_code"], {})[r["action_type"]] = r["max_amount_usd"]
    return out


def _actions(conn, user: User) -> ActionService:
    """The action service with the database's role limits (iam.role_limits is the source of truth)."""
    return ActionService(PgActionStore(conn, {user.sub: user.user_id}),
                         default_mailer(data_dir()),
                         limits=_limits(conn) or ROLE_LIMITS)


def _json(rows) -> list[dict]:
    return json.loads(json.dumps(rows, default=str))


# ---- request bodies -------------------------------------------------------------------------------------------
class AnswerIn(BaseModel):
    choice: str | None = Field(None, max_length=200)
    note: str | None = Field(None, max_length=2000)


class DecisionIn(BaseModel):
    decision: Literal["CONTACT_CUSTOMER", "RELEASE_AS_IS", "FIX_PRICE_SHEET", "FIX_CLEO_MAP", "REPRICE_ORDER",
                      "NO_ACTION"]
    reason: str | None = Field(None, max_length=2000)
    note_for_customer: str | None = Field(None, max_length=2000)
    remember: bool = False


class ConclusionIn(BaseModel):
    approve: bool = True
    reason: str | None = Field(None, max_length=1000)


class DraftEditIn(BaseModel):
    subject: str = Field(max_length=150, pattern=r"^[^\x00-\x1f\x7f]*$")      # one line: no header smuggling
    body: str = Field(max_length=4000)


class FileDecisionIn(BaseModel):
    decision: Literal["ASSIGN_CUSTOMER", "RETRY", "RESEND_REQUESTED", "REJECT"]
    customer_id: str | None = Field(default=None, max_length=20)
    note: str = Field(min_length=3, max_length=500)


class CustomersIn(BaseModel):
    customer_ids: list[str] = Field(max_length=500)
    note: str = Field(min_length=3, max_length=500)


class AccessIn(BaseModel):
    active: bool
    note: str = Field(min_length=3, max_length=500)


class PersonIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    name: str = Field(min_length=2, max_length=120)
    customer_ids: list[str] = Field(default_factory=list, max_length=500)
    note: str = Field(min_length=3, max_length=500)


class NoteIn(BaseModel):
    note: str = Field(min_length=3, max_length=500)


class ChatIn(BaseModel):
    question: str = Field(min_length=2, max_length=500)


class MemoryIn(BaseModel):
    content: str = Field(max_length=1000)
    memory_type: Literal["EPISODIC", "SEMANTIC", "PROCEDURAL"] = "SEMANTIC"
    valid_from: str | None = None
    source_case_id: uuid.UUID | None = None


# ---- app ------------------------------------------------------------------------------------------------------
def _caller_key(request: Request) -> str | None:
    """Who is calling, for the per-person limit on model and send calls. Read without verifying: a forged token
    only buys its own bucket, and is refused (401) before any model is called."""
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return None
    try:
        import jwt
        return "sub:" + str(jwt.decode(auth[7:], options={"verify_signature": False}).get("sub"))
    except Exception:  # noqa: BLE001
        return None


def create_app(settings: Settings | None = None) -> FastAPI:
    s = settings or Settings()
    app = FastAPI(title="EDI price compliance", version="0.5.0")
    app.state.settings = s
    if setup_tracing("edi-price-api"):
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        # route templates only; query strings and bodies are not recorded
        FastAPIInstrumentor.instrument_app(app, excluded_urls="/metrics,/api/health",
                                           exclude_spans=["receive", "send"])
    install_hardening(app, _caller_key)                  # size and rate limits, headers, plain 500s
    # added last, so it is outermost: 413 and 429 answers still carry CORS headers the browser can read
    app.add_middleware(CORSMiddleware, allow_origins=os.environ.get("DASHBOARD_ORIGIN", "http://localhost:3000")
                       .split(","), allow_methods=["GET", "POST", "PATCH", "PUT"], allow_headers=["authorization",
                                                                                         "content-type"])

    @app.middleware("http")
    async def metrics_mw(request: Request, call_next):
        t = time.time()
        response = await call_next(request)
        path = getattr(request.scope.get("route"), "path", None) or "other"   # route templates, never ids
        REQUESTS.labels(path, str(response.status_code)).inc()
        LATENCY.labels(path).observe(time.time() - t)
        return response

    @app.exception_handler(ActionError)
    async def action_error(_: Request, e: ActionError):
        return JSONResponse({"detail": str(e)}, status_code=403)

    @app.get("/api/health")
    def health():
        return {"ok": True, "agent_provider": s.agent_provider}

    @app.get("/metrics")
    def metrics(request: Request, conn=Depends(get_conn)):
        # aggregate counts and dollars only, but still not for the public: with METRICS_TOKEN set, Prometheus
        # must send it (bearer_token in prometheus.yml); keep the port off the internet either way
        want = os.environ.get("METRICS_TOKEN")
        if want and not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {want}"):
            raise HTTPException(401, "metrics need the METRICS_TOKEN")
        with conn.cursor() as cur:        # aggregate counts only; no customer data leaves this endpoint
            cur.execute("SELECT status, count(*) AS n, coalesce(sum(amount_at_stake),0) AS usd FROM cases.cases "
                        "WHERE status NOT IN ('CLOSED','SUPERSEDED') GROUP BY status")
            rows = cur.fetchall()
            OPEN_CASES.clear()
            for r in rows:
                OPEN_CASES.labels(r["status"]).set(r["n"])
            OPEN_USD.set(float(sum(r["usd"] for r in rows)))
            cur.execute("SELECT count(*) AS n FROM hitl.questions WHERE status = 'OPEN'")
            OPEN_QUESTIONS.set(cur.fetchone()["n"])
        conn.rollback()
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/me")
    def me(user: User = Depends(get_user), conn=Depends(get_conn)):
        with scoped(conn, "app_api", user.customers) as cur:
            cur.execute("SELECT customer_id, name FROM master.customers WHERE customer_id = ANY(%s) ORDER BY name",
                        (user.customers,))
            names = {r["customer_id"]: r["name"] for r in cur.fetchall()}
        return {"name": user.name, "email": user.email, "roles": sorted(user.roles), "customers": user.customers,
                "customer_names": names, "all_customers": user.all_customers}

    @app.get("/api/queue")
    def queue(user: User = Depends(get_user), conn=Depends(get_conn)):
        """Needs your input: open questions you may answer, by ship date and dollars at stake."""
        with scoped(conn, "app_api", user.customers) as cur:
            cur.execute("SELECT q.question_id, q.case_id, q.trigger, q.question_text, q.options, q.required_role, "
                        "q.asked_by, q.created_at, c.case_ref, c.customer_id, cu.name AS customer_name, "
                        "c.requested_ship_date, c.amount_at_stake, c.case_type "
                        "FROM hitl.questions q JOIN cases.cases c ON c.case_id = q.case_id "
                        "JOIN master.customers cu ON cu.customer_id = c.customer_id "
                        "WHERE q.status = 'OPEN' AND q.required_role = ANY(%s) "
                        "ORDER BY c.requested_ship_date NULLS LAST, c.amount_at_stake DESC LIMIT 200",
                        (sorted(user.roles),))
            return _json(cur.fetchall())

    @app.get("/api/cases")
    def cases(status: str | None = None, stage: str | None = None, q: str | None = None, limit: int = 100,
              user: User = Depends(get_user), conn=Depends(get_conn)):
        sql = ("SELECT c.case_id, c.case_ref, c.customer_id, cu.name AS customer_name, c.case_type, c.status, "
               "c.po_number, c.po_version, c.po_date, c.requested_ship_date, c.amount_at_stake, c.priority_score, "
               "c.updated_at FROM cases.cases c JOIN master.customers cu ON cu.customer_id = c.customer_id WHERE true")
        args: list = []
        if status:
            sql += " AND c.status = %s"
            args.append(status)
        else:
            sql += " AND c.status NOT IN ('CLOSED','SUPERSEDED','SENT')"
        if stage:
            sql += " AND c.case_type = %s"
            args.append(stage)
        if q:
            sql += " AND (c.po_number ILIKE %s OR cu.name ILIKE %s)"
            args += [f"%{q}%", f"%{q}%"]
        sql += " ORDER BY c.priority_score DESC NULLS LAST LIMIT %s"
        args.append(min(max(limit, 1), 500))
        with scoped(conn, "app_api", user.customers) as cur:
            cur.execute(sql, args)
            return _json(cur.fetchall())

    @app.get("/api/cases/{case_id}")
    def case_detail(case_id: uuid.UUID, user: User = Depends(get_user), conn=Depends(get_conn)):
        c = _case_customer(conn, user, case_id)
        with scoped(conn, "app_api", user.customers) as cur:
            q = {}
            for name, sql in {
                "lines": "SELECT cl.case_line_id, cl.line_no, cl.material, m.description, cl.qty, cl.uom, "
                         "cl.expected_net, cl.customer_net, cl.sap_net, cl.difference, cl.amount_at_stake, "
                         "cl.waterfall FROM cases.case_lines cl LEFT JOIN master.materials m ON m.material = "
                         "cl.material WHERE cl.case_id = %s ORDER BY cl.line_no",
                "diagnoses": "SELECT diagnosis_id, case_line_id, attempt, categories, explanation, recommended_action, "
                             "confidence, status, detail, created_at FROM cases.diagnoses WHERE case_id = %s "
                             "ORDER BY created_at DESC",
                "questions": "SELECT q.*, a.choice, a.note, a.answered_at, u.display_name AS answered_by "
                             "FROM hitl.questions q LEFT JOIN hitl.answers a ON a.question_id = q.question_id "
                             "LEFT JOIN iam.users u ON u.user_id = a.user_id WHERE q.case_id = %s "
                             "ORDER BY q.created_at",
                "decisions": "SELECT d.*, u.display_name FROM cases.decisions d JOIN iam.users u ON "
                             "u.user_id = d.user_id WHERE case_id = %s ORDER BY decided_at",
                "drafts": "SELECT draft_id, template_id, subject, body, status, policy_checks, left_out, "
                          "reviewer_note, created_at FROM outbound.email_drafts WHERE case_id = %s "
                          "ORDER BY created_at DESC",
                "history": "SELECT t.from_status, t.to_status, t.actor_type, t.actor_id, t.reason, t.at, "
                           "u.display_name AS actor_name FROM cases.case_transitions t LEFT JOIN iam.users u "
                           "ON t.actor_type = 'USER' AND (u.user_id::text = t.actor_id OR u.email = t.actor_id) "
                           "WHERE t.case_id = %s ORDER BY t.at, t.id",
            }.items():
                cur.execute(sql, (case_id,))
                q[name] = cur.fetchall()
            cur.execute("SELECT name FROM master.customers WHERE customer_id = %s", (c["customer_id"],))
            c["customer_name"] = cur.fetchone()["name"]
        for d in q["diagnoses"]:          # the reviewer sees the evidence and numbers, not internal run logs
            detail = d.pop("detail") or {}
            diag = detail.get("diagnosis") or {}
            d["evidence"] = [_evidence_view(s, e, c["customer_id"]) for e in diag.get("evidence", [])]
            d["numbers_used"] = diag.get("numbers_used", {})
            d["verdict"] = (detail.get("verdict") or {}).get("verdict")
            d["question"] = diag.get("question")
        return _json({"case": c, **q, "two_person_usd": TWO_PERSON_USD})

    @app.post("/api/cases/{case_id}/analyze")
    def analyze(case_id: uuid.UUID, user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "SALES_REP", "PRICING_MGR", "AR_ANALYST", "EDI_IT")
        c = _case_customer(conn, user, case_id)
        with s.lock:
            try:
                out = s.case_service(conn).analyze(case_id, c["customer_id"], user.email)
            except (ValueError, LookupError) as e:
                raise HTTPException(409, str(e)) from e
        ANALYSES.labels(out["status"]).inc()
        return out

    @app.get("/api/cases/{case_id}/chat")
    def chat_history(case_id: uuid.UUID, user: User = Depends(get_user), conn=Depends(get_conn)):
        c = _case_customer(conn, user, case_id)
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            cur.execute("SELECT m.message_id, m.role, m.content, m.numbers_ok, m.sources, m.created_at, "
                        "u.display_name FROM cases.chat_messages m JOIN iam.users u ON u.user_id = m.user_id "
                        "WHERE m.case_id = %s ORDER BY m.created_at, m.role DESC", (case_id,))
            rows = cur.fetchall()
        for r in rows:
            r["sources"] = [_evidence_view(s, e, c["customer_id"]) for e in r["sources"] or []]
        return _json(rows)

    @app.post("/api/cases/{case_id}/chat")
    def chat(case_id: uuid.UUID, body: ChatIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """Ask about this case. Read only: the answer can point to a step, never take one."""
        from edi_price.agents.chat import CaseChatTools, run_chat
        c = _case_customer(conn, user, case_id)
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            cur.execute("SELECT count(*) AS n FROM cases.chat_messages WHERE user_id = %s AND role = 'USER' AND "
                        "created_at > now() - interval '1 hour'", (user.user_id,))
            if cur.fetchone()["n"] >= CHAT_PER_HOUR:
                raise HTTPException(429, f"limit of {CHAT_PER_HOUR} questions an hour reached; try again later")
            cur.execute("SELECT role, content FROM cases.chat_messages WHERE case_id = %s ORDER BY created_at DESC, "
                        "role LIMIT 6", (case_id,))
            earlier = list(reversed(cur.fetchall()))
        tools = CaseChatTools(conn, case_id, c["customer_id"], s.index, s.price_store)
        with s.lock:
            answer, rec = run_chat(tools, body.question, earlier, s.provider, s.llm)
        CHATS.labels("ok" if answer.numbers_ok else "fallback").inc()
        sources = [r.model_dump(mode="json") for r in answer.sources]
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            cur.execute("INSERT INTO ops.agent_runs (run_id, case_id, customer_id, agent, provider, model, "
                        "prompt_version, input_tokens, output_tokens, cost_usd, latency_ms, status, trace_id) "
                        "VALUES (%s,%s,%s,'CHAT',%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                        (rec.run_id, case_id, c["customer_id"], s.agent_provider, rec.model, rec.prompt_version,
                         rec.input_tokens, rec.output_tokens, rec.cost_usd, rec.latency_ms,
                         "OK" if rec.status == "OK" else "INVALID_OUTPUT", current_trace_id()))
            cur.execute("INSERT INTO cases.chat_messages (case_id, customer_id, user_id, role, content) "
                        "VALUES (%s,%s,%s,'USER',%s)", (case_id, c["customer_id"], user.user_id, body.question))
            cur.execute("INSERT INTO cases.chat_messages (case_id, customer_id, user_id, role, content, numbers_ok, "
                        "sources, agent_run_id) VALUES (%s,%s,%s,'ASSISTANT',%s,%s,%s::jsonb,%s) "
                        "RETURNING message_id, created_at",
                        (case_id, c["customer_id"], user.user_id, answer.answer, answer.numbers_ok,
                         json.dumps(sources), rec.run_id))
            row = cur.fetchone()
        return _json({"message_id": row["message_id"], "answer": answer.answer, "numbers_ok": answer.numbers_ok,
                      "sources": [_evidence_view(s, e, c["customer_id"]) for e in sources],
                      "cost_usd": rec.cost_usd})

    @app.post("/api/questions/{question_id}/answer")
    def answer(question_id: uuid.UUID, body: AnswerIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        with scoped(conn, "app_api", user.customers) as cur:
            cur.execute("SELECT customer_id, required_role, status FROM hitl.questions WHERE question_id = %s",
                        (question_id,))
            q = cur.fetchone()
        if q is None:
            raise HTTPException(404, "question not found")
        _require(user, q["required_role"], "PRICING_MGR")
        with s.lock:
            try:
                return s.case_service(conn).answer(question_id, q["customer_id"], user.user_id, user.email,
                                                   body.choice, body.note)
            except LookupError as e:
                raise HTTPException(409, str(e)) from e

    @app.post("/api/cases/{case_id}/conclusion")
    def conclusion(case_id: uuid.UUID, body: ConclusionIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """Accept (or reject) the latest diagnosis. Over the two-person amount a second approver must agree."""
        _require(user, "SALES_REP", "PRICING_MGR", "AR_ANALYST")
        c = _case_customer(conn, user, case_id)
        acts = _actions(conn, user)
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            cur.execute("SELECT diagnosis_id, status FROM cases.diagnoses WHERE case_id = %s ORDER BY created_at DESC "
                        "LIMIT 1", (case_id,))
            d = cur.fetchone()
            if d is None:
                raise HTTPException(409, "no diagnosis yet: analyse the case first")
            if not body.approve:
                audit.append(cur, actor_type="USER", actor_id=user.email, action="CONCLUSION_REJECTED",
                             entity_type="diagnosis", entity_id=d["diagnosis_id"], customer_id=c["customer_id"],
                             details={"reason": body.reason})
                return {"status": "REJECTED_BY_REVIEWER"}
            first = None
            if c["amount_at_stake"] and c["amount_at_stake"] > TWO_PERSON_USD:
                # a first approval is a pending hitl.approvals row without a token; a different person completes it
                cur.execute("SELECT a.approval_id, a.approver_roles, u.external_sub, u.email FROM hitl.approvals a "
                            "JOIN iam.users u ON u.user_id = a.approved_by WHERE a.target_id = %s AND "
                            "a.action_type = 'PRICE_CONCLUSION' AND a.second_approver IS NULL AND NOT EXISTS ("
                            "SELECT 1 FROM hitl.approval_tokens t WHERE t.approval_id = a.approval_id) "
                            "ORDER BY a.approved_at DESC LIMIT 1", (d["diagnosis_id"],))
                prev = cur.fetchone()
                if prev is None or prev["external_sub"] == user.sub:
                    if prev is None:
                        acts._check_limit(user.roles, "PRICE_CONCLUSION", c["amount_at_stake"])
                        cur.execute("INSERT INTO hitl.approvals (customer_id, action_type, target_id, amount_usd, "
                                    "approved_by, approver_roles) VALUES (%s,'PRICE_CONCLUSION',%s,%s,%s,%s)",
                                    (c["customer_id"], d["diagnosis_id"], c["amount_at_stake"], user.user_id,
                                     sorted(user.roles)))
                        audit.append(cur, actor_type="USER", actor_id=user.email, action="CONCLUSION_FIRST_APPROVAL",
                                     entity_type="diagnosis", entity_id=d["diagnosis_id"],
                                     customer_id=c["customer_id"], details={"amount": c["amount_at_stake"]})
                    return {"status": "WAITING_FOR_SECOND_APPROVER",
                            "detail": f"over ${TWO_PERSON_USD}: a second, different approver must also approve"}
                first = prev
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            if first:
                cur.execute("SELECT user_id FROM iam.users WHERE external_sub = %s", (first["external_sub"],))
                acts.store.user_ids[first["external_sub"]] = cur.fetchone()["user_id"]
            token = acts.approve(user=user.sub, roles=user.roles, action_type="PRICE_CONCLUSION",
                                 target_id=d["diagnosis_id"], customer_id=c["customer_id"],
                                 amount_usd=c["amount_at_stake"],
                                 second_approver=first["external_sub"] if first else None,
                                 second_roles=set(first["approver_roles"] or []) if first else None)
        with scoped(conn, "svc_action", [c["customer_id"]]) as cur:
            acts.store.use_token(token_hash(token), "PRICE_CONCLUSION", d["diagnosis_id"], datetime.now(UTC))
            cur.execute("UPDATE cases.diagnoses SET status = 'APPROVED' WHERE diagnosis_id = %s", (d["diagnosis_id"],))
            cur.execute("UPDATE cases.cases SET status = 'APPROVED', updated_at = now() WHERE case_id = %s", (case_id,))
            cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, actor_type, "
                        "actor_id, reason) VALUES (%s,%s,%s,'APPROVED','USER',%s,'price conclusion approved')",
                        (case_id, c["customer_id"], c["status"], user.email))
            audit.append(cur, actor_type="USER", actor_id=user.email, action="CONCLUSION_APPROVED",
                         entity_type="diagnosis", entity_id=d["diagnosis_id"], customer_id=c["customer_id"],
                         details={"amount": c["amount_at_stake"],
                                  "second_approver": first["email"] if first else None})
        ACTIONS.labels("PRICE_CONCLUSION").inc()
        return {"status": "APPROVED"}

    @app.post("/api/cases/{case_id}/decision")
    def decision(case_id: uuid.UUID, body: DecisionIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """The reviewer chooses what to do. Contacting the customer starts the Comms agent (a draft only)."""
        _require(user, "SALES_REP", "PRICING_MGR", "AR_ANALYST", "EDI_IT")
        c = _case_customer(conn, user, case_id)
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            cur.execute("SELECT recommended_action, categories, status FROM cases.diagnoses WHERE case_id = %s "
                        "ORDER BY created_at DESC LIMIT 1", (case_id,))
            d = cur.fetchone()
            if body.decision == "CONTACT_CUSTOMER" and (d is None or d["status"] != "APPROVED"):
                raise HTTPException(409, "approve the price conclusion before contacting the customer")
            cur.execute("INSERT INTO cases.decisions (case_id, customer_id, user_id, decision, recommended_action, "
                        "reason, remember) VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING decision_id",
                        (case_id, c["customer_id"], user.user_id, body.decision, d["recommended_action"] if d else None,
                         body.reason, body.remember))
            decision_id = cur.fetchone()["decision_id"]
            audit.append(cur, actor_type="USER", actor_id=user.email, action="DECISION", entity_type="case",
                         entity_id=case_id, customer_id=c["customer_id"],
                         details={"decision": body.decision, "recommended": d["recommended_action"] if d else None,
                                  "reason": body.reason})
            memory_id = None
            if body.remember or (d and body.decision != d["recommended_action"] and body.reason):
                # a candidate only: it becomes memory after a WRITE_MEMORY approval
                plain = lambda code: code.replace("_", " ").lower()                      # noqa: E731
                text = (f"On order {c['po_number']} the reviewer chose to {plain(body.decision)}"
                        + (f" (the suggestion was to {plain(d['recommended_action'])})"
                           if d and d["recommended_action"] != body.decision else "")
                        + (f". Reason: {body.reason}" if body.reason else "."))
                cur.execute("INSERT INTO memory.memory_items (customer_id, memory_type, content, structured, "
                            "source_case_id, valid_from, status) VALUES (%s,'EPISODIC',%s,%s,%s,%s,'PROPOSED') "
                            "RETURNING memory_id", (c["customer_id"], text, json.dumps({
                                "decision": body.decision, "categories": d["categories"] if d else []}),
                                case_id, c["po_date"]))
                memory_id = cur.fetchone()["memory_id"]
            if body.decision != "CONTACT_CUSTOMER":
                to = "CLOSED" if body.decision in ("RELEASE_AS_IS", "NO_ACTION") else c["status"]
                if to != c["status"]:
                    cur.execute("UPDATE cases.cases SET status = %s, closed_at = now(), updated_at = now() "
                                "WHERE case_id = %s", (to, case_id))
                    cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, "
                                "actor_type, actor_id, reason) VALUES (%s,%s,%s,%s,'USER',%s,%s)",
                                (case_id, c["customer_id"], c["status"], to, user.email, body.decision))
                return {"decision_id": str(decision_id), "memory_candidate": str(memory_id) if memory_id else None}
        # CONTACT_CUSTOMER: Comms drafts from approved fields only, as agent_comms
        partner = s.partners.get(_partner_of(conn, c["customer_id"]))
        note = body.note_for_customer or ""
        with scoped(conn, "agent_comms", [c["customer_id"]]) as cur:
            try:
                case = approved_case_from_view(cur, case_id, note, bool(partner and partner.ack_855
                                                                         .accepts_price_change_status),
                                               s.other_customers(c["customer_id"]))
            except LookupError as e:
                raise HTTPException(409, str(e)) from e
        # sentences no compliant email can contain are removed before Comms sees the note, and listed for the
        # reviewer; the model never sees, say, a credit offer it would have to ignore
        kept, removed = compliant_part(note, case)
        case.reason_text = kept or "Please review the price below against our current price for your account."
        try:
            with s.lock:
                result = run_comms(case, s.provider, s.llm)
            draft, checks = result.draft, result.checks
            status = "PASSED_JUDGE" if all(ch.passed for ch in checks) else "DRAFT"
        except AgentFailed as e:
            return {"decision_id": str(decision_id), "draft": None, "detail": f"no compliant draft: {e}",
                    "left_out": removed}
        with scoped(conn, "agent_comms", [c["customer_id"]]) as cur:
            cur.execute("INSERT INTO outbound.email_drafts (case_id, customer_id, contact_id, template_id, subject, "
                        "body, status, policy_checks, left_out, reviewer_note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "RETURNING draft_id",
                        (case_id, c["customer_id"], draft.contact_id, draft.template_id, draft.subject, draft.body,
                         status, json.dumps([ch.model_dump() for ch in checks]),
                         json.dumps(removed), note))
            draft_id = cur.fetchone()["draft_id"]
            audit.append(cur, actor_type="AGENT", actor_id="comms", action="DRAFT_CREATED", entity_type="email_draft",
                         entity_id=draft_id, customer_id=c["customer_id"], details={"template": draft.template_id})
        return {"decision_id": str(decision_id), "draft_id": str(draft_id), "status": status,
                "memory_candidate": str(memory_id) if memory_id else None}

    @app.patch("/api/drafts/{draft_id}")
    def edit_draft(draft_id: uuid.UUID, body: DraftEditIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """A reviewer's edit replaces the draft; policy checks run again and any approval must be new."""
        _require(user, "SALES_REP", "PRICING_MGR")
        d, case = _draft_and_case(conn, user, s, draft_id)
        new = EmailDraft(case_id=d["case_id"], contact_id=d["contact_id"], template_id=d["template_id"],
                         subject=body.subject, body=body.body, referenced_po=case.po_number,
                         amounts_mentioned={}, flag_855_price_change=False)
        checks = policy_checks(new, case)
        with scoped(conn, "app_api", [d["customer_id"]]) as cur:
            cur.execute("UPDATE outbound.email_drafts SET status = 'REJECTED' WHERE draft_id = %s", (draft_id,))
        with scoped(conn, "agent_comms", [d["customer_id"]]) as cur:
            cur.execute("INSERT INTO outbound.email_drafts (case_id, customer_id, contact_id, template_id, subject, "
                        "body, status, policy_checks, left_out, reviewer_note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "RETURNING draft_id",
                        (d["case_id"], d["customer_id"], d["contact_id"], d["template_id"], body.subject, body.body,
                         "PASSED_JUDGE" if all(ch.passed for ch in checks) else "DRAFT",
                         json.dumps([ch.model_dump() for ch in checks]), json.dumps(d["left_out"]), d["reviewer_note"]))
            new_id = cur.fetchone()["draft_id"]
            audit.append(cur, actor_type="USER", actor_id=user.email, action="DRAFT_EDITED", entity_type="email_draft",
                         entity_id=new_id, customer_id=d["customer_id"], details={"replaces": str(draft_id)})
        return {"draft_id": str(new_id), "policy_checks": [ch.model_dump() for ch in checks]}

    @app.post("/api/drafts/{draft_id}/send")
    def send(draft_id: uuid.UUID, user: User = Depends(get_user), conn=Depends(get_conn)):
        """Approve and send in one click: the approval token is issued and spent server-side, once."""
        _require(user, "SALES_REP", "PRICING_MGR")
        d, case = _draft_and_case(conn, user, s, draft_id)
        if d["status"] != "PASSED_JUDGE":
            REFUSED.labels("SEND_EMAIL", "policy").inc()
            raise HTTPException(409, "this draft does not pass the policy checks; edit it first")
        draft = EmailDraft(case_id=d["case_id"], contact_id=d["contact_id"], template_id=d["template_id"],
                           subject=d["subject"], body=d["body"], referenced_po=case.po_number,
                           amounts_mentioned={}, flag_855_price_change=False)
        acts = _actions(conn, user)
        with scoped(conn, "app_api", [d["customer_id"]]) as cur:
            cur.execute("SELECT amount_at_stake FROM cases.cases WHERE case_id = %s", (d["case_id"],))
            amount = cur.fetchone()["amount_at_stake"]
            token = acts.approve(user=user.sub, roles=user.roles, action_type="SEND_EMAIL", target_id=draft_id,
                                 customer_id=d["customer_id"], amount_usd=amount)
        with scoped(conn, "svc_action", [d["customer_id"]]) as cur:
            cur.execute("SELECT email FROM master.customer_contacts WHERE contact_id = %s AND is_approved",
                        (d["contact_id"],))
            contact = cur.fetchone()
            if contact is None:
                raise HTTPException(409, "the recipient is no longer an approved contact")
            row = acts.send_email(token, draft=draft, case=case, contact_email=contact["email"],
                                  target_id=draft_id)
            cur.execute("UPDATE outbound.email_drafts SET status = 'SENT' WHERE draft_id = %s", (draft_id,))
            cur.execute("UPDATE cases.cases SET status = 'SENT', updated_at = now() WHERE case_id = %s",
                        (d["case_id"],))
            cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, actor_type, "
                        "actor_id, reason) VALUES (%s,%s,'APPROVED','SENT','USER',%s,'customer email sent')",
                        (d["case_id"], d["customer_id"], user.email))
            audit.append(cur, actor_type="USER", actor_id=user.email, action="EMAIL_SENT", entity_type="email_draft",
                         entity_id=draft_id, customer_id=d["customer_id"],
                         details={"outbox_id": row.outbox_id, "to_contact": d["contact_id"]})
        ACTIONS.labels("SEND_EMAIL").inc()
        return {"status": row.status, "outbox_id": str(row.outbox_id)}

    @app.get("/api/billing")
    def billing(user: User = Depends(get_user), conn=Depends(get_conn)):
        """Lines SAP is about to bill above the customer's price, before the next :00 billing job."""
        now = datetime.now(UTC)
        deadline = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
        with scoped(conn, "app_api", user.customers) as cur:
            cur.execute("SELECT c.case_id, c.case_ref, c.customer_id, cu.name AS customer_name, c.po_number, "
                        "c.status, c.amount_at_stake, c.requested_ship_date, sum(cl.sap_net * cl.qty) AS billed_usd "
                        "FROM cases.cases c JOIN master.customers cu ON cu.customer_id = c.customer_id "
                        "JOIN cases.case_lines cl ON cl.case_id = c.case_id WHERE c.case_type = 'BILLING_CHECK' "
                        "AND c.status NOT IN ('CLOSED','SUPERSEDED') GROUP BY c.case_id, cu.name "
                        "ORDER BY c.amount_at_stake DESC LIMIT 200")
            return _json({"next_billing_job": deadline, "flags": cur.fetchall()})

    @app.post("/api/cases/{case_id}/clear-invoice")
    def clear_invoice(case_id: uuid.UUID, body: ConclusionIn, user: User = Depends(get_user),
                      conn=Depends(get_conn)):
        """AR clears a flagged line to be invoiced as is (role dollar limits apply)."""
        _require(user, "AR_ANALYST", "PRICING_MGR")
        c = _case_customer(conn, user, case_id)
        if c["case_type"] != "BILLING_CHECK":
            raise HTTPException(409, "only billing-check cases can be cleared")
        acts = _actions(conn, user)
        with scoped(conn, "app_api", [c["customer_id"]]) as cur:
            token = acts.approve(user=user.sub, roles=user.roles, action_type="CLEAR_INVOICE", target_id=case_id,
                                 customer_id=c["customer_id"], amount_usd=c["amount_at_stake"])
        with scoped(conn, "svc_action", [c["customer_id"]]) as cur:
            acts.clear_invoice(token, flag_id=case_id)
            cur.execute("UPDATE cases.cases SET status = 'CLOSED', closed_at = now(), updated_at = now() "
                        "WHERE case_id = %s", (case_id,))
            cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, actor_type, "
                        "actor_id, reason) VALUES (%s,%s,%s,'CLOSED','USER',%s,%s)",
                        (case_id, c["customer_id"], c["status"], user.email, body.reason or "invoice cleared"))
            audit.append(cur, actor_type="USER", actor_id=user.email, action="INVOICE_CLEARED", entity_type="case",
                         entity_id=case_id, customer_id=c["customer_id"],
                         details={"amount": c["amount_at_stake"], "reason": body.reason})
        ACTIONS.labels("CLEAR_INVOICE").inc()
        return {"status": "CLOSED"}

    # ---- files a person must decide on (router and document checks) --------------------------------------
    FILE_COLS = ("f.issue_id, f.kind, f.file_name, f.received_at, f.reason_code, f.reason, f.detail, f.partner_name, "
                 "f.po_number, f.bill_to_duns, f.ship_to_duns, f.candidates, f.options, f.status, f.decision, "
                 "f.decision_customer, f.note, u.display_name AS decided_by, f.decided_at, f.applied_at, f.created_at")

    @app.get("/api/files/issues")
    def file_issues(state: str = "open", user: User = Depends(get_user), conn=Depends(get_conn)):
        """Files the router or the document check could not place. Metadata only, never file contents."""
        _require(user, "EDI_IT", "ADMIN")
        where = {"open": "f.status IN ('OPEN','DECIDED','WAITING_FOR_RESEND')",
                 "done": "f.status IN ('ASSIGNED','RETRIED','REJECTED')", "all": "true"}.get(state)
        if where is None:
            raise HTTPException(422, "state must be open, done or all")
        with scoped(conn, "app_api", []) as cur:
            cur.execute(f"SELECT {FILE_COLS} FROM ops.file_issues f LEFT JOIN iam.users u ON u.user_id = f.decided_by "  # noqa: S608 (where: a fixed clause chosen by key)
                        f"WHERE {where} ORDER BY f.status = 'WAITING_FOR_RESEND', f.created_at LIMIT 500")
            return _json(cur.fetchall())

    @app.post("/api/files/issues/{issue_id}/decide")
    def decide_file(issue_id: str, body: FileDecisionIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """A person decides what happens to a file nobody could place. Carried out at once when possible."""
        _require(user, "EDI_IT", "ADMIN")
        with scoped(conn, "app_api", []) as cur:
            cur.execute("SELECT status, options, candidates FROM ops.file_issues WHERE issue_id = %s", (issue_id,))
            row = cur.fetchone()
            if row is None:
                raise HTTPException(404, "no such file issue")
            if row["status"] not in ("OPEN", "WAITING_FOR_RESEND"):
                raise HTTPException(409, f"already {row['status'].lower().replace('_', ' ')}")
            if body.decision not in row["options"]:
                raise HTTPException(422, f"{body.decision} is not an option for this file")
            if body.decision == "ASSIGN_CUSTOMER" and body.customer_id not in {c["customer_id"] for c in
                                                                               row["candidates"]}:
                raise HTTPException(422, "choose one of this trading partner's customers")
            cur.execute("UPDATE ops.file_issues SET status = 'DECIDED', decision = %s, decision_customer = %s, "
                        "note = %s, decided_by = %s, decided_at = now(), updated_at = now() WHERE issue_id = %s",
                        (body.decision, body.customer_id if body.decision == "ASSIGN_CUSTOMER" else None, body.note,
                         user.user_id, issue_id))
            audit.append(cur, actor_type="USER", actor_id=str(user.user_id), action="FILE_ISSUE_DECIDED",
                         entity_type="file_issue", entity_id=issue_id,
                         details={"decision": body.decision, "customer": body.customer_id})
        try:
            status = s.router.apply_decision(issue_id, body.decision, customer_id=body.customer_id,
                                             decided_by=user.email, note=body.note)
        except (LookupError, ValueError, OSError) as e:
            # recorded as decided; the loader tries again and hands it back to a person if it still fails
            return {"status": "DECIDED", "message": f"Recorded. It could not be carried out yet ({e}); the next "
                                                    "load run will try again."}
        with scoped(conn, "app_api", []) as cur:
            cur.execute("UPDATE ops.file_issues SET status = %s, applied_at = now(), updated_at = now() "
                        "WHERE issue_id = %s", (status, issue_id))
        return {"status": status, "message": {
            "ASSIGNED": "Filed under the customer. It becomes a case at the next load run.",
            "RETRIED": "Moved back to the landing folder; it is routed again at the next load run.",
            "WAITING_FOR_RESEND": "Kept in quarantine until the file is resent.",
            "REJECTED": "Kept out of processing."}[status]}

    # ---- people and access (ADMIN). Roles are read here and changed only in Keycloak. ------------------------
    def _customer_names(conn) -> dict[str, str]:
        with scoped(conn, "app_api", []) as cur:
            cur.execute("SELECT customer_id, name FROM iam.customer_directory()")
            return {r["customer_id"]: r["name"] for r in cur.fetchall()}

    @app.get("/api/admin/users")
    def admin_users(user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "ADMIN")
        from edi_price.iam.keycloak import DirectoryUnavailable
        names = _customer_names(conn)
        with scoped(conn, "app_api", []) as cur:
            cur.execute("SELECT u.user_id, u.email, u.display_name, u.is_active, u.last_seen_at, u.created_at, "
                        "u.external_sub, u.external_sub LIKE 'pending:%%' AS pending, "
                        "coalesce(array_agg(DISTINCT r.role_code) FILTER (WHERE r.role_code IS NOT NULL), '{}') AS roles, "
                        "coalesce(array_agg(DISTINCT c.customer_id) FILTER (WHERE c.customer_id IS NOT NULL), '{}') "
                        "AS assigned FROM iam.users u LEFT JOIN iam.user_roles r ON r.user_id = u.user_id "
                        "LEFT JOIN iam.user_customers c ON c.user_id = u.user_id GROUP BY u.user_id "
                        "ORDER BY u.display_name")
            rows = cur.fetchall()
            cur.execute("SELECT role_code FROM iam.roles WHERE all_customers")
            all_roles = {r["role_code"] for r in cur.fetchall()}
        d, problem = s.directory, None
        for r in rows:
            r["roles_from"] = "last_sign_in"
            r["keycloak_url"] = None
            if d is not None:                     # people not signed in yet too: the role they will arrive with
                try:
                    live = d.access(r["email"])
                except DirectoryUnavailable as e:
                    d, problem = None, str(e)
                else:
                    if live is not None:
                        r.update(roles=sorted(live.roles), keycloak_enabled=live.enabled, roles_from="keycloak",
                                 keycloak_url=d.console_url(live.keycloak_id))
            r["all_customers"] = bool(set(r["roles"]) & all_roles)
            r["assigned"] = [{"customer_id": c, "name": names.get(c, c)} for c in sorted(r["assigned"])]
            r.pop("external_sub")
        return _json({"people": rows, "customers": [{"customer_id": k, "name": v} for k, v in names.items()],
                      "directory": "keycloak" if s.directory else "not configured", "directory_problem": problem})

    def _person(cur, user_id: uuid.UUID) -> dict:
        cur.execute("SELECT user_id, email, is_active FROM iam.users WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        if row is None:
            raise HTTPException(404, "no such person")
        return row

    @app.put("/api/admin/users/{user_id}/customers")
    def admin_set_customers(user_id: uuid.UUID, body: CustomersIn, user: User = Depends(get_user),
                            conn=Depends(get_conn)):
        _require(user, "ADMIN")
        names = _customer_names(conn)
        unknown = sorted(set(body.customer_ids) - set(names))
        if unknown:
            raise HTTPException(422, f"unknown customers: {', '.join(unknown)}")
        with scoped(conn, "app_api", []) as cur:
            _person(cur, user_id)
            cur.execute("SELECT customer_id FROM iam.user_customers WHERE user_id = %s", (user_id,))
            before = {r["customer_id"] for r in cur.fetchall()}
            after = set(body.customer_ids)
            if before == after:
                return {"changed": False}
            cur.execute("DELETE FROM iam.user_customers WHERE user_id = %s AND NOT (customer_id = ANY(%s))",
                        (user_id, sorted(after)))
            cur.execute("INSERT INTO iam.user_customers (user_id, customer_id) SELECT %s, unnest(%s::text[]) "
                        "ON CONFLICT DO NOTHING", (user_id, sorted(after - before)))
            audit.append(cur, actor_type="USER", actor_id=str(user.user_id), action="ACCESS_CUSTOMERS_CHANGED",
                         entity_type="user", entity_id=user_id,
                         details={"added": sorted(after - before), "removed": sorted(before - after),
                                  "note": body.note})
        return {"changed": True, "added": sorted(after - before), "removed": sorted(before - after)}

    @app.post("/api/admin/users/{user_id}/access")
    def admin_set_access(user_id: uuid.UUID, body: AccessIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """Turn a person's access to this application off or on. Their Keycloak account is not touched."""
        _require(user, "ADMIN")
        if user_id == user.user_id and not body.active:
            raise HTTPException(409, "you cannot turn off your own access; ask another admin")
        with scoped(conn, "app_api", []) as cur:
            p = _person(cur, user_id)
            if p["is_active"] == body.active:
                return {"changed": False}
            cur.execute("UPDATE iam.users SET is_active = %s WHERE user_id = %s", (body.active, user_id))
            audit.append(cur, actor_type="USER", actor_id=str(user.user_id),
                         action="ACCESS_ENABLED" if body.active else "ACCESS_DISABLED", entity_type="user",
                         entity_id=user_id, details={"note": body.note})
        return {"changed": True}

    @app.post("/api/admin/users")
    def admin_add_person(body: PersonIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        """Add someone before their first sign-in, with their customers; roles still come from Keycloak."""
        _require(user, "ADMIN")
        names = _customer_names(conn)
        unknown = sorted(set(body.customer_ids) - set(names))
        if unknown:
            raise HTTPException(422, f"unknown customers: {', '.join(unknown)}")
        email = body.email.strip().lower()
        with scoped(conn, "app_api", []) as cur:
            cur.execute("SELECT 1 FROM iam.users WHERE lower(email) = %s", (email,))
            if cur.fetchone():
                raise HTTPException(409, "this person is already listed")
            cur.execute("INSERT INTO iam.users (external_sub, email, display_name) VALUES (%s,%s,%s) "
                        "RETURNING user_id", (f"pending:{email}", email, body.name))
            uid = cur.fetchone()["user_id"]
            cur.execute("INSERT INTO iam.user_customers (user_id, customer_id) SELECT %s, unnest(%s::text[])",
                        (uid, sorted(set(body.customer_ids))))
            audit.append(cur, actor_type="USER", actor_id=str(user.user_id), action="ACCESS_PERSON_ADDED",
                         entity_type="user", entity_id=uid,
                         details={"customers": sorted(set(body.customer_ids)), "note": body.note})
        return _json({"user_id": uid})

    @app.get("/api/admin/access-review")
    def access_review(user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "ADMIN")
        from edi_price.iam.access_review import build
        report = build(conn, s.directory)
        with scoped(conn, "app_api", []) as cur:
            cur.execute("SELECT r.period, r.flags, r.note, r.confirmed_at, u.display_name AS confirmed_by "
                        "FROM ops.access_reviews r JOIN iam.users u ON u.user_id = r.confirmed_by "
                        "ORDER BY r.confirmed_at DESC LIMIT 12")
            report["history"] = cur.fetchall()
        report["due"] = not any(h["period"] == report["period"] for h in report["history"])
        return _json(report)

    @app.post("/api/admin/access-review/confirm")
    def confirm_access_review(body: NoteIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "ADMIN")
        from edi_price.iam.access_review import build
        report = build(conn, s.directory)
        with scoped(conn, "app_api", []) as cur:
            cur.execute("INSERT INTO ops.access_reviews (period, snapshot, flags, note, confirmed_by) "
                        "VALUES (%s,%s::jsonb,%s,%s,%s) RETURNING review_id",
                        (report["period"], json.dumps(report, default=str), len(report["flags"]), body.note,
                         user.user_id))
            rid = cur.fetchone()["review_id"]
            audit.append(cur, actor_type="USER", actor_id=str(user.user_id), action="ACCESS_REVIEW_CONFIRMED",
                         entity_type="access_review", entity_id=rid,
                         details={"period": report["period"], "flags": len(report["flags"]), "note": body.note})
        return _json({"review_id": rid, "period": report["period"], "flags": len(report["flags"])})

    @app.get("/api/admin/alerts")
    def admin_alerts(user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "ADMIN")
        with scoped(conn, "app_api", []) as cur:
            cur.execute("SELECT alert_id, source, message, detail, status, created_at FROM ops.system_alerts "
                        "WHERE status = 'OPEN' ORDER BY created_at DESC LIMIT 50")
            return _json(cur.fetchall())

    @app.post("/api/admin/alerts/{alert_id}/acknowledge")
    def acknowledge_alert(alert_id: uuid.UUID, body: NoteIn, user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "ADMIN")
        with scoped(conn, "app_api", []) as cur:
            cur.execute("UPDATE ops.system_alerts SET status = 'ACKNOWLEDGED', note = %s, acknowledged_by = %s, "
                        "acknowledged_at = now() WHERE alert_id = %s AND status = 'OPEN' RETURNING alert_id",
                        (body.note, user.user_id, alert_id))
            if cur.fetchone() is None:
                raise HTTPException(404, "no open alert with that id")
            audit.append(cur, actor_type="USER", actor_id=str(user.user_id), action="ALERT_ACKNOWLEDGED",
                         entity_type="system_alert", entity_id=alert_id, details={"note": body.note})
        return {"acknowledged": True}

    @app.get("/api/memory")
    def memory(status: str | None = None, user: User = Depends(get_user), conn=Depends(get_conn)):
        with scoped(conn, "app_api", user.customers) as cur:
            cur.execute("SELECT m.memory_id, m.customer_id, cu.name AS customer_name, m.memory_type, m.content, "  # noqa: S608 (status is a parameter)
                        "m.status, m.valid_from, m.valid_to, m.source_case_id, m.approved_at, u.display_name AS "
                        "approved_by FROM memory.memory_items m JOIN master.customers cu ON cu.customer_id = "
                        "m.customer_id LEFT JOIN iam.users u ON u.user_id = m.approved_by "
                        + ("WHERE m.status = %s " if status else "") + "ORDER BY m.created_at DESC LIMIT 200",
                        (status,) if status else ())
            return _json(cur.fetchall())

    @app.post("/api/memory")
    def propose_memory(body: MemoryIn, customer_id: str, user: User = Depends(get_user), conn=Depends(get_conn)):
        """Propose a fact about a customer. It is used only after a WRITE_MEMORY approval."""
        if customer_id not in user.customers:
            raise HTTPException(404, "customer not found")
        with scoped(conn, "app_api", [customer_id]) as cur:
            cur.execute("INSERT INTO memory.memory_items (customer_id, memory_type, content, source_case_id, "
                        "valid_from, status) VALUES (%s,%s,%s,%s,%s,'PROPOSED') RETURNING memory_id",
                        (customer_id, body.memory_type, body.content, body.source_case_id, body.valid_from))
            mid = cur.fetchone()["memory_id"]
            audit.append(cur, actor_type="USER", actor_id=user.email, action="MEMORY_PROPOSED", entity_type="memory",
                         entity_id=mid, customer_id=customer_id, details={"content": body.content})
        return {"memory_id": str(mid), "status": "PROPOSED"}

    @app.post("/api/memory/{memory_id}/approve")
    def approve_memory(memory_id: uuid.UUID, user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "PRICING_MGR", "EDI_IT", "ADMIN")
        m = _memory_row(conn, user, memory_id)
        if m["status"] != "PROPOSED":
            raise HTTPException(409, f"memory is {m['status']}")
        acts = _actions(conn, user)
        with scoped(conn, "app_api", [m["customer_id"]]) as cur:
            token = acts.approve(user=user.sub, roles=user.roles, action_type="WRITE_MEMORY", target_id=memory_id,
                                 customer_id=m["customer_id"])
        with scoped(conn, "svc_action", [m["customer_id"]]) as cur:
            acts.store.use_token(token_hash(token), "WRITE_MEMORY", memory_id, datetime.now(UTC))
            cur.execute("UPDATE memory.memory_items SET status = 'ACTIVE', approved_by = %s, approved_at = now() "
                        "WHERE memory_id = %s", (user.user_id, memory_id))
            audit.append(cur, actor_type="USER", actor_id=user.email, action="MEMORY_APPROVED", entity_type="memory",
                         entity_id=memory_id, customer_id=m["customer_id"], details={})
        ACTIONS.labels("WRITE_MEMORY").inc()
        return {"status": "ACTIVE"}

    @app.post("/api/memory/{memory_id}/retire")
    def retire_memory(memory_id: uuid.UUID, user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "PRICING_MGR", "EDI_IT", "ADMIN")
        m = _memory_row(conn, user, memory_id)
        with scoped(conn, "app_api", [m["customer_id"]]) as cur:
            cur.execute("UPDATE memory.memory_items SET status = 'RETIRED', valid_to = current_date "
                        "WHERE memory_id = %s", (memory_id,))
            audit.append(cur, actor_type="USER", actor_id=user.email, action="MEMORY_RETIRED", entity_type="memory",
                         entity_id=memory_id, customer_id=m["customer_id"], details={})
        return {"status": "RETIRED"}

    @app.get("/api/audit/verify")
    def verify_audit(user: User = Depends(get_user), conn=Depends(get_conn)):
        _require(user, "ADMIN")
        with scoped(conn, "app_api", []) as cur:
            broken = audit.verify_chain(cur)
        return {"intact": broken is None, "first_broken_id": broken}

    return app


def _evidence_view(s: Settings, ref: dict, customer_id: str) -> dict:
    """The cited document's title and passage, so the reviewer can read the evidence (same customer or common)."""
    try:
        doc = s.index.docs.get(uuid.UUID(ref["doc_id"]))
        item = s.index._by_chunk.get(uuid.UUID(ref["chunk_id"]))
    except (ValueError, KeyError, AttributeError):
        doc, item = None, None
    if doc is None or doc.customer_id not in (None, customer_id):
        return {**ref, "title": "Document not available", "text": None}
    text = item.chunk.content if item else None
    return {**ref, "title": doc.title, "doc_key": doc.doc_key,
            "text": text[:600] + ("…" if text and len(text) > 600 else "") if text else None}


def _partner_of(conn, customer_id: str) -> str | None:
    with scoped(conn, "app_api", [customer_id]) as cur:
        cur.execute("SELECT partner_id FROM master.customers WHERE customer_id = %s", (customer_id,))
        r = cur.fetchone()
    return r["partner_id"] if r else None


def _memory_row(conn, user: User, memory_id: uuid.UUID) -> dict:
    with scoped(conn, "app_api", user.customers) as cur:
        cur.execute("SELECT * FROM memory.memory_items WHERE memory_id = %s", (memory_id,))
        m = cur.fetchone()
    if m is None:
        raise HTTPException(404, "memory item not found")
    return m


def _draft_and_case(conn, user: User, s: Settings, draft_id: uuid.UUID):
    with scoped(conn, "app_api", user.customers) as cur:
        cur.execute("SELECT * FROM outbound.email_drafts WHERE draft_id = %s", (draft_id,))
        d = cur.fetchone()
    if d is None:
        raise HTTPException(404, "draft not found")
    partner = s.partners.get(_partner_of(conn, d["customer_id"]))
    with scoped(conn, "agent_comms", [d["customer_id"]]) as cur:
        case = approved_case_from_view(cur, d["case_id"], d["reviewer_note"] or "",
                                       bool(partner and partner.ack_855.accepts_price_change_status),
                                       s.other_customers(d["customer_id"]))
    return d, case



def main() -> None:
    import uvicorn

    from edi_price.llm.provider import load_dotenv
    load_dotenv()
    app = create_app()
    s: Settings = app.state.settings

    def warm() -> None:     # load documents and price sheets now, not on the first reviewer's click
        with s.lock, span("api.warm_up"):        # agent runs wait for it instead of loading twice
            _ = s.index, s.price_store
    threading.Thread(target=warm, daemon=True).start()
    uvicorn.run(app, host=os.environ.get("API_HOST", "127.0.0.1"), port=int(os.environ.get("API_PORT",
                                                                                                    "8000")))
