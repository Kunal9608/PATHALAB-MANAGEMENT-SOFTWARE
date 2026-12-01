"""Add durable worker leases, claim fencing tokens, offline sync leases, and align ORM columns.

Revision ID: m4c5d6e7f8a9
Revises: l3b4c5d6e7f8
Create Date: 2026-12-01 12:20:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "m4c5d6e7f8a9"
down_revision: Union[str, Sequence[str], None] = "l3b4c5d6e7f8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    is_pg = conn.dialect.name == "postgresql"

    # 1. Background job lease & fencing token columns (P0-2)
    op.add_column("background_jobs", sa.Column("claim_token", sa.String(length=64), nullable=True))
    op.add_column("background_jobs", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))

    # 2. Offline patient registration atomic SYNCING claim lease columns (P0-5)
    op.add_column("cached_patient_registrations", sa.Column("claim_token", sa.String(length=64), nullable=True))
    op.add_column("cached_patient_registrations", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True))

    if is_pg:
        # Partial indexes keep 10M+ scans instant and non-blocking for active workers
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_background_jobs_running_lease "
            "ON background_jobs (lease_expires_at) WHERE status = 'running';"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_cached_patient_regs_syncing_lease "
            "ON cached_patient_registrations (lease_expires_at) WHERE status = 'SYNCING';"
        )
        op.execute(
            "CREATE INDEX IF NOT EXISTS idx_cached_patient_regs_owner_status_created "
            "ON cached_patient_registrations (owner_id, status, created_at DESC);"
        )
        # Reconcile legacy schema drift (patients courier/franchise fields, reports.source) idempotently
        op.execute("""
            ALTER TABLE patients
              ADD COLUMN IF NOT EXISTS franchise_name VARCHAR(100),
              ADD COLUMN IF NOT EXISTS franchise_other VARCHAR(100),
              ADD COLUMN IF NOT EXISTS sample_sent_date DATE,
              ADD COLUMN IF NOT EXISTS sample_sent_time VARCHAR(20),
              ADD COLUMN IF NOT EXISTS courier_name VARCHAR(100),
              ADD COLUMN IF NOT EXISTS tracking_id VARCHAR(100),
              ADD COLUMN IF NOT EXISTS franchise_remarks VARCHAR(255);
        """)
        op.execute("""
            ALTER TABLE reports
              ADD COLUMN IF NOT EXISTS source VARCHAR(20) DEFAULT 'manual';
        """)


def downgrade() -> None:
    conn = op.get_bind()
    is_pg = conn.dialect.name == "postgresql"
    if is_pg:
        op.execute("DROP INDEX IF EXISTS idx_cached_patient_regs_owner_status_created;")
        op.execute("DROP INDEX IF EXISTS idx_cached_patient_regs_syncing_lease;")
        op.execute("DROP INDEX IF EXISTS idx_background_jobs_running_lease;")

    op.drop_column("cached_patient_registrations", "lease_expires_at")
    op.drop_column("cached_patient_registrations", "claim_token")
    op.drop_column("background_jobs", "lease_expires_at")
    op.drop_column("background_jobs", "claim_token")
