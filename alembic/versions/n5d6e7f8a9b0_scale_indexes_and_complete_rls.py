"""Scale indexes, complete dynamic RLS verification, and index-only scan support.

Revision ID: n5d6e7f8a9b0
Revises: m4c5d6e7f8a9
Create Date: 2026-12-03 14:40:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "n5d6e7f8a9b0"
down_revision: Union[str, Sequence[str], None] = "m4c5d6e7f8a9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    # 1. Remove any remaining legacy permissive USING (true) policies across public schema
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
                      qual IN ('true', '(true)')
                      OR with_check IN ('true', '(true)')
                  )
            LOOP
                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I', pol.policyname, pol.tablename);
            END LOOP;
        END $$;
    """)

    # 2. Dynamically guarantee RLS is enabled on 100% of public tables
    op.execute("""
        DO $$
        DECLARE
            tbl RECORD;
        BEGIN
            FOR tbl IN
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = 'public'
            LOOP
                EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', tbl.tablename);
            END LOOP;
        END $$;
    """)

    # Guarantee every public table has at least a strict backend-scoped policy if somehow absent
    op.execute("""
        DO $$
        DECLARE
            tbl RECORD;
            pol_cnt integer;
        BEGIN
            FOR tbl IN
                SELECT t.tablename
                FROM pg_tables t
                WHERE t.schemaname = 'public'
            LOOP
                SELECT count(*) INTO pol_cnt
                FROM pg_policies p
                WHERE p.schemaname = 'public' AND p.tablename = tbl.tablename;

                IF pol_cnt = 0 THEN
                    EXECUTE format(
                        'CREATE POLICY %I ON public.%I FOR ALL TO PUBLIC '
                        'USING (public.app_is_trusted_backend() OR public.app_current_role() = ''admin'') '
                        'WITH CHECK (public.app_is_trusted_backend() OR public.app_current_role() = ''admin'')',
                        tbl.tablename || '_default_strict_policy',
                        tbl.tablename
                    );
                END IF;
            END LOOP;
        END $$;
    """)

    # 3. High-scale B-tree, expression, partial, and covering INCLUDE indexes
    index_ddls = [
        # Canonical email login index matching user_repo._canonical_email_sql()
        """
        CREATE INDEX IF NOT EXISTS idx_users_email_canonical
        ON public.users ((replace(lower(split_part(email, '@', 1)), '.', '') || '@' || lower(split_part(email, '@', 2))))
        """,
        # Partial index for instant active-staff dashboard counting
        """
        CREATE INDEX IF NOT EXISTS idx_users_active_staff_partial
        ON public.users (role, created_at DESC)
        WHERE deactivated_at IS NULL AND is_active = true
        """,
        # Covering Index-Only Scan index for all finance analytics (P&L, daily, monthly, payment split)
        """
        CREATE INDEX IF NOT EXISTS idx_patients_created_active_rev
        ON public.patients (created_at)
        INCLUDE (amount_paid, referred_doctor_commission_amount, payment_mode)
        WHERE deleted_at IS NULL
        """,
        # Partial indexes for patient duplicate check, pending worklist & outstanding dues
        """
        CREATE INDEX IF NOT EXISTS idx_patients_mobile_recent_active
        ON public.patients (mobile, created_at DESC)
        WHERE deleted_at IS NULL
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_patients_pending_status_partial
        ON public.patients (status)
        WHERE deleted_at IS NULL AND status IN ('sample_collected', 'under_process')
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_patients_due_active_partial
        ON public.patients (created_at DESC)
        INCLUDE (total_amount, discount_amount, amount_paid)
        WHERE deleted_at IS NULL AND (total_amount - COALESCE(discount_amount, 0) - COALESCE(amount_paid, 0)) > 0
        """,
        # Admin payments sort & summary index-only scan support
        """
        CREATE INDEX IF NOT EXISTS idx_payment_attempts_clinic_sort_ts
        ON public.payment_attempts (clinic_id, COALESCE(paid_at, created_at) DESC, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_payment_attempts_clinic_status_amount
        ON public.payment_attempts (clinic_id, status)
        INCLUDE (amount, refund_amount, paid_at, created_at, overpayment_flag)
        """,
        # Ops metrics & reliability worker partial indexes
        """
        CREATE INDEX IF NOT EXISTS idx_audit_outbox_pending_dead_status
        ON public.audit_outbox (status)
        WHERE status IN ('pending', 'dead_letter')
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_background_jobs_pending_dead_status
        ON public.background_jobs (status)
        WHERE status IN ('pending', 'dead_letter')
        """,
        # Supporting ordering / catalog indexes
        """
        CREATE INDEX IF NOT EXISTS idx_expenses_date_desc
        ON public.expenses (expense_date DESC, id DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_test_parameters_test_order
        ON public.test_parameters (test_id, display_order ASC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_test_price_history_test_changed
        ON public.test_price_history (test_id, changed_at DESC)
        """,
    ]
    for ddl in index_ddls:
        op.execute(ddl)

    # 4. Enable pg_trgm (when permitted) and add GIN trigram indexes for fast ILIKE substring search
    op.execute("""
        DO $$
        BEGIN
            CREATE EXTENSION IF NOT EXISTS pg_trgm;
        EXCEPTION WHEN insufficient_privilege THEN
            NULL;
        END $$;
    """)
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
                CREATE INDEX IF NOT EXISTS idx_tests_name_trgm
                    ON public.tests USING gin (name gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_tests_code_trgm
                    ON public.tests USING gin (test_code gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_doctors_name_trgm
                    ON public.doctors USING gin (name gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_audit_logs_action_trgm
                    ON public.audit_logs USING gin (action gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_users_name_trgm
                    ON public.users USING gin (name gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_expenses_desc_trgm
                    ON public.expenses USING gin (description gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_payment_attempts_payload_name_trgm
                    ON public.payment_attempts USING gin ((registration_payload->>'name') gin_trgm_ops);
                CREATE INDEX IF NOT EXISTS idx_payment_attempts_payload_mobile_trgm
                    ON public.payment_attempts USING gin ((registration_payload->>'mobile') gin_trgm_ops);
            END IF;
        END $$;
    """)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    for idx_name in (
        "idx_users_email_canonical",
        "idx_users_active_staff_partial",
        "idx_patients_created_active_rev",
        "idx_patients_mobile_recent_active",
        "idx_patients_pending_status_partial",
        "idx_patients_due_active_partial",
        "idx_payment_attempts_clinic_sort_ts",
        "idx_payment_attempts_clinic_status_amount",
        "idx_audit_outbox_pending_dead_status",
        "idx_background_jobs_pending_dead_status",
        "idx_expenses_date_desc",
        "idx_test_parameters_test_order",
        "idx_test_price_history_test_changed",
        "idx_tests_name_trgm",
        "idx_tests_code_trgm",
        "idx_doctors_name_trgm",
        "idx_audit_logs_action_trgm",
        "idx_users_name_trgm",
        "idx_expenses_desc_trgm",
        "idx_payment_attempts_payload_name_trgm",
        "idx_payment_attempts_payload_mobile_trgm",
    ):
        op.execute(f"DROP INDEX IF EXISTS public.{idx_name}")
