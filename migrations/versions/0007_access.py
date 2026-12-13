"""Phase 6b: customer scope per role, last sign-in, admin changes to access, alerts, access reviews.

- iam.roles.all_customers: a role that sees every customer, including customers added later (sales reps).
- iam.customers_for(user, roles): the one definition of which customers a person sees; used by the API on
  every request and by the digest. Row-level security still enforces the result.
- iam.customer_directory(): customer numbers and names, so an admin can assign customers they cannot see.
- iam.users.last_seen_at: last sign-in, for the access review.
- ops.system_alerts: something an admin must look at (for example the digest could not reach Keycloak).
- ops.access_reviews: an admin's confirmation of the monthly access review, with the snapshot reviewed.

Revision ID: 0007_access
Revises: 0006_file_issues
Create Date: 2026-12-13
"""
from alembic import op

revision = "0007_access"
down_revision = "0006_file_issues"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    ALTER TABLE iam.roles ADD COLUMN all_customers boolean NOT NULL DEFAULT false;
    UPDATE iam.roles SET all_customers = true WHERE role_code = 'SALES_REP';
    ALTER TABLE iam.users ADD COLUMN last_seen_at timestamptz;

    CREATE FUNCTION iam.customers_for(p_user uuid, p_roles text[]) RETURNS text[]
      LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, iam, master AS $$
        SELECT CASE
          WHEN EXISTS (SELECT 1 FROM iam.roles WHERE role_code = ANY(p_roles) AND all_customers)
            THEN (SELECT coalesce(array_agg(customer_id ORDER BY customer_id), '{}') FROM master.customers)
          ELSE (SELECT coalesce(array_agg(customer_id ORDER BY customer_id), '{}') FROM iam.user_customers
                WHERE user_id = p_user)
        END
      $$;
    REVOKE ALL ON FUNCTION iam.customers_for(uuid, text[]) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION iam.customers_for(uuid, text[]) TO app_api, svc_notify;

    CREATE FUNCTION iam.customer_directory() RETURNS TABLE (customer_id text, name text)
      LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, master AS $$
        SELECT customer_id, name FROM master.customers ORDER BY name
      $$;
    REVOKE ALL ON FUNCTION iam.customer_directory() FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION iam.customer_directory() TO app_api;

    -- admins change customer assignments and access in the dashboard (the API checks the ADMIN role)
    -- (app_api already reads the iam tables and inserts users at first sign-in, from 0004)
    GRANT INSERT, DELETE ON iam.user_customers TO app_api;
    GRANT UPDATE (is_active, last_seen_at) ON iam.users TO app_api;
    -- the digest records the roles it read from Keycloak
    GRANT INSERT, DELETE ON iam.user_roles TO svc_notify;
    GRANT SELECT ON iam.roles TO svc_notify;

    CREATE TABLE ops.system_alerts (
      alert_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      source          text NOT NULL,
      message         text NOT NULL,
      detail          text,
      status          text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','ACKNOWLEDGED')),
      note            text,
      acknowledged_by uuid REFERENCES iam.users,
      acknowledged_at timestamptz,
      created_at      timestamptz NOT NULL DEFAULT now()
    );
    GRANT SELECT, INSERT ON ops.system_alerts TO svc_notify;
    GRANT SELECT ON ops.system_alerts TO app_api;
    GRANT UPDATE (status, note, acknowledged_by, acknowledged_at) ON ops.system_alerts TO app_api;

    CREATE TABLE ops.access_reviews (
      review_id    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
      period       text NOT NULL,                    -- YYYY-MM
      snapshot     jsonb NOT NULL,                   -- people, roles, customers, limits and flags reviewed
      flags        integer NOT NULL,
      note         text NOT NULL,
      confirmed_by uuid NOT NULL REFERENCES iam.users,
      confirmed_at timestamptz NOT NULL DEFAULT now()
    );
    GRANT SELECT, INSERT ON ops.access_reviews TO app_api;
    GRANT SELECT ON ops.access_reviews TO svc_notify;
    """)


def downgrade() -> None:
    op.execute("""
    DROP TABLE ops.access_reviews;
    DROP TABLE ops.system_alerts;
    REVOKE INSERT, DELETE ON iam.user_roles FROM svc_notify;
    REVOKE SELECT ON iam.roles FROM svc_notify;
    REVOKE INSERT, DELETE ON iam.user_customers FROM app_api;
    REVOKE UPDATE (is_active, last_seen_at) ON iam.users FROM app_api;
    DROP FUNCTION iam.customer_directory();
    DROP FUNCTION iam.customers_for(uuid, text[]);
    ALTER TABLE iam.users DROP COLUMN last_seen_at;
    ALTER TABLE iam.roles DROP COLUMN all_customers;
    """)
