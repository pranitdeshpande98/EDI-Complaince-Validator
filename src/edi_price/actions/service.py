"""Action service: the only code that performs consequential actions, and only with an approval token.

A reviewer's decision in the dashboard becomes an approval. The approval issues a single-use token that
expires (15 minutes by default); only its SHA-256 hash is stored. An action checks the token (right action,
right target, not used, not expired), marks it used atomically, then acts. Nothing is sent automatically:
there is no code path from an agent to `send_email` without a token.

Email goes to Mailpit (SMTP) locally when SMTP_HOST is set, otherwise to .eml files in data/outbox/. Each
send has an idempotency key, so a retried request never sends twice. Before sending, the draft's policy
checks run again (defence in depth) and the contact must still be approved.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import smtplib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from typing import Protocol

ACTIONS = {"PRICE_CONCLUSION", "SEND_EMAIL", "APPROVE_SHEET", "CLEAR_INVOICE", "WRITE_MEMORY", "MARK_MAPPING_ERROR"}

# $ approval limits per role and action (None = unlimited); above TWO_PERSON_USD a second approver is needed
# kept equal to iam.role_limits (migration 0004); the API passes the database's limits when it has them
ROLE_LIMITS: dict[str, dict[str, Decimal | None]] = {
    "SALES_REP": {"SEND_EMAIL": Decimal("5000"), "PRICE_CONCLUSION": Decimal("5000"), "CLEAR_INVOICE": Decimal("1000")},
    "PRICING_MGR": {a: None for a in ACTIONS},
    "AR_ANALYST": {"CLEAR_INVOICE": Decimal("25000"), "PRICE_CONCLUSION": Decimal("25000")},
    "EDI_IT": {"MARK_MAPPING_ERROR": None, "WRITE_MEMORY": None},
    "ADMIN": {"WRITE_MEMORY": None},
}
TWO_PERSON_USD = Decimal("10000")
TOKEN_TTL = timedelta(minutes=15)


class ActionError(PermissionError):
    """Refused action: missing, wrong, used or expired token, limit exceeded, or a policy check failed."""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Approval:
    approval_id: uuid.UUID
    action_type: str
    target_id: uuid.UUID
    customer_id: str
    amount_usd: Decimal | None
    approved_by: str
    second_approver: str | None
    approved_at: datetime


@dataclass
class TokenRow:
    token_hash: str
    approval_id: uuid.UUID
    action_type: str
    target_id: uuid.UUID
    expires_at: datetime
    used_at: datetime | None = None


@dataclass
class OutboxRow:
    outbox_id: uuid.UUID
    draft_id: uuid.UUID
    customer_id: str
    idempotency_key: str
    to_address: str
    status: str
    provider_msg_id: str | None = None
    sent_at: datetime | None = None


class Store(Protocol):
    def add_approval(self, a: Approval, t: TokenRow) -> None: ...
    def use_token(self, h: str, action_type: str, target_id: uuid.UUID, now: datetime) -> Approval: ...
    def outbox_get(self, key: str) -> OutboxRow | None: ...
    def outbox_add(self, row: OutboxRow) -> OutboxRow: ...


@dataclass
class InMemoryStore:
    approvals: dict[uuid.UUID, Approval] = field(default_factory=dict)
    tokens: dict[str, TokenRow] = field(default_factory=dict)
    outbox: dict[str, OutboxRow] = field(default_factory=dict)

    def add_approval(self, a: Approval, t: TokenRow) -> None:
        self.approvals[a.approval_id] = a
        self.tokens[t.token_hash] = t

    def use_token(self, h: str, action_type: str, target_id: uuid.UUID, now: datetime) -> Approval:
        t = self.tokens.get(h)
        if t is None:
            raise ActionError("unknown approval token")
        if t.action_type != action_type or t.target_id != target_id:
            raise ActionError("token was issued for a different action or target")
        if t.used_at is not None:
            raise ActionError("token already used")
        if now >= t.expires_at:
            raise ActionError("token expired")
        t.used_at = now
        return self.approvals[t.approval_id]

    def outbox_get(self, key: str) -> OutboxRow | None:
        return self.outbox.get(key)

    def outbox_add(self, row: OutboxRow) -> OutboxRow:
        if row.idempotency_key in self.outbox:
            return self.outbox[row.idempotency_key]
        self.outbox[row.idempotency_key] = row
        return row


class Mailer(Protocol):
    def send(self, to: str, subject: str, body: str, msg_id: str) -> str: ...


@dataclass
class FileMailer:
    """Writes .eml files: the local default when no SMTP server is configured."""
    folder: Path

    def send(self, to: str, subject: str, body: str, msg_id: str) -> str:
        self.folder.mkdir(parents=True, exist_ok=True)
        m = _message(to, subject, body, msg_id)
        (self.folder / f"{msg_id}.eml").write_bytes(bytes(m))
        return msg_id


@dataclass
class SmtpMailer:
    """Mailpit locally (docker compose: SMTP on 1025, web UI on 8025); SES later."""
    host: str
    port: int = 1025

    def send(self, to: str, subject: str, body: str, msg_id: str) -> str:
        with smtplib.SMTP(self.host, self.port, timeout=10) as s:
            s.send_message(_message(to, subject, body, msg_id))
        return msg_id


def _message(to: str, subject: str, body: str, msg_id: str) -> EmailMessage:
    m = EmailMessage()
    m["From"] = os.environ.get("MAIL_FROM", "sales-admin@supplier.example")
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = f"<{msg_id}@edi-price-compliance>"
    m.set_content(body)
    return m


def default_mailer(data_dir: Path) -> Mailer:
    host = os.environ.get("SMTP_HOST")
    return SmtpMailer(host, int(os.environ.get("SMTP_PORT", "1025"))) if host else FileMailer(data_dir / "outbox")


@dataclass
class ActionService:
    store: Store
    mailer: Mailer
    clock: callable = field(default=lambda: datetime.now(UTC))
    limits: dict[str, dict[str, Decimal | None]] = field(default_factory=lambda: ROLE_LIMITS)

    def approve(self, *, user: str, roles: set[str], action_type: str, target_id: uuid.UUID, customer_id: str,
                amount_usd: Decimal | None = None, second_approver: str | None = None,
                second_roles: set[str] | None = None) -> str:
        """Record a human approval and return its token (shown once; only the hash is stored)."""
        if action_type not in ACTIONS:
            raise ActionError(f"unknown action {action_type}")
        self._check_limit(roles, action_type, amount_usd)
        if amount_usd is not None and amount_usd > TWO_PERSON_USD:
            if not second_approver or second_approver == user:
                raise ActionError(f"over ${TWO_PERSON_USD} needs a second, different approver")
            self._check_limit(second_roles or set(), action_type, amount_usd)
        now = self.clock()
        a = Approval(uuid.uuid4(), action_type, target_id, customer_id, amount_usd, user, second_approver, now)
        token = secrets.token_urlsafe(32)
        self.store.add_approval(a, TokenRow(token_hash(token), a.approval_id, action_type, target_id, now + TOKEN_TTL))
        return token

    def _check_limit(self, roles: set[str], action_type: str, amount: Decimal | None) -> None:
        limits = [self.limits.get(r, {}) for r in roles]
        allowed = [lim[action_type] for lim in limits if action_type in lim]
        if not allowed:
            raise ActionError(f"no role allows {action_type}")
        if amount is not None and None not in allowed and amount > max(allowed):
            raise ActionError(f"{action_type} of ${amount} is over this approver's limit (${max(allowed)})")

    def send_email(self, token: str | None, *, draft, case, contact_email: str,
                   target_id: uuid.UUID | None = None) -> OutboxRow:
        """Send an approved draft. `draft` is an EmailDraft, `case` the ApprovedCase it was written for."""
        from edi_price.agents.comms import policy_checks  # local import: agents never import this module
        if not token:
            raise ActionError("an approval token is required")
        # the token is bound to the stored draft row (immutable: an edit makes a new row) or, without a
        # database, to the draft's exact content
        draft_id = target_id or draft_id_of(draft)
        approval = self.store.use_token(token_hash(token), "SEND_EMAIL", draft_id, self.clock())
        if approval.customer_id != case.customer_id:
            raise ActionError("approval is for another customer")
        failed = [c for c in policy_checks(draft, case) if not c.passed]
        if failed:
            raise ActionError("draft fails policy checks: " + "; ".join(f"{c.name}: {c.detail}" for c in failed))
        approved = {str(c["contact_id"]): c for c in case.contacts}
        if str(draft.contact_id) not in approved:
            raise ActionError("recipient is not an approved contact")
        key = hashlib.sha256(f"{draft_id}|{draft.contact_id}".encode()).hexdigest()
        existing = self.store.outbox_get(key)
        if existing is not None and existing.status == "SENT":
            return existing                                 # retried request: never send twice
        row = OutboxRow(uuid.uuid4(), draft_id, case.customer_id, key, contact_email, "QUEUED")
        row = self.store.outbox_add(row)
        row.provider_msg_id = self.mailer.send(contact_email, draft.subject, draft.body, str(row.outbox_id))
        row.status, row.sent_at = "SENT", self.clock()
        if hasattr(self.store, "outbox_mark_sent"):
            self.store.outbox_mark_sent(row)
        return row

    def clear_invoice(self, token: str | None, *, flag_id: uuid.UUID) -> Approval:
        """Record that a person cleared a flagged billing line to be invoiced as is."""
        if not token:
            raise ActionError("an approval token is required")
        return self.store.use_token(token_hash(token), "CLEAR_INVOICE", flag_id, self.clock())


def draft_id_of(draft) -> uuid.UUID:
    """Stable ID of a draft's exact content: editing the draft needs a new approval."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"draft:{draft.case_id}|{draft.contact_id}|{draft.subject}|{draft.body}")
