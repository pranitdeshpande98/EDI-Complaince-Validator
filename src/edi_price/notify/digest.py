"""Daily digest: one morning e-mail per reviewer with what needs them today.

Each person's digest is read as app_api with that person's customers, the same row-level security as the
dashboard, so it can never list another customer. Sections follow the person's roles as of their last
sign-in (iam.user_roles) and the role limits table: you only see work you are allowed to do.
One digest per person per day; rerunning the job sends nothing twice. Nothing here acts on a case.

    uv run edi-price-digest --dry-run          # print instead of sending
    uv run edi-price-digest                    # Mailpit when SMTP_HOST is set, else .eml files in data/outbox
"""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from edi_price.actions.service import Mailer, default_mailer
from edi_price.obs.tracing import span
from edi_price.paths import data_dir
from edi_price.store import audit
from edi_price.store.db import connect, scoped

TOP = 5                          # items listed per section; the rest are counted


@dataclass
class Item:
    case_id: str
    customer: str
    po: str | None
    usd: Decimal
    ship: date | None
    note: str


@dataclass
class Section:
    key: str
    title: str
    items: list[Item] = field(default_factory=list)
    total: int = 0
    usd: Decimal = Decimal(0)


@dataclass
class Person:
    user_id: str
    email: str
    name: str
    roles: set[str]
    customers: list[str]


def people(conn, only_email: str | None = None) -> list[Person]:
    with scoped(conn, "svc_notify", []) as cur:
        cur.execute("SELECT u.user_id, u.email, u.display_name, "
                    "coalesce(array_agg(DISTINCT r.role_code) FILTER (WHERE r.role_code IS NOT NULL), '{}') AS roles, "
                    "coalesce(array_agg(DISTINCT c.customer_id) FILTER (WHERE c.customer_id IS NOT NULL), '{}') AS cust "
                    "FROM iam.users u LEFT JOIN iam.user_roles r ON r.user_id = u.user_id "
                    "LEFT JOIN iam.user_customers c ON c.user_id = u.user_id "
                    "WHERE u.is_active AND u.external_sub NOT LIKE 'pending:%%' AND (%s::text IS NULL OR u.email = %s) "
                    "GROUP BY u.user_id ORDER BY u.email", (only_email, only_email))
        return [Person(str(r["user_id"]), r["email"], r["display_name"], set(r["roles"]), sorted(r["cust"]))
                for r in cur.fetchall()]


def _section(cur, key: str, title: str, sql: str, args: tuple, note, by_money: bool = False) -> Section:
    order = "x.usd DESC NULLS LAST, x.ship NULLS LAST" if by_money else "x.ship NULLS LAST, x.usd DESC NULLS LAST"
    cur.execute(f"SELECT count(*) OVER () AS total, sum(x.usd) OVER () AS total_usd, x.* FROM ({sql}) x "
                f"ORDER BY {order} LIMIT {TOP}", args)
    rows = cur.fetchall()
    s = Section(key, title, total=rows[0]["total"] if rows else 0,
                usd=Decimal(rows[0]["total_usd"] or 0) if rows else Decimal(0))
    s.items = [Item(str(r["case_id"]) if r["case_id"] else "", r["customer"], r["po"], Decimal(r["usd"] or 0), r["ship"], note(r))
               for r in rows]
    return s


CASE_COLS = ("c.case_id, cu.name AS customer, c.po_number AS po, coalesce(c.amount_at_stake, 0) AS usd, "
             "c.requested_ship_date AS ship")
CASE_JOIN = "cases.cases c JOIN master.customers cu ON cu.customer_id = c.customer_id"


def collect(conn, p: Person) -> list[Section]:
    """What needs this person today, as the dashboard would show it to them."""
    with scoped(conn, "app_api", p.customers) as cur:
        cur.execute("SELECT DISTINCT action_type FROM iam.role_limits WHERE role_code = ANY(%s)", (sorted(p.roles),))
        can = {r["action_type"] for r in cur.fetchall()}
        out = [_section(cur, "questions", "Questions waiting for your answer",
                        f"SELECT {CASE_COLS}, q.question_text FROM hitl.questions q JOIN cases.cases c ON "
                        f"c.case_id = q.case_id JOIN master.customers cu ON cu.customer_id = c.customer_id "
                        f"WHERE q.status = 'OPEN' AND q.required_role = ANY(%s)", (sorted(p.roles),),
                        lambda r: r["question_text"])]
        if "PRICE_CONCLUSION" in can:
            out.append(_section(cur, "conclusions", "Conclusions to approve",
                                f"SELECT {CASE_COLS} FROM {CASE_JOIN} WHERE c.status = 'READY_FOR_REVIEW'", (),
                                lambda r: "The analysis is ready for your review"))
        if "SEND_EMAIL" in can:
            out.append(_section(cur, "drafts", "Customer e-mails ready to send",
                                f"SELECT DISTINCT ON (c.case_id) {CASE_COLS}, d.subject FROM outbound.email_drafts d "
                                f"JOIN {CASE_JOIN} ON c.case_id = d.case_id WHERE d.status IN ('DRAFT','PASSED_JUDGE') "
                                f"AND c.status NOT IN ('SENT','CLOSED','SUPERSEDED')", (),
                                lambda r: f"Draft: {r['subject']}"))
        if "CLEAR_INVOICE" in can:
            out.append(_section(cur, "billing", "Before the next billing run",
                                f"SELECT {CASE_COLS} FROM {CASE_JOIN} WHERE c.case_type = 'BILLING_CHECK' "
                                f"AND c.status NOT IN ('CLOSED','SUPERSEDED')", (),
                                lambda r: "SAP would invoice above the customer's price", by_money=True))
        if p.roles & {"EDI_IT", "ADMIN"}:
            out.append(_section(cur, "files", "Files waiting for your decision",
                                "SELECT NULL::uuid AS case_id, coalesce(partner_name, 'Unknown sender') AS customer, "
                                "po_number AS po, 0::numeric AS usd, NULL::date AS ship, reason, file_name "
                                "FROM ops.file_issues WHERE status = 'OPEN'", (),
                                lambda r: f"{r['reason']} ({r['file_name']})"))
        if "WRITE_MEMORY" in can:
            out.append(_section(cur, "memory", "Lessons waiting for approval",
                                "SELECT m.source_case_id AS case_id, cu.name AS customer, NULL::text AS po, "
                                "0::numeric AS usd, NULL::date AS ship, m.content FROM memory.memory_items m "
                                "JOIN master.customers cu ON cu.customer_id = m.customer_id "
                                "WHERE m.status = 'PROPOSED'", (), lambda r: r["content"]))
    return [s for s in out if s.total]


def usd(v: Decimal) -> str:
    return f"${v:,.2f}"


def _when(d: date, today: date) -> str:
    day = d.strftime("%b %d").replace(" 0", " ")
    if d < today:
        return f"shipped {day}"
    return f"ships {day}" + (" (within 2 days)" if d <= today + timedelta(days=2) else "")


def render(p: Person, sections: list[Section], dashboard: str, today: date) -> tuple[str, str]:
    first = p.name.split()[0] if p.name else "there"
    work = [s for s in sections if s.key != "billing"]
    billing = next((s for s in sections if s.key == "billing"), None)
    things = sum(s.total for s in work)
    subject_parts, opening = [], []
    if things:
        subject_parts.append(f"{things} item{'s' if things != 1 else ''} for you")
        opening.append(f"{things} item{'s' if things != 1 else ''} need{'s' if things == 1 else ''} you today")
    if billing:
        subject_parts.append(f"{usd(billing.usd)} at risk before billing")
        opening.append(f"SAP's next billing run could invoice {billing.total} order{'s' if billing.total != 1 else ''} "
                       f"{usd(billing.usd)} above the customer's price")
    subject = "EDI prices today: " + ", ".join(subject_parts)
    lines = [f"Good morning {first},", "", " and ".join(opening) + ".", ""]
    for s in work + ([billing] if billing else []):
        if s.key == "billing":
            lines.append(f"{s.title}: {s.total} order{'s' if s.total != 1 else ''}, {usd(s.usd)} at risk")
        else:
            lines.append(f"{s.title}: {s.total}")
        if s.total > len(s.items):
            lines.append(f"The {len(s.items)} " + ("largest:" if s.key == "billing" else "most urgent:"))
        for it in s.items:
            head = it.customer + (f", PO {it.po}" if it.po else "")
            tail = ([usd(it.usd)] if it.usd else []) + ([_when(it.ship, today)] if it.ship else [])
            note = it.note if len(it.note) <= 140 else it.note[:137] + "..."
            lines += [f"  - {head}" + (f": {', '.join(tail)}" if tail else ""), f"    {note}"]
            if it.case_id:
                lines.append(f"    {dashboard}/cases/{it.case_id}")
            elif s.key == "files":
                lines.append(f"    {dashboard}/files")
        lines.append("")
    n = len(p.customers)
    lines += [f"Open the dashboard: {dashboard}/", "",
              f"You get this e-mail because you review EDI prices for {n} customer{'s' if n != 1 else ''}. "
              "It lists only those customers and only work your role can do. Nothing has been sent or approved "
              "on your behalf."]
    return subject, "\n".join(lines)


@dataclass
class DigestResult:
    sent: list[str] = field(default_factory=list)
    skipped_nothing: list[str] = field(default_factory=list)
    skipped_already: list[str] = field(default_factory=list)


def run_digest(conn, mailer: Mailer, *, today: date | None = None, dashboard: str = "http://localhost:3000",
               only_email: str | None = None, dry_run: bool = False, echo=print) -> DigestResult:
    today = today or datetime.now(UTC).date()
    res = DigestResult()
    for p in people(conn, only_email):
        with span("digest.person", {"digest.date": str(today)}) as sp:
            sections = collect(conn, p) if p.roles and p.customers else []
            sp.set_attribute("digest.sections", len(sections))
            if not sections:
                res.skipped_nothing.append(p.email)
                continue
            subject, body = render(p, sections, dashboard.rstrip("/"), today)
            if dry_run:
                echo(f"To: {p.email}\nSubject: {subject}\n\n{body}\n{'-' * 72}")
                res.sent.append(p.email)
                continue
            summary = {s.key: {"count": s.total, "usd": str(s.usd)} for s in sections}
            with scoped(conn, "svc_notify", []) as cur:
                cur.execute("INSERT INTO ops.digests (user_id, digest_date, summary) VALUES (%s,%s,%s::jsonb) "
                            "ON CONFLICT DO NOTHING RETURNING user_id", (p.user_id, today, json.dumps(summary)))
                if cur.fetchone() is None:
                    res.skipped_already.append(p.email)
                    continue
                # sent inside the transaction: if the mail server refuses, the row is rolled back and a rerun retries
                mailer.send(p.email, subject, body, f"digest-{p.user_id}-{today}")
                audit.append(cur, actor_type="SERVICE", actor_id="digest", action="DIGEST_SENT", entity_type="user",
                             entity_id=p.user_id, details={"date": today, **summary})
            res.sent.append(p.email)
    return res


def main() -> None:
    from edi_price.llm.provider import load_dotenv
    from edi_price.obs.tracing import setup_tracing
    load_dotenv()
    setup_tracing("edi-price-digest")
    ap = argparse.ArgumentParser(description="Send each reviewer their daily digest e-mail.")
    ap.add_argument("--date", type=date.fromisoformat, default=None, help="digest date (default: today, UTC)")
    ap.add_argument("--user", default=None, help="only this e-mail address")
    ap.add_argument("--dashboard", default=os.environ.get("DASHBOARD_URL", "http://localhost:3000"))
    ap.add_argument("--dry-run", action="store_true", help="print the e-mails instead of sending them")
    a = ap.parse_args()
    conn = connect()
    try:
        res = run_digest(conn, default_mailer(data_dir()), today=a.date,
                         dashboard=a.dashboard, only_email=a.user, dry_run=a.dry_run)
    finally:
        conn.close()
    print(json.dumps({"sent": len(res.sent), "nothing_to_send": len(res.skipped_nothing),
                      "already_sent_today": len(res.skipped_already)}, indent=2))
