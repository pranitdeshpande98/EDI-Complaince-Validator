"""Admin command: assign customers to users (row-level security shows each user only these customers).

    uv run edi-price-users assign --email riley@demo.example --customers 100101,100102
    uv run edi-price-users assign --email pat@demo.example --all
    uv run edi-price-users list

A user who has not logged in yet is created as pending; the first login (Keycloak subject) claims the row by
e-mail. Roles are not stored here: Keycloak is the source of truth for roles.
"""
from __future__ import annotations

import argparse

from edi_price.store.db import connect


def assign(email: str, customers: list[str] | None, all_customers: bool, url: str | None = None) -> list[str]:
    with connect(url) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO iam.users (external_sub, email, display_name) VALUES (%s,%s,%s) "
                    "ON CONFLICT (email) DO NOTHING", (f"pending:{email}", email, email.split("@")[0].title()))
        cur.execute("SELECT user_id FROM iam.users WHERE email = %s", (email,))
        uid = cur.fetchone()["user_id"]
        if all_customers:
            cur.execute("SELECT customer_id FROM master.customers ORDER BY 1")
            customers = [r["customer_id"] for r in cur.fetchall()]
        for c in customers or []:
            cur.execute("INSERT INTO iam.user_customers VALUES (%s,%s) ON CONFLICT DO NOTHING", (uid, c))
        cur.execute("SELECT customer_id FROM iam.user_customers WHERE user_id = %s ORDER BY 1", (uid,))
        return [r["customer_id"] for r in cur.fetchall()]


def main() -> None:
    from edi_price.llm.provider import load_dotenv
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("assign")
    a.add_argument("--email", required=True)
    g = a.add_mutually_exclusive_group(required=True)
    g.add_argument("--customers", help="comma-separated customer IDs")
    g.add_argument("--all", action="store_true")
    sub.add_parser("list")
    args = ap.parse_args()
    if args.cmd == "assign":
        got = assign(args.email, args.customers.split(",") if args.customers else None, args.all)
        print(f"{args.email}: {len(got)} customers {got}")
    else:
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT u.email, u.external_sub LIKE 'pending:%%' AS pending, count(uc.customer_id) AS n "
                        "FROM iam.users u LEFT JOIN iam.user_customers uc ON uc.user_id = u.user_id "
                        "GROUP BY u.email, u.external_sub ORDER BY 1")
            for r in cur.fetchall():
                print(f"{r['email']:<32} customers={r['n']:<3} {'(not logged in yet)' if r['pending'] else ''}")


if __name__ == "__main__":
    main()
