"""Files a person must decide on: from quarantine/*.json to the dashboard, and decisions back to the files.

Runs inside the loader as svc_ingest. A decision made in the dashboard (status DECIDED) is carried out here by
the router; if that fails, the issue goes back to the person with the reason, never silently dropped.
"""
from __future__ import annotations

import json
from dataclasses import asdict

from edi_price.ingest.router import FileIssue, Router
from edi_price.store import audit
from edi_price.store.db import scoped

COLS = ("issue_id", "kind", "file_name", "sha256", "received_at", "reason_code", "reason", "detail", "partner_id",
        "partner_name", "po_number", "bill_to_duns", "ship_to_duns", "candidates", "options")


def sync(conn, router: Router) -> int:
    """Copy every issue in quarantine/ into ops.file_issues. A retried issue that failed again reopens."""
    raised = 0
    with scoped(conn, "svc_ingest", []) as cur:
        for issue in router.open_issues():
            row = asdict(issue) if isinstance(issue, FileIssue) else dict(issue)
            vals = [row.get(c) for c in COLS]
            vals[COLS.index("candidates")] = json.dumps(row.get("candidates") or [])
            cur.execute(f"INSERT INTO ops.file_issues ({', '.join(COLS)}) VALUES ({', '.join(['%s'] * len(COLS))}) "  # noqa: S608 (COLS: fixed names)
                        "ON CONFLICT (issue_id) DO UPDATE SET status = 'OPEN', decision = NULL, decision_customer = "
                        "NULL, detail = EXCLUDED.detail, updated_at = now() WHERE ops.file_issues.status = 'RETRIED' "
                        "RETURNING (xmax = 0) AS inserted", vals)
            r = cur.fetchone()
            if r is not None:
                raised += 1
                audit.append(cur, actor_type="SERVICE", actor_id="router", action="FILE_ISSUE_RAISED",
                             entity_type="file_issue", entity_id=row["issue_id"],
                             details={"reason": row["reason_code"], "file": row["file_name"],
                                      "reopened": not r["inserted"]})
    return raised


def apply_decisions(conn, router: Router) -> dict:
    """Carry out what people decided since the last run."""
    out = {"applied": 0, "failed": 0}
    with scoped(conn, "svc_ingest", []) as cur:
        cur.execute("SELECT issue_id, decision, decision_customer, note, decided_by FROM ops.file_issues "
                    "WHERE status = 'DECIDED' ORDER BY decided_at")
        todo = cur.fetchall()
    for t in todo:
        with scoped(conn, "svc_ingest", []) as cur:
            try:
                status = router.apply_decision(t["issue_id"], t["decision"], customer_id=t["decision_customer"],
                                               decided_by=str(t["decided_by"] or ""), note=t["note"] or "")
            except (LookupError, ValueError, OSError) as e:
                # could not carry it out: back to the person with the reason (rule 10)
                cur.execute("UPDATE ops.file_issues SET status = 'OPEN', detail = coalesce(detail, '') || %s, "
                            "updated_at = now() WHERE issue_id = %s",
                            (f" | Could not carry out {t['decision']}: {e}", t["issue_id"]))
                out["failed"] += 1
                continue
            cur.execute("UPDATE ops.file_issues SET status = %s, applied_at = now(), updated_at = now() "
                        "WHERE issue_id = %s", (status, t["issue_id"]))
            audit.append(cur, actor_type="SERVICE", actor_id="router", action="FILE_ISSUE_APPLIED",
                         entity_type="file_issue", entity_id=t["issue_id"],
                         details={"decision": t["decision"], "status": status, "customer": t["decision_customer"]})
            out["applied"] += 1
    return out
