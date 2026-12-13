"""Append-only, hash-chained audit log (ops.audit_log), written and checked inside the database.

`ops.append_audit` (SECURITY DEFINER) extends the chain under an advisory lock: each row's hash covers the
previous hash and the row's content. Component roles may call it but cannot read the log, which has no
customer filter. Updates and deletes are blocked by a trigger; `ops.verify_audit` returns the first row
whose hash does not match, or NULL when the chain is intact.
"""
from __future__ import annotations

import json


def append(cur, *, actor_type: str, actor_id: str, action: str, entity_type: str, entity_id,
           customer_id: str | None = None, details: dict | None = None) -> str:
    cur.execute("SELECT ops.append_audit(%s,%s,%s,%s,%s,%s,%s::jsonb) AS h",
                (actor_type, actor_id, action, entity_type, str(entity_id), customer_id,
                 json.dumps(details or {}, default=str)))
    row = cur.fetchone()
    return row["h"] if isinstance(row, dict) else row[0]


def verify_chain(cur) -> int | None:
    """Id of the first row whose hash does not match, or None if the chain is intact."""
    cur.execute("SELECT ops.verify_audit() AS broken")
    row = cur.fetchone()
    return row["broken"] if isinstance(row, dict) else row[0]
