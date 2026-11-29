"""50M-Scale Prefix & Covering Indexes for Sub-10ms Search and Dashboard Aggregates.

Revision ID: e6f7a8b9c0d1
Revises: d5e6f7a8b9c0
Create Date: 2026-11-29 11:45:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "e6f7a8b9c0d1"
down_revision: Union[str, None] = "d5e6f7a8b9c0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Fast B-tree text_pattern_ops indexes for SARGable prefix searches without scanning multi-million GIN posting lists
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_name_lower_prefix "
        "ON patients (lower(name) text_pattern_ops) WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_code_prefix "
        "ON patients (patient_code text_pattern_ops) WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_mobile_prefix "
        "ON patients (mobile text_pattern_ops) WHERE deleted_at IS NULL"
    )

    # Index-Only Scan covering indexes for real-time dashboard & monthly financial aggregation
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_sample_date_cover "
        "ON patients (sample_date) INCLUDE (amount_paid, total_amount, discount_amount, status) "
        "WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_created_finance_cover "
        "ON patients (created_at) INCLUDE (amount_paid, referred_doctor_commission_amount) "
        "WHERE deleted_at IS NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_pending_active "
        "ON patients (status) WHERE deleted_at IS NULL "
        "AND status IN ('sample_collected', 'under_process')"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_patients_outstanding_due "
        "ON patients ((total_amount - discount_amount - amount_paid)) "
        "WHERE deleted_at IS NULL AND amount_paid < (total_amount - discount_amount)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_patients_outstanding_due")
    op.execute("DROP INDEX IF EXISTS idx_patients_pending_active")
    op.execute("DROP INDEX IF EXISTS idx_patients_created_finance_cover")
    op.execute("DROP INDEX IF EXISTS idx_patients_sample_date_cover")
    op.execute("DROP INDEX IF EXISTS idx_patients_mobile_prefix")
    op.execute("DROP INDEX IF EXISTS idx_patients_code_prefix")
    op.execute("DROP INDEX IF EXISTS idx_patients_name_lower_prefix")
