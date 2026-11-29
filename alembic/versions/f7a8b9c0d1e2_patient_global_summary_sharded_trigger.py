"""16-Shard Trigger-Maintained Patient Summary Counters for O(1) 50M Dashboard Queries.

Revision ID: f7a8b9c0d1e2
Revises: e6f7a8b9c0d1
Create Date: 2026-11-29 12:02:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "f7a8b9c0d1e2"
down_revision: Union[str, None] = "e6f7a8b9c0d1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())

    if "patient_global_summary" not in existing_tables:
        op.create_table(
            "patient_global_summary",
            sa.Column("shard_id", sa.Integer(), primary_key=True),
            sa.Column("pending_count", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
            sa.Column("outstanding_due", sa.Numeric(16, 2), nullable=False, server_default=sa.text("0.00")),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("now()"),
            ),
        )

    # Ensure 16 buckets exist
    op.execute("""
        INSERT INTO patient_global_summary (shard_id, pending_count, outstanding_due)
        SELECT g, 0, 0.00
        FROM generate_series(0, 15) AS g
        ON CONFLICT (shard_id) DO NOTHING;
    """)

    # Seed initial state accurately in one pass (fast O(0) on empty DB; ~15s single pass on 50M DB)
    op.execute("""
        WITH agg AS (
            SELECT
                (abs(hashtext(id::text)) % 16) AS shard_id,
                COALESCE(SUM(
                    CASE WHEN status::text IN ('sample_collected', 'under_process') THEN 1 ELSE 0 END
                ), 0)::bigint AS p_cnt,
                COALESCE(SUM(
                    GREATEST(0::numeric, COALESCE(total_amount, 0) - COALESCE(discount_amount, 0) - COALESCE(amount_paid, 0))
                ), 0.00)::numeric(16, 2) AS due_sum
            FROM patients
            WHERE deleted_at IS NULL
              AND (
                  status::text IN ('sample_collected', 'under_process')
                  OR COALESCE(amount_paid, 0) < (COALESCE(total_amount, 0) - COALESCE(discount_amount, 0))
              )
            GROUP BY 1
        )
        UPDATE patient_global_summary pgs
        SET pending_count = COALESCE(a.p_cnt, 0),
            outstanding_due = COALESCE(a.due_sum, 0.00),
            updated_at = now()
        FROM (
            SELECT g AS shard_id FROM generate_series(0, 15) AS g
        ) s
        LEFT JOIN agg a ON a.shard_id = s.shard_id
        WHERE pgs.shard_id = s.shard_id;
    """)

    # Trigger function (SECURITY DEFINER so non-superuser app_authenticated writes stay atomic)
    op.execute("""
        CREATE OR REPLACE FUNCTION fn_sync_patient_global_summary()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            old_pending BIGINT := 0;
            new_pending BIGINT := 0;
            old_due NUMERIC(16, 2) := 0.00;
            new_due NUMERIC(16, 2) := 0.00;
            delta_pending BIGINT := 0;
            delta_due NUMERIC(16, 2) := 0.00;
            bucket INT;
        BEGIN
            IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.deleted_at IS NULL THEN
                IF OLD.status::text IN ('sample_collected', 'under_process') THEN
                    old_pending := 1;
                END IF;
                old_due := GREATEST(0::numeric, COALESCE(OLD.total_amount, 0) - COALESCE(OLD.discount_amount, 0) - COALESCE(OLD.amount_paid, 0));
            END IF;

            IF TG_OP IN ('INSERT', 'UPDATE') AND NEW.deleted_at IS NULL THEN
                IF NEW.status::text IN ('sample_collected', 'under_process') THEN
                    new_pending := 1;
                END IF;
                new_due := GREATEST(0::numeric, COALESCE(NEW.total_amount, 0) - COALESCE(NEW.discount_amount, 0) - COALESCE(NEW.amount_paid, 0));
            END IF;

            delta_pending := new_pending - old_pending;
            delta_due := new_due - old_due;

            IF delta_pending <> 0 OR delta_due <> 0 THEN
                bucket := abs(hashtext(COALESCE(NEW.id, OLD.id)::text)) % 16;
                UPDATE patient_global_summary
                SET pending_count = GREATEST(0, pending_count + delta_pending),
                    outstanding_due = GREATEST(0.00, outstanding_due + delta_due),
                    updated_at = now()
                WHERE shard_id = bucket;
            END IF;

            RETURN COALESCE(NEW, OLD);
        END;
        $$;
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION fn_reset_patient_global_summary_on_truncate()
        RETURNS trigger
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        BEGIN
            UPDATE patient_global_summary
            SET pending_count = 0,
                outstanding_due = 0.00,
                updated_at = now();
            RETURN NULL;
        END;
        $$;
    """)

    op.execute("DROP TRIGGER IF EXISTS trg_patients_global_summary_row ON patients;")
    op.execute("""
        CREATE TRIGGER trg_patients_global_summary_row
        AFTER INSERT OR UPDATE OF status, total_amount, discount_amount, amount_paid, deleted_at OR DELETE
        ON patients
        FOR EACH ROW
        EXECUTE FUNCTION fn_sync_patient_global_summary();
    """)

    op.execute("DROP TRIGGER IF EXISTS trg_patients_global_summary_trunc ON patients;")
    op.execute("""
        CREATE TRIGGER trg_patients_global_summary_trunc
        AFTER TRUNCATE ON patients
        FOR EACH STATEMENT
        EXECUTE FUNCTION fn_reset_patient_global_summary_on_truncate();
    """)

    # Enable strict non-permissive RLS matching database security standards
    op.execute("ALTER TABLE patient_global_summary ENABLE ROW LEVEL SECURITY;")
    op.execute("DROP POLICY IF EXISTS patient_global_summary_rls_select ON patient_global_summary;")
    op.execute("""
        CREATE POLICY patient_global_summary_rls_select ON patient_global_summary
        FOR SELECT
        USING (app_is_trusted_backend() OR app_current_role() IN ('admin', 'staff'));
    """)
    op.execute("REVOKE ALL ON TABLE patient_global_summary FROM PUBLIC;")
    op.execute("""
        DO $$
        BEGIN
            GRANT SELECT ON TABLE patient_global_summary TO app_authenticated;
            GRANT ALL ON TABLE patient_global_summary TO app_service;
        EXCEPTION WHEN undefined_object THEN NULL;
        END $$;
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_patients_global_summary_trunc ON patients;")
    op.execute("DROP TRIGGER IF EXISTS trg_patients_global_summary_row ON patients;")
    op.execute("DROP FUNCTION IF EXISTS fn_reset_patient_global_summary_on_truncate();")
    op.execute("DROP FUNCTION IF EXISTS fn_sync_patient_global_summary();")
    op.execute("DROP TABLE IF EXISTS patient_global_summary;")
