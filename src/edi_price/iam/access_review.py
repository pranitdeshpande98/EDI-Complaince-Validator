"""Monthly access review: who can see which customers and approve what, with anything unusual flagged.

An admin reads it and confirms it with a note; the confirmation keeps the snapshot that was reviewed. Roles
come from Keycloak when the directory is configured, otherwise from each person's last sign-in, and the
report says which.
"""
from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from edi_price.iam.keycloak import DirectoryUnavailable, KeycloakDirectory
from edi_price.store.db import scoped

DORMANT_DAYS = 60
PENDING_DAYS = 14
APPROVALS = {"PRICE_CONCLUSION": "Approve a price conclusion", "SEND_EMAIL": "Send a customer e-mail",
             "CLEAR_INVOICE": "Clear an invoice", "WRITE_MEMORY": "Approve what we learned",
             "MARK_MAPPING_ERROR": "Mark a Cleo mapping error"}
MONEY_ACTIONS = {"PRICE_CONCLUSION", "SEND_EMAIL", "CLEAR_INVOICE"}
ROLE_WORDS = {"PRICING_MGR": "pricing manager", "AR_ANALYST": "AR analyst", "EDI_IT": "EDI/IT person",
              "ADMIN": "admin", "SALES_REP": "sales rep"}


def _limit(limits: dict, roles: set[str], action: str) -> str | None:
    """The highest limit any of the person's roles gives for an action: 'no limit', '$5,000', or None."""
    best: Decimal | None = None
    allowed = False
    for r in roles:
        if (r, action) in limits:
            allowed = True
            v = limits[(r, action)]
            if v is None:
                return "no limit"
            best = v if best is None else max(best, v)
    return f"up to ${best:,.0f}" if allowed and best is not None else None


def build(conn, directory: KeycloakDirectory | None, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    with scoped(conn, "app_api", []) as cur:
        cur.execute("SELECT u.user_id, u.email, u.display_name, u.is_active, u.last_seen_at, u.created_at, "
                    "u.external_sub LIKE 'pending:%%' AS pending, "
                    "coalesce(array_agg(r.role_code) FILTER (WHERE r.role_code IS NOT NULL), '{}') AS roles "
                    "FROM iam.users u LEFT JOIN iam.user_roles r ON r.user_id = u.user_id "
                    "GROUP BY u.user_id ORDER BY u.display_name")
        people = cur.fetchall()
        cur.execute("SELECT role_code, action_type, max_amount_usd FROM iam.role_limits")
        limits = {(r["role_code"], r["action_type"]): r["max_amount_usd"] for r in cur.fetchall()}
        cur.execute("SELECT role_code FROM iam.roles WHERE all_customers")
        all_roles = {r["role_code"] for r in cur.fetchall()}
        cur.execute("SELECT count(*) AS n FROM iam.customer_directory()")
        n_customers = cur.fetchone()["n"]
        for p in people:
            cur.execute("SELECT iam.customers_for(%s, %s) AS c", (p["user_id"], p["roles"]))
            p["customers"] = cur.fetchone()["c"]

    source, problem = ("keycloak" if directory else "last_sign_in"), None
    out, flags = [], []
    for p in people:
        roles, live = set(p["roles"]), None
        if directory:
            try:
                live = directory.access(p["email"])
            except DirectoryUnavailable as e:
                source, problem, directory = "last_sign_in", str(e), None
        if live is not None:
            if live.roles != roles and not p["pending"]:
                flags.append({"code": "ROLE_CHANGED_SINCE_SIGN_IN", "person": p["display_name"],
                              "text": f"Keycloak now gives {', '.join(sorted(live.roles)) or 'no roles'}; at the last "
                                      f"sign-in it was {', '.join(sorted(roles)) or 'none'}."})
            roles = set(live.roles)                  # Keycloak decides, signed in yet or not
            if not live.enabled and p["is_active"]:
                flags.append({"code": "DISABLED_IN_KEYCLOAK", "person": p["display_name"],
                              "text": "Disabled in Keycloak but still active here; disable here too."})
        everyone = bool(roles & all_roles)
        seen = p["last_seen_at"]
        if p["is_active"] and p["pending"] and now - p["created_at"] > timedelta(days=PENDING_DAYS):
            flags.append({"code": "NEVER_SIGNED_IN", "person": p["display_name"],
                          "text": f"Added {p['created_at']:%b %d} and has never signed in."})
        elif p["is_active"] and not p["pending"] and (seen is None or now - seen > timedelta(days=DORMANT_DAYS)):
            flags.append({"code": "DORMANT", "person": p["display_name"],
                          "text": f"Has not signed in for {DORMANT_DAYS} days or more; remove access if no longer "
                                  "needed."})
        if "ADMIN" in roles and any(_limit(limits, roles, a) for a in MONEY_ACTIONS):
            flags.append({"code": "ADMIN_ALSO_APPROVES", "person": p["display_name"],
                          "text": "Manages access and can also approve money; consider separating these."})
        if p["is_active"] and roles - {"ADMIN", "EDI_IT"} and not everyone and not p["customers"]:
            flags.append({"code": "NO_CUSTOMERS", "person": p["display_name"],
                          "text": "Has a reviewing role but no customers, so sees nothing."})
        out.append({
            "user_id": str(p["user_id"]), "name": p["display_name"], "email": p["email"], "active": p["is_active"],
            "pending": p["pending"], "last_seen_at": seen.isoformat() if seen else None, "roles": sorted(roles),
            "customers": "all" if everyone else p["customers"], "customer_count": len(p["customers"]),
            "can": {a: _limit(limits, roles, a) for a in APPROVALS if _limit(limits, roles, a)},
        })
    working = [p for p in out if p["active"] and not p["pending"]]          # signed in and not turned off
    holders = Counter(r for p in working for r in p["roles"])
    for role in ("PRICING_MGR", "AR_ANALYST", "EDI_IT", "ADMIN"):
        if holders[role] == 1:
            who = next(p["name"] for p in working if role in p["roles"])
            flags.append({"code": "SINGLE_HOLDER", "person": who,
                          "text": f"The only active {ROLE_WORDS[role]}; nobody covers absences."})
    return {"generated_at": now.isoformat(timespec="seconds"), "period": f"{now:%Y-%m}", "roles_from": source,
            "directory_problem": problem, "customers_total": n_customers, "people": out, "flags": flags,
            "actions": APPROVALS}
