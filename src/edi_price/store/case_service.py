"""Case service: runs the root-cause workflow for one case and stores the outcome (the online side).

- analyze(): reads the case's main line (its stored agent input), runs analyze -> judge -> triage with the
  Postgres checkpointer (one thread per case), and stores the diagnosis, verdict, agent runs and any question.
- answer(): records a person's answer. An agent question resumes the graph from its saved point (even after
  a restart: the state lives in Postgres); a pipeline question just closes.
- Approved long-term memory for the case's customer is read under the agent's role (row-level security).
Every step is audited. Nothing here sends, approves or writes memory: those go through the action service.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row

from edi_price.agents.context import case_input_from_json
from edi_price.agents.workflow import Deps, build_graph, pending_question, resume, start
from edi_price.evidence.index import EvidenceIndex
from edi_price.llm.provider import LLMConfig, LLMProvider
from edi_price.obs.tracing import current_trace_id, span
from edi_price.pricing.store import PriceStore
from edi_price.store import audit
from edi_price.store.db import dsn, scoped


def checkpointer(url: str | None = None) -> tuple[PostgresSaver, psycopg.Connection]:
    """LangGraph checkpointer in the `graph` schema, connected as svc_orchestrator."""
    conn = psycopg.connect((url or dsn()).replace("+psycopg", ""), autocommit=True, prepare_threshold=0, row_factory=dict_row,
                           options="-c search_path=graph -c role=svc_orchestrator")
    saver = PostgresSaver(conn)
    saver.setup()
    return saver, conn


@dataclass
class CaseService:
    conn: psycopg.Connection
    index: EvidenceIndex
    store: PriceStore
    provider: LLMProvider
    llm: LLMConfig
    saver: PostgresSaver

    # ---- reads under the orchestrator role, scoped to one customer --------------------------------------------
    def _case(self, cur, case_id: uuid.UUID) -> dict:
        cur.execute("SELECT * FROM cases.cases WHERE case_id = %s", (case_id,))
        c = cur.fetchone()
        if c is None:
            raise LookupError("case not found for this customer")
        return c

    def _main_line(self, cur, case_id: uuid.UUID) -> dict | None:
        cur.execute("SELECT * FROM cases.case_lines WHERE case_id = %s AND agent_input IS NOT NULL "
                    "ORDER BY amount_at_stake DESC NULLS LAST, line_no LIMIT 1", (case_id,))
        return cur.fetchone()

    def _memory(self, customer_id: str, on: date) -> list[dict]:
        with scoped(self.conn, "agent_root_cause", [customer_id]) as cur:
            cur.execute("SELECT memory_type, content, valid_from, approved_at FROM memory.memory_items "
                        "WHERE customer_id = %s AND status = 'ACTIVE' AND (valid_from IS NULL OR valid_from <= %s) "
                        "AND (valid_to IS NULL OR valid_to >= %s) ORDER BY approved_at DESC LIMIT 50",
                        (customer_id, on, on))
            return [{**r, "valid_from": str(r["valid_from"]) if r["valid_from"] else None,
                     "approved_at": str(r["approved_at"]) if r["approved_at"] else None} for r in cur.fetchall()]

    def _graph(self, line: dict, customer_id: str):
        case_input = case_input_from_json(line["agent_input"])
        deps = Deps(case=case_input, index=self.index, store=self.store, provider=self.provider, llm=self.llm,
                    case_line_id=line["case_line_id"], memory=self._memory(customer_id, case_input.po_date))
        return build_graph(deps, checkpointer=self.saver), deps

    # ---- actions ------------------------------------------------------------------------------------------------
    def analyze(self, case_id: uuid.UUID, customer_id: str, actor: str) -> dict:
        with span("case.analyze", {"case_id": str(case_id), "customer_id": customer_id}) as sp:
            out = self._analyze(case_id, customer_id, actor)
            sp.set_attribute("status", out["status"])
            return out

    def _analyze(self, case_id: uuid.UUID, customer_id: str, actor: str) -> dict:
        with scoped(self.conn, "svc_orchestrator", [customer_id]) as cur:
            case, line = self._case(cur, case_id), self._main_line(cur, case_id)
            if line is None:
                raise ValueError("this case has no line the agent can analyse (pipeline escalation only)")
            if case["status"] not in ("NEW", "ERROR", "WAITING_FOR_LLM", "READY_FOR_REVIEW"):
                raise ValueError(f"case is {case['status']}; it cannot be analysed now")
            self._move(cur, case, "ANALYZING", "AGENT", "root_cause", f"analysis requested by {actor}")
        graph, deps = self._graph(line, customer_id)
        thread = f"{case['graph_thread_id']}:{uuid.uuid4().hex[:8]}"   # a fresh run; answers resume this thread
        deps.case.case_ref = thread
        _, config, out = start(deps, graph)
        return self._persist(case_id, customer_id, line, out, thread, actor)

    def answer(self, question_id: uuid.UUID, customer_id: str, user_id: uuid.UUID, user: str, choice: str | None,
               note: str | None) -> dict:
        with scoped(self.conn, "app_api", [customer_id]) as cur:
            cur.execute("SELECT * FROM hitl.questions WHERE question_id = %s AND status = 'OPEN'", (question_id,))
            q = cur.fetchone()
            if q is None:
                raise LookupError("no open question with this id for your customers")
            cur.execute("INSERT INTO hitl.answers (question_id, customer_id, user_id, choice, note) "
                        "VALUES (%s,%s,%s,%s,%s)", (question_id, customer_id, user_id, choice, note))
            cur.execute("UPDATE hitl.questions SET status = 'ANSWERED' WHERE question_id = %s", (question_id,))
            audit.append(cur, actor_type="USER", actor_id=user, action="QUESTION_ANSWERED", entity_type="question",
                         entity_id=question_id, customer_id=customer_id, details={"choice": choice, "note": note})
        if q["asked_by"] != "ROOT_CAUSE":
            with scoped(self.conn, "svc_orchestrator", [customer_id]) as cur:
                case = self._case(cur, q["case_id"])
                cur.execute("SELECT count(*) AS n FROM hitl.questions WHERE case_id = %s AND status = 'OPEN'",
                            (q["case_id"],))
                if cur.fetchone()["n"] == 0 and case["status"] == "ESCALATED":
                    self._move(cur, case, "READY_FOR_REVIEW", "USER", user, "pipeline question answered")
            return {"case_id": str(q["case_id"]), "resumed": False}
        with scoped(self.conn, "svc_orchestrator", [customer_id]) as cur:
            case, line = self._case(cur, q["case_id"]), None
            cur.execute("SELECT detail FROM cases.diagnoses WHERE case_id = %s ORDER BY created_at DESC LIMIT 1",
                        (q["case_id"],))
            d = cur.fetchone()
            thread = (d or {}).get("detail", {}).get("thread")
            cur.execute("SELECT * FROM cases.case_lines WHERE case_line_id = %s",
                        ((d or {}).get("detail", {}).get("case_line_id"),))
            line = cur.fetchone()
            self._move(cur, case, "ANALYZING", "USER", user, "answer received; resuming")
        graph, deps = self._graph(line, customer_id)
        out = resume(graph, {"configurable": {"thread_id": thread}},
                     {"question": q["question_text"], "choice": choice, "note": note, "answered_by": user})
        return self._persist(q["case_id"], customer_id, line, out, thread, user)

    # ---- persistence ----------------------------------------------------------------------------------------------
    def _persist(self, case_id, customer_id: str, line: dict, out: dict, thread: str, actor: str) -> dict:
        question = pending_question(out)
        status = "AWAITING_HUMAN" if question else out.get("status", "ERROR")
        with scoped(self.conn, "svc_orchestrator", [customer_id]) as cur:
            case = self._case(cur, case_id)
            for r in out.get("runs", [])[-3:]:
                cur.execute("INSERT INTO ops.agent_runs (case_id, customer_id, agent, provider, model, prompt_version, "
                            "input_tokens, output_tokens, cost_usd, latency_ms, status, trace_id) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (case_id, customer_id, r["agent"], self.llm.provider or "baseline", r["model"],
                             r["prompt_version"], r["input_tokens"], r["output_tokens"], r["cost_usd"],
                             r["latency_ms"], "OK" if r["status"] == "OK" else "INVALID_OUTPUT", current_trace_id()))
            diag_id = None
            if out.get("diagnosis"):
                d = out["diagnosis"]
                verdict = (out.get("verdict") or {}).get("verdict")
                cur.execute("INSERT INTO cases.diagnoses (case_id, case_line_id, customer_id, attempt, categories, "
                            "explanation, recommended_action, confidence, status, detail) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING diagnosis_id",
                            (case_id, line["case_line_id"], customer_id, 1 + out.get("revise_count", 0),
                             d["categories"], d["explanation"], d["recommended_action"], d["confidence"],
                             "PASSED_JUDGE" if verdict == "PASS" else "DRAFT",
                             json.dumps({"diagnosis": d, "verdict": out.get("verdict"), "runs": out.get("runs", []),
                                         "thread": thread, "case_line_id": str(line["case_line_id"]),
                                         "history": out.get("history", [])}, default=str)))
                diag_id = cur.fetchone()["diagnosis_id"]
            qid = None
            if question:
                q = question["question"]
                cur.execute("INSERT INTO hitl.questions (case_id, customer_id, asked_by, trigger, question_text, "
                            "options, required_role, status) VALUES (%s,%s,'ROOT_CAUSE',%s,%s,%s,%s,'OPEN') "
                            "RETURNING question_id",
                            (case_id, customer_id, q.get("trigger", "LOW_CONFIDENCE"), q.get("text", ""),
                             json.dumps(q.get("options") or []), q.get("required_role", "SALES_REP")))
                qid = cur.fetchone()["question_id"]
            self._move(cur, case, status, "AGENT", "root_cause", out.get("error") or None)
            audit.append(cur, actor_type="AGENT", actor_id="root_cause", action="CASE_ANALYZED", entity_type="case",
                         entity_id=case_id, customer_id=customer_id,
                         details={"status": status, "diagnosis_id": diag_id, "question_id": qid, "requested_by": actor,
                                  "categories": (out.get("diagnosis") or {}).get("categories")})
        return {"case_id": str(case_id), "status": status, "diagnosis_id": str(diag_id) if diag_id else None,
                "question_id": str(qid) if qid else None, "error": out.get("error")}

    @staticmethod
    def _move(cur, case: dict, to: str, actor_type: str, actor_id: str, reason: str | None) -> None:
        if case["status"] == to:
            return
        cur.execute("UPDATE cases.cases SET status = %s, updated_at = now(), lock_version = lock_version + 1, "
                    "waiting_since = CASE WHEN %s = 'AWAITING_HUMAN' THEN now() ELSE NULL END WHERE case_id = %s",
                    (to, to, case["case_id"]))
        cur.execute("INSERT INTO cases.case_transitions (case_id, customer_id, from_status, to_status, actor_type, "
                    "actor_id, reason) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (case["case_id"], case["customer_id"], case["status"], to, actor_type, actor_id, reason))
        case["status"] = to
