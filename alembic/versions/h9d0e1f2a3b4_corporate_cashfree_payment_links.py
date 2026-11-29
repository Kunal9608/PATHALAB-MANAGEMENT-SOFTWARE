"""Create corporate_payment_links table for Cashfree Corporate Payment Links.

Revision ID: h9d0e1f2a3b4
Revises: g8c9d0e1f2a3
Create Date: 2026-11-29 20:45:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "h9d0e1f2a3b4"
down_revision: Union[str, None] = "g8c9d0e1f2a3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    if "corporate_payment_links" in existing_tables:
        return

    uuid_type = postgresql.UUID(as_uuid=True) if bind.dialect.name == "postgresql" else sa.String(36)
    id_default = sa.text("gen_random_uuid()") if bind.dialect.name == "postgresql" else None

    op.create_table(
        "corporate_payment_links",
        sa.Column("id", uuid_type, primary_key=True, server_default=id_default),
        sa.Column("invoice_id", uuid_type, sa.ForeignKey("corporate_invoices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("company_id", uuid_type, sa.ForeignKey("corporate_companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", uuid_type, sa.ForeignKey("users.id"), nullable=True),
        sa.Column("provider", sa.String(32), nullable=False, server_default=sa.text("'cashfree'")),
        sa.Column("link_id", sa.String(64), nullable=False, unique=True),
        sa.Column("cf_link_id", sa.String(64), nullable=True),
        sa.Column("link_url", sa.Text(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("amount_paid", sa.Numeric(12, 2), nullable=False, server_default=sa.text("0.00")),
        sa.Column("currency", sa.String(8), nullable=False, server_default=sa.text("'INR'")),
        sa.Column("status", sa.String(32), nullable=False, server_default=sa.text("'ACTIVE'")),
        sa.Column("gateway_status", sa.String(32), nullable=True),
        sa.Column("recipient_email", sa.String(255), nullable=True),
        sa.Column("cashfree_order_id", sa.String(64), nullable=True),
        sa.Column("cf_payment_id", sa.String(64), nullable=True),
        sa.Column("bank_reference", sa.String(64), nullable=True),
        sa.Column("payment_method", sa.String(40), nullable=True),
        sa.Column("corporate_payment_id", uuid_type, sa.ForeignKey("corporate_payments.id", ondelete="SET NULL"), nullable=True),
        sa.Column("refund_id", sa.String(64), nullable=True),
        sa.Column("cf_refund_id", sa.String(64), nullable=True),
        sa.Column("refund_status", sa.String(32), nullable=True),
        sa.Column("refund_amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("refund_reason", sa.String(255), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True, server_default=sa.text("now()")),
    )
    op.create_index("ix_corp_pay_links_invoice_id", "corporate_payment_links", ["invoice_id"])
    op.create_index("ix_corp_pay_links_company_id", "corporate_payment_links", ["company_id"])
    op.create_index("ix_corp_pay_links_status", "corporate_payment_links", ["status"])
    op.create_index("ix_corp_pay_links_cf_link_id", "corporate_payment_links", ["cf_link_id"])
    op.create_index("ix_corp_pay_links_order_id", "corporate_payment_links", ["cashfree_order_id"])


def downgrade() -> None:
    bind = op.get_bind()
    existing_tables = set(sa.inspect(bind).get_table_names())
    if "corporate_payment_links" in existing_tables:
        op.drop_table("corporate_payment_links")
