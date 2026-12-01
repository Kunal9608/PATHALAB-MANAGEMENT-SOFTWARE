"""Add partial indexes for 50M-scale refund lookup and background reconciliation.

Revision ID: l3b4c5d6e7f8
Revises: k2a3b4c5d6e7
Create Date: 2026-12-01 11:10:00.000000
"""
from typing import Sequence, Union
from alembic import op

revision: str = "l3b4c5d6e7f8"
down_revision: Union[str, Sequence[str], None] = "k2a3b4c5d6e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_payment_attempts_refund_id "
                "ON payment_attempts (refund_id) WHERE refund_id IS NOT NULL;"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_payment_attempts_cf_refund_id "
                "ON payment_attempts (cf_refund_id) WHERE cf_refund_id IS NOT NULL;"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_payment_attempts_active_reconcile "
                "ON payment_attempts (status, last_verified_at, created_at) "
                "WHERE status IN ('CREATED', 'PENDING', 'REFUND_PENDING', 'REQUIRES_REVIEW');"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_corp_links_refund_id "
                "ON corporate_payment_links (refund_id) WHERE refund_id IS NOT NULL;"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_corp_links_cf_refund_id "
                "ON corporate_payment_links (cf_refund_id) WHERE cf_refund_id IS NOT NULL;"
            )
            op.execute(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_corp_links_active_reconcile "
                "ON corporate_payment_links (status, last_verified_at, created_at) "
                "WHERE status IN ('ACTIVE', 'PARTIALLY_PAID', 'REFUND_PENDING');"
            )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_corp_links_active_reconcile;")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_corp_links_cf_refund_id;")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_corp_links_refund_id;")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_payment_attempts_active_reconcile;")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_payment_attempts_cf_refund_id;")
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_payment_attempts_refund_id;")
