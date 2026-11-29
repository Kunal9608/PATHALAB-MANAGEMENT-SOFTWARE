"""Add patient refund fields, cancelled status, and update summary trigger.

Revision ID: g8c9d0e1f2a3
Revises: f7a8b9c0d1e2
Create Date: 2026-11-29 20:06:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "g8c9d0e1f2a3"
down_revision: Union[str, None] = "f7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "postgresql":
        # ALTER TYPE ADD VALUE cannot run inside an open transaction block in older PG setups
        # or before being referenced in subsequent DML unless committed first.
        with op.get_context().autocommit_block():
            op.execute("ALTER TYPE patient_status_enum ADD VALUE IF NOT EXISTS 'cancelled'")

    inspector = sa.inspect(bind)
    existing_cols = {c["name"] for c in inspector.get_columns("patients")}
    if "refunded_amount" not in existing_cols:
        op.add_column(
            "patients",
            sa.Column("refunded_amount", sa.Numeric(10, 2), nullable=True, server_default=sa.text("0.00")),
        )
    if "refund_status" not in existing_cols:
        op.add_column("patients", sa.Column("refund_status", sa.String(32), nullable=True))
    if "refund_reason" not in existing_cols:
        op.add_column("patients", sa.Column("refund_reason", sa.String(255), nullable=True))
    if "refunded_at" not in existing_cols:
        op.add_column("patients", sa.Column("refunded_at", sa.DateTime(timezone=True), nullable=True))

    if dialect == "postgresql":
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
                    IF OLD.status::text <> 'cancelled' THEN
                        old_due := GREATEST(0::numeric, COALESCE(OLD.total_amount, 0) - COALESCE(OLD.discount_amount, 0) - COALESCE(OLD.amount_paid, 0));
                    END IF;
                END IF;

                IF TG_OP IN ('INSERT', 'UPDATE') AND NEW.deleted_at IS NULL THEN
                    IF NEW.status::text IN ('sample_collected', 'under_process') THEN
                        new_pending := 1;
                    END IF;
                    IF NEW.status::text <> 'cancelled' THEN
                        new_due := GREATEST(0::numeric, COALESCE(NEW.total_amount, 0) - COALESCE(NEW.discount_amount, 0) - COALESCE(NEW.amount_paid, 0));
                    END IF;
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

        # Backfill any existing refunded PaymentAttempts onto patients cleanly
        op.execute("""
            WITH ref_agg AS (
                SELECT
                    pa.patient_id,
                    SUM(COALESCE(pa.refund_amount, pa.amount, 0))::numeric(10, 2) AS total_refunded,
                    MAX(pa.status) FILTER (WHERE pa.status IN ('REFUNDED', 'REFUND_PENDING')) AS latest_status,
                    (ARRAY_AGG(pa.refund_reason ORDER BY pa.updated_at DESC NULLS LAST, pa.created_at DESC))[1] AS latest_reason,
                    MAX(COALESCE(pa.updated_at, pa.created_at)) AS latest_ts,
                    BOOL_OR(
                        LOWER(COALESCE(pa.refund_reason, '')) LIKE '%cancel%'
                        OR LOWER(COALESCE(pa.refund_reason, '')) LIKE '%failed%'
                    ) AS has_cancel_reason
                FROM payment_attempts pa
                WHERE pa.patient_id IS NOT NULL
                  AND pa.status IN ('REFUNDED', 'REFUND_PENDING')
                GROUP BY pa.patient_id
            )
            UPDATE patients p
            SET
                refunded_amount = ref_agg.total_refunded,
                refund_status = ref_agg.latest_status,
                refund_reason = ref_agg.latest_reason,
                refunded_at = ref_agg.latest_ts,
                amount_paid = GREATEST(0.00, COALESCE(p.amount_paid, 0.00) - ref_agg.total_refunded),
                status = CASE
                    WHEN ref_agg.has_cancel_reason OR (COALESCE(p.amount_paid, 0.00) - ref_agg.total_refunded) <= 0.00
                    THEN 'cancelled'::patient_status_enum
                    ELSE p.status
                END
            FROM ref_agg
            WHERE p.id = ref_agg.patient_id
              AND COALESCE(p.refunded_amount, 0.00) = 0.00;
        """)

        # Re-seed patient_global_summary excluding cancelled patients
        op.execute("""
            WITH agg AS (
                SELECT
                    (abs(hashtext(id::text)) % 16) AS shard_id,
                    COALESCE(SUM(
                        CASE WHEN status::text IN ('sample_collected', 'under_process') THEN 1 ELSE 0 END
                    ), 0)::bigint AS p_cnt,
                    COALESCE(SUM(
                        CASE
                            WHEN status::text <> 'cancelled'
                            THEN GREATEST(0::numeric, COALESCE(total_amount, 0) - COALESCE(discount_amount, 0) - COALESCE(amount_paid, 0))
                            ELSE 0::numeric
                        END
                    ), 0.00)::numeric(16, 2) AS due_sum
                FROM patients
                WHERE deleted_at IS NULL
                GROUP BY 1
            )
            UPDATE patient_global_summary pgs
            SET pending_count = COALESCE(a.p_cnt, 0),
                outstanding_due = COALESCE(a.due_sum, 0.00),
                updated_at = now()
            FROM (SELECT g AS shard_id FROM generate_series(0, 15) AS g) s
            LEFT JOIN agg a ON a.shard_id = s.shard_id
            WHERE pgs.shard_id = s.shard_id;
        """)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_cols = {c["name"] for c in inspector.get_columns("patients")}
    for col in ("refunded_at", "refund_reason", "refund_status", "refunded_amount"):
        if col in existing_cols:
            op.drop_column("patients", col)

