"""Enterprise Security, Real RLS, Atomic Counters, Durable Idempotency, Outbox & 50M+ Indexes.

Revision ID: d5e6f7a8b9c0
Revises: c4d5e6f7a8b9
Create Date: 2026-11-28 19:00:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = "d5e6f7a8b9c0"
down_revision: Union[str, None] = "c4d5e6f7a8b9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


ALL_PUBLIC_TABLES = [
    "users",
    "face_embeddings",
    "attendance_events",
    "patients",
    "patient_tests",
    "tests",
    "test_parameters",
    "patient_test_results",
    "test_price_history",
    "doctors",
    "franchises",
    "reports",
    "expenses",
    "login_history",
    "active_sessions",
    "audit_logs",
    "otp_requests",
    "patient_status_histories",
    "cached_patient_registrations",
    "admin_vault_items",
    "copilot_messages",
    "corporate_companies",
    "corporate_camps",
    "corporate_invoice_sequences",
    "corporate_invoices",
    "corporate_invoice_items",
    "corporate_payments",
    "corporate_invoice_email_logs",
    "alembic_version",
    "yearly_patient_counters",
    "yearly_staff_counters",
    "idempotency_records",
    "audit_outbox",
    "background_jobs",
]


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    # ------------------------------------------------------------------
    # 1. Create atomic counter, durable idempotency, audit_outbox & job tables
    # ------------------------------------------------------------------
    if "yearly_patient_counters" not in existing_tables:
        op.create_table(
            "yearly_patient_counters",
            sa.Column("year", sa.Integer(), primary_key=True),
            sa.Column("last_seq", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )

    if "yearly_staff_counters" not in existing_tables:
        op.create_table(
            "yearly_staff_counters",
            sa.Column("year", sa.Integer(), primary_key=True),
            sa.Column("last_seq", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )

    if "idempotency_records" not in existing_tables:
        op.create_table(
            "idempotency_records",
            sa.Column(
                "id",
                postgresql.UUID(as_uuid=True),
                primary_key=True,
                server_default=sa.text("gen_random_uuid()"),
            ),
            sa.Column("user_id", sa.String(64), nullable=False),
            sa.Column("operation", sa.String(120), nullable=False),
            sa.Column("idempotency_key", sa.String(255), nullable=False),
            sa.Column("request_hash", sa.String(64), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'processing'")),
            sa.Column("response_status", sa.Integer(), nullable=True),
            sa.Column("response_body", postgresql.JSONB(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("user_id", "operation", "idempotency_key", name="uq_idempotency_user_op_key"),
        )
    op.execute("CREATE INDEX IF NOT EXISTS idx_idempotency_expires_at ON idempotency_records (expires_at)")

    if "audit_outbox" not in existing_tables:
        op.create_table(
            "audit_outbox",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column(
                "actor_user_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("action", sa.String(60), nullable=False),
            sa.Column("entity_type", sa.String(40), nullable=True),
            sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("before_value", postgresql.JSONB(), nullable=True),
            sa.Column("after_value", postgresql.JSONB(), nullable=True),
            sa.Column("ip_address", sa.String(45), nullable=True),
            sa.Column(
                "occurred_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'pending'")),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("10")),
            sa.Column(
                "next_retry_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )
    op.execute("CREATE INDEX IF NOT EXISTS idx_audit_outbox_status_retry ON audit_outbox (status, next_retry_at, id)")

    if "background_jobs" not in existing_tables:
        op.create_table(
            "background_jobs",
            sa.Column(
                "id",
                postgresql.UUID(as_uuid=True),
                primary_key=True,
                server_default=sa.text("gen_random_uuid()"),
            ),
            sa.Column("job_type", sa.String(60), nullable=False),
            sa.Column("idempotency_key", sa.String(255), nullable=True, unique=True),
            sa.Column("payload", postgresql.JSONB(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'pending'")),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default=sa.text("5")),
            sa.Column(
                "next_retry_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column("locked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("locked_by", sa.String(100), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        )
    op.execute("CREATE INDEX IF NOT EXISTS idx_background_jobs_pending ON background_jobs (status, next_retry_at, created_at)")

    # Seed counters from any existing committed rows so sequences continue monotonically
    op.execute("""
        INSERT INTO yearly_patient_counters (year, last_seq)
        SELECT
            2000 + CAST(SUBSTRING(patient_code FROM 4 FOR 2) AS INTEGER) AS yr,
            MAX(CAST(SUBSTRING(patient_code FROM 6) AS INTEGER)) AS max_seq
        FROM patients
        WHERE patient_code ~ '^PAT[0-9]{2}[0-9]+$'
        GROUP BY 1
        ON CONFLICT (year) DO UPDATE
            SET last_seq = GREATEST(yearly_patient_counters.last_seq, EXCLUDED.last_seq),
                updated_at = now();
    """)

    op.execute("""
        INSERT INTO yearly_staff_counters (year, last_seq)
        SELECT
            2000 + CAST(SUBSTRING(staff_code FROM 6 FOR 2) AS INTEGER) AS yr,
            MAX(CAST(SUBSTRING(staff_code FROM 8) AS INTEGER)) AS max_seq
        FROM users
        WHERE staff_code ~ '^STAFF[0-9]{2}[0-9]+$'
        GROUP BY 1
        ON CONFLICT (year) DO UPDATE
            SET last_seq = GREATEST(yearly_staff_counters.last_seq, EXCLUDED.last_seq),
                updated_at = now();
    """)

    # ------------------------------------------------------------------
    # 2. High-scale (50M+) keyset, duplicate-guard & reporting indexes
    # ------------------------------------------------------------------
    index_ddls = [
        "CREATE INDEX IF NOT EXISTS idx_patients_keyset_active ON patients (created_at DESC, id DESC) WHERE deleted_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_patients_collector_keyset_active ON patients (collected_by, created_at DESC, id DESC) WHERE deleted_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_patients_sample_date_active ON patients (sample_date DESC, id DESC) WHERE deleted_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_patients_status_created_active ON patients (status, created_at DESC, id DESC) WHERE deleted_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_patients_mobile_created_active ON patients (mobile, created_at DESC) WHERE deleted_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_reports_patient_latest ON reports (patient_id, is_latest, version DESC)",
        "CREATE INDEX IF NOT EXISTS idx_patient_tests_patient_test ON patient_tests (patient_id, test_id)",
        "CREATE INDEX IF NOT EXISTS idx_patient_test_results_patient_test_param ON patient_test_results (patient_id, test_id, parameter_id)",
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_occurred_id_desc ON audit_logs (occurred_at DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_audit_logs_entity ON audit_logs (entity_type, entity_id, occurred_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_login_history_ip_attempted ON login_history (ip_address, attempted_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_login_history_email_attempted_desc ON login_history (email_attempted, attempted_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_active_sessions_user_active ON active_sessions (user_id, last_active_at DESC) WHERE revoked_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_expenses_date_id_desc ON expenses (expense_date DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_corp_invoices_company_created_desc ON corporate_invoices (company_id, created_at DESC, id DESC)",
        "CREATE INDEX IF NOT EXISTS idx_corp_camps_company_start ON corporate_camps (company_id, start_date DESC)",
    ]
    for ddl in index_ddls:
        op.execute(ddl)

    # ------------------------------------------------------------------
    # 3. Least-privilege roles, grants, helper functions & strict RLS
    # ------------------------------------------------------------------
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_authenticated') THEN
                CREATE ROLE app_authenticated NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app_service') THEN
                CREATE ROLE app_service NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
            END IF;
        EXCEPTION
            WHEN insufficient_privilege THEN NULL;
            WHEN duplicate_object THEN NULL;
        END $$;
    """)

    op.execute("""
        DO $$
        BEGIN
            GRANT USAGE ON SCHEMA public TO app_authenticated, app_service;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_authenticated, app_service;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO app_authenticated, app_service;

            -- Enforce append-only audit_logs for non-superuser / app_authenticated roles
            REVOKE UPDATE, DELETE, TRUNCATE ON TABLE audit_logs FROM PUBLIC, app_authenticated;
            REVOKE ALL ON TABLE alembic_version FROM app_authenticated;

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                REVOKE ALL ON ALL TABLES IN SCHEMA public FROM anon;
                REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM anon;
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                REVOKE UPDATE, DELETE, TRUNCATE ON TABLE audit_logs FROM authenticated;
            END IF;
        EXCEPTION
            WHEN insufficient_privilege THEN NULL;
        END $$;
    """)

    # RLS session GUC helpers (safe against non-UUID strings)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.app_current_user_id()
        RETURNS uuid
        LANGUAGE sql
        STABLE
        SET search_path = public, pg_catalog
        AS $$
            SELECT CASE
                WHEN NULLIF(current_setting('app.current_user_id', true), '') ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                THEN current_setting('app.current_user_id', true)::uuid
                ELSE NULL
            END;
        $$;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.app_current_role()
        RETURNS text
        LANGUAGE sql
        STABLE
        SET search_path = public, pg_catalog
        AS $$
            SELECT NULLIF(current_setting('app.current_role', true), '');
        $$;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.app_current_view_scope()
        RETURNS text
        LANGUAGE sql
        STABLE
        SET search_path = public, pg_catalog
        AS $$
            SELECT COALESCE(NULLIF(current_setting('app.current_view_scope', true), ''), 'own');
        $$;
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION public.app_is_trusted_backend()
        RETURNS boolean
        LANGUAGE sql
        STABLE
        SET search_path = public, pg_catalog
        AS $$
            SELECT CURRENT_USER = ANY (ARRAY['postgres'::name, 'service_role'::name, 'avnadmin'::name, 'app_service'::name]);
        $$;
    """)

    # Remove EVERY legacy permissive USING (true) policy in public schema
    op.execute("""
        DO $$
        DECLARE
            pol RECORD;
        BEGIN
            FOR pol IN
                SELECT tablename, policyname
                FROM pg_policies
                WHERE schemaname = 'public'
                  AND (
                      policyname LIKE 'service_and_backend_all_%'
                      OR policyname = 'admin_vault_items_isolation_policy'
                      OR qual = 'true'
                      OR with_check = 'true'
                  )
            LOOP
                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', pol.policyname, pol.tablename);
            END LOOP;
        END $$;
    """)

    for tbl in ALL_PUBLIC_TABLES:
        op.execute(f"ALTER TABLE public.{tbl} ENABLE ROW LEVEL SECURITY")

    # Apply real tenant/role/ownership policies (zero USING(true) policies!)
    policies = [
        # users: self or admin
        ("users", "users_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR id = public.app_current_user_id()", None),
        ("users", "users_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("users", "users_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR id = public.app_current_user_id()"),
        ("users", "users_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        # patients: admin OR staff with view_scope='all' OR collected_by=self
        ("patients", "patients_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR collected_by = public.app_current_user_id()))",
         None),
        ("patients", "patients_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR (public.app_current_role() = 'staff' AND collected_by = public.app_current_user_id())"),
        ("patients", "patients_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR collected_by = public.app_current_user_id()))",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR collected_by = public.app_current_user_id()))"),
        ("patients", "patients_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        # patient child tables: scoped via parent patients row
        ("patient_tests", "patient_tests_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))"),
        ("patient_test_results", "patient_test_results_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))"),
        ("patient_status_histories", "patient_status_histories_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))"),
        ("reports", "reports_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR EXISTS (SELECT 1 FROM public.patients p WHERE p.id = patient_id AND (public.app_current_role() = 'staff' AND (public.app_current_view_scope() = 'all' OR p.collected_by = public.app_current_user_id())))"),

        # staff/user private records
        ("face_embeddings", "face_embeddings_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()"),
        ("attendance_events", "attendance_events_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()"),
        ("active_sessions", "active_sessions_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()"),
        ("copilot_messages", "copilot_messages_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR user_id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR user_id = public.app_current_user_id()"),
        ("cached_patient_registrations", "cached_patient_regs_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR owner_id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR owner_id = public.app_current_user_id()"),

        # vault: strict owner + admin only
        ("admin_vault_items", "admin_vault_items_owner_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR (public.app_current_role() = 'admin' AND admin_id = public.app_current_user_id())",
         "public.app_is_trusted_backend() OR (public.app_current_role() = 'admin' AND admin_id = public.app_current_user_id())"),

        # catalog / read-only to authenticated staff, writable by admin
        ("tests", "tests_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')", None),
        ("tests", "tests_write_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("tests", "tests_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("tests", "tests_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        ("test_parameters", "test_parameters_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')", None),
        ("test_parameters", "test_parameters_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("test_parameters", "test_parameters_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("test_parameters", "test_parameters_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        ("doctors", "doctors_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')", None),
        ("doctors", "doctors_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("doctors", "doctors_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("doctors", "doctors_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        ("franchises", "franchises_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')", None),
        ("franchises", "franchises_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("franchises", "franchises_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("franchises", "franchises_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        # expenses: admin all, staff own-recorded read/insert
        ("expenses", "expenses_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR (public.app_current_role() = 'staff' AND recorded_by = public.app_current_user_id())",
         None),
        ("expenses", "expenses_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR (public.app_current_role() = 'staff' AND recorded_by = public.app_current_user_id())"),
        ("expenses", "expenses_update_policy", "UPDATE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("expenses", "expenses_delete_policy", "DELETE",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),

        # admin-only financial, history & corporate billing tables
        ("test_price_history", "test_price_history_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("login_history", "login_history_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = public.app_current_user_id()",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_companies", "corporate_companies_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_camps", "corporate_camps_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_invoice_sequences", "corporate_invoice_sequences_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_invoices", "corporate_invoices_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_invoice_items", "corporate_invoice_items_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_payments", "corporate_payments_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("corporate_invoice_email_logs", "corporate_invoice_email_logs_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),

        # audit_logs: append-only (INSERT) + admin read, NO update/delete
        ("audit_logs", "audit_logs_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),
        ("audit_logs", "audit_logs_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')"),
        ("audit_logs", "audit_logs_no_update_policy", "UPDATE", "false", "false"),
        ("audit_logs", "audit_logs_no_delete_policy", "DELETE", "false", None),

        # reliability, counters & infrastructure tables
        ("otp_requests", "otp_requests_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("yearly_patient_counters", "yearly_patient_counters_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')"),
        ("yearly_staff_counters", "yearly_staff_counters_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'"),
        ("idempotency_records", "idempotency_records_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = NULLIF(current_setting('app.current_user_id', true), '')",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin' OR user_id = NULLIF(current_setting('app.current_user_id', true), '')"),
        ("audit_outbox", "audit_outbox_select_policy", "SELECT",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'", None),
        ("audit_outbox", "audit_outbox_insert_policy", "INSERT", None,
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')"),
        ("audit_outbox", "audit_outbox_update_policy", "UPDATE",
         "public.app_is_trusted_backend()", "public.app_is_trusted_backend()"),
        ("audit_outbox", "audit_outbox_delete_policy", "DELETE",
         "public.app_is_trusted_backend()", None),
        ("background_jobs", "background_jobs_rls_policy", "ALL",
         "public.app_is_trusted_backend() OR public.app_current_role() = 'admin'",
         "public.app_is_trusted_backend() OR public.app_current_role() IN ('admin', 'staff')"),
        ("alembic_version", "alembic_version_service_only_policy", "ALL",
         "public.app_is_trusted_backend()", "public.app_is_trusted_backend()"),
    ]

    for tbl, pol_name, cmd, using_expr, check_expr in policies:
        parts = [f"CREATE POLICY {pol_name} ON public.{tbl} FOR {cmd} TO PUBLIC"]
        if using_expr is not None:
            parts.append(f"USING ({using_expr})")
        if check_expr is not None:
            parts.append(f"WITH CHECK ({check_expr})")
        op.execute(" ".join(parts))


def downgrade() -> None:
    for tbl in ALL_PUBLIC_TABLES:
        op.execute(f"""
            DO $$
            DECLARE pol RECORD;
            BEGIN
                FOR pol IN SELECT policyname FROM pg_policies WHERE schemaname='public' AND tablename='{tbl}'
                LOOP
                    EXECUTE format('DROP POLICY IF EXISTS %I ON public.{tbl}', pol.policyname);
                END LOOP;
            END $$;
        """)

    op.execute("DROP FUNCTION IF EXISTS public.app_is_trusted_backend()")
    op.execute("DROP FUNCTION IF EXISTS public.app_current_view_scope()")
    op.execute("DROP FUNCTION IF EXISTS public.app_current_role()")
    op.execute("DROP FUNCTION IF EXISTS public.app_current_user_id()")

    for idx_name in [
        "idx_corp_camps_company_start",
        "idx_corp_invoices_company_created_desc",
        "idx_expenses_date_id_desc",
        "idx_active_sessions_user_active",
        "idx_login_history_email_attempted_desc",
        "idx_login_history_ip_attempted",
        "idx_audit_logs_entity",
        "idx_audit_logs_occurred_id_desc",
        "idx_patient_test_results_patient_test_param",
        "idx_patient_tests_patient_test",
        "idx_reports_patient_latest",
        "idx_patients_mobile_created_active",
        "idx_patients_status_created_active",
        "idx_patients_sample_date_active",
        "idx_patients_collector_keyset_active",
        "idx_patients_keyset_active",
    ]:
        op.execute(f"DROP INDEX IF EXISTS {idx_name}")

    op.drop_index("idx_background_jobs_pending", table_name="background_jobs")
    op.drop_table("background_jobs")
    op.drop_index("idx_audit_outbox_status_retry", table_name="audit_outbox")
    op.drop_table("audit_outbox")
    op.drop_index("idx_idempotency_expires_at", table_name="idempotency_records")
    op.drop_table("idempotency_records")
    op.drop_table("yearly_staff_counters")
    op.drop_table("yearly_patient_counters")
