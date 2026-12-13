"""Postgres store for approvals, tokens and the outbox (hitl.*, outbound.email_outbox).

Single use is enforced by one atomic UPDATE: two concurrent requests with the same token cannot both pass.
Run approvals as app_api and actions as svc_action; row-level security limits both to the case's customer.
"""
from __future__ import annotations

import uuid
from datetime import datetime

import psycopg
from psycopg.rows import tuple_row

from edi_price.actions.service import ActionError, Approval, OutboxRow, TokenRow


class PgActionStore:
    def __init__(self, conn: psycopg.Connection, user_ids: dict[str, uuid.UUID]):
        self.conn = conn
        self.user_ids = user_ids                     # reviewer name -> iam.users.user_id

    def add_approval(self, a: Approval, t: TokenRow) -> None:
        with self.conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("INSERT INTO hitl.approvals (approval_id, customer_id, action_type, target_id, amount_usd, "
                        "approved_by, second_approver, approved_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (a.approval_id, a.customer_id, a.action_type, a.target_id, a.amount_usd,
                         self.user_ids[a.approved_by],
                         self.user_ids[a.second_approver] if a.second_approver else None, a.approved_at))
            cur.execute("INSERT INTO hitl.approval_tokens (token_hash, approval_id, action_type, target_id, "
                        "expires_at) VALUES (%s,%s,%s,%s,%s)",
                        (t.token_hash, t.approval_id, t.action_type, t.target_id, t.expires_at))

    def use_token(self, h: str, action_type: str, target_id: uuid.UUID, now: datetime) -> Approval:
        with self.conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("UPDATE hitl.approval_tokens SET used_at = %s WHERE token_hash = %s AND action_type = %s "
                        "AND target_id = %s AND used_at IS NULL AND expires_at > %s RETURNING approval_id",
                        (now, h, action_type, target_id, now))
            row = cur.fetchone()
            if row is None:
                cur.execute("SELECT action_type, target_id, used_at, expires_at FROM hitl.approval_tokens "
                            "WHERE token_hash = %s", (h,))
                t = cur.fetchone()
                if t is None:
                    raise ActionError("unknown approval token")
                if t[0] != action_type or t[1] != target_id:
                    raise ActionError("token was issued for a different action or target")
                raise ActionError("token already used" if t[2] is not None else "token expired")
            cur.execute("SELECT approval_id, action_type, target_id, customer_id, amount_usd, approved_at "
                        "FROM hitl.approvals WHERE approval_id = %s", (row[0],))
            a = cur.fetchone()
            if a is None:
                raise ActionError("approval not visible for this customer")
            return Approval(a[0], a[1], a[2], a[3], a[4], "", None, a[5])

    def outbox_get(self, key: str) -> OutboxRow | None:
        with self.conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("SELECT outbox_id, draft_id, customer_id, idempotency_key, to_address, status, "
                        "provider_msg_id, sent_at FROM outbound.email_outbox WHERE idempotency_key = %s", (key,))
            r = cur.fetchone()
            return OutboxRow(*r) if r else None

    def outbox_add(self, row: OutboxRow) -> OutboxRow:
        with self.conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("INSERT INTO outbound.email_outbox (outbox_id, draft_id, customer_id, idempotency_key, "
                        "to_address, status) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (idempotency_key) DO NOTHING "
                        "RETURNING outbox_id", (row.outbox_id, row.draft_id, row.customer_id, row.idempotency_key,
                                                row.to_address, row.status))
            if cur.fetchone() is None:
                return self.outbox_get(row.idempotency_key)
        return row

    def outbox_mark_sent(self, row: OutboxRow) -> None:
        with self.conn.cursor(row_factory=tuple_row) as cur:
            cur.execute("UPDATE outbound.email_outbox SET status = 'SENT', provider_msg_id = %s, sent_at = %s "
                        "WHERE outbox_id = %s", (row.provider_msg_id, row.sent_at, row.outbox_id))
