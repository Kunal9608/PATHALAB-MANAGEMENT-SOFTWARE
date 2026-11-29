"""Cashfree UPI QR payment_attempts, payment_webhook_events, patient link, and strict RLS.

Revision ID: a8b9c0d1e2f3
Revises: f7a8b9c0d1e2
Create Date: 2026-11-29 17:30:00.000000
"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "a8b9c0d1e2f3"
down_revision: Union[str, None] = "f7a8b9c0d1e2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "payment_attempts" not in existing_tables:
        op.create_table(
            "payment_attempts",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column(
                "clinic_id",
                postgresql.UUID(as_uuid=True),
                nullable=False,
                server_default=sa.text("'00000000-0000-0000-0000-000000000000'::uuid"),
            ),
            sa.Column("registration_draft_id", sa.String(120), nullable=False),
            sa.Column("patient_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("patients.id"), nullable=True),
            sa.Column("invoice_ref", sa.String(120), nullable=False),
            sa.Column("cashier_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("provider", sa.String(32), nullable=False, server_default=sa.text("'cashfree'")),
            sa.Column("cashfree_order_id", sa.String(100), nullable=False, unique=True),
            sa.Column("payment_session_id", sa.Text(), nullable=False),
            sa.Column("amount", sa.Numeric(12, 2), nullable=False),
            sa.Column("currency", sa.String(8), nullable=False, server_default=sa.text("'INR'")),
            sa.Column("payment_method", sa.String(32), nullable=False, server_default=sa.text("'upi_qr'")),
            sa.Column("status", sa.String(32), nullable=False, server_default=sa.text("'CREATED'")),
            sa.Column("gateway_order_status", sa.String(40), nullable=True),
            sa.Column("cf_payment_id", sa.String(100), nullable=True),
            sa.Column("bank_reference", sa.String(120), nullable=True),
            sa.Column("idempotency_key", sa.String(160), nullable=False),
            sa.Column("invoice_revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
            sa.Column("bill_hash", sa.String(64), nullable=False),
            sa.Column("registration_payload", postgresql.JSONB(), nullable=True),
            sa.Column("error_code", sa.String(80), nullable=True),
            sa.Column("error_message", sa.String(255), nullable=True),
            sa.Column("refund_id", sa.String(100), nullable=True),
            sa.Column("cf_refund_id", sa.String(100), nullable=True),
            sa.Column("refund_status", sa.String(32), nullable=True),
            sa.Column("refund_amount", sa.Numeric(12, 2), nullable=True),
            sa.Column("refund_reason", sa.String(255), nullable=True),
            sa.Column("overpayment_flag", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("reconciliation_note", sa.Text(), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        )

    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_attempts_cf_payment_id "
        "ON payment_attempts (cf_payment_id) WHERE cf_payment_id IS NOT NULL;"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_attempts_active_draft "
        "ON payment_attempts (clinic_id, registration_draft_id) WHERE status IN ('CREATED', 'PENDING');"
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_attempts_success_draft "
        "ON payment_attempts (clinic_id, registration_draft_id) WHERE status = 'SUCCESS' AND overpayment_flag = false;"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_attempts_draft_created "
        "ON payment_attempts (clinic_id, registration_draft_id, created_at DESC);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_attempts_patient "
        "ON payment_attempts (patient_id) WHERE patient_id IS NOT NULL;"
    )

    if "payment_webhook_events" not in existing_tables:
        op.create_table(
            "payment_webhook_events",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("provider", sa.String(32), nullable=False, server_default=sa.text("'cashfree'")),
            sa.Column("event_key", sa.String(180), nullable=False, unique=True),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("cashfree_order_id", sa.String(100), nullable=True),
            sa.Column("cf_payment_id", sa.String(100), nullable=True),
            sa.Column("signature_verified", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("processing_status", sa.String(32), nullable=False, server_default=sa.text("'processed'")),
            sa.Column("payload", postgresql.JSONB(), nullable=False),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
            sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_payment_webhook_events_order_id "
        "ON payment_webhook_events (cashfree_order_id);"
    )

    # Link patients.payment_attempt_id (idempotent & strictly unique per non-deleted patient)
    patient_cols = {c["name"] for c in inspector.get_columns("patients")}
    if "payment_attempt_id" not in patient_cols:
        op.add_column(
            "patients",
            sa.Column(
                "payment_attempt_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("payment_attempts.id", ondelete="SET NULL", name="fk_patients_payment_attempt"),
                nullable=True,
            ),
        )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_patients_payment_attempt "
        "ON patients (payment_attempt_id) WHERE payment_attempt_id IS NOT NULL AND deleted_at IS NULL;"
    )

    # Strict non-permissive RLS policies matching enterprise security model
    op.execute("ALTER TABLE public.payment_attempts ENABLE ROW LEVEL SECURITY;")
    op.execute("ALTER TABLE public.payment_webhook_events ENABLE ROW LEVEL SECURITY;")

    op.execute("DROP POLICY IF EXISTS payment_attempts_select_policy ON public.payment_attempts;")
    op.execute("""
        CREATE POLICY payment_attempts_select_policy ON public.payment_attempts
        FOR SELECT
        USING (
            public.app_is_trusted_backend()
            OR public.app_current_role() = 'admin'
            OR (public.app_current_role() = 'staff' AND cashier_user_id = public.app_current_user_id())
        );
    """)
    op.execute("DROP POLICY IF EXISTS payment_attempts_insert_policy ON public.payment_attempts;")
    op.execute("""
        CREATE POLICY payment_attempts_insert_policy ON public.payment_attempts
        FOR INSERT
        WITH CHECK (
            public.app_is_trusted_backend()
            OR (
                public.app_current_role() IN ('admin', 'staff')
                AND cashier_user_id = public.app_current_user_id()
            )
        );
    """)
    op.execute("DROP POLICY IF EXISTS payment_attempts_update_policy ON public.payment_attempts;")
    op.execute("""
        CREATE POLICY payment_attempts_update_policy ON public.payment_attempts
        FOR UPDATE
        USING (
            public.app_is_trusted_backend()
            OR public.app_current_role() = 'admin'
            OR (public.app_current_role() = 'staff' AND cashier_user_id = public.app_current_user_id())
        )
        WITH CHECK (
            public.app_is_trusted_backend()
            OR public.app_current_role() = 'admin'
            OR (public.app_current_role() = 'staff' AND cashier_user_id = public.app_current_user_id())
        );
    """)
    op.execute("DROP POLICY IF EXISTS payment_attempts_delete_policy ON public.payment_attempts;")
    op.execute("""
        CREATE POLICY payment_attempts_delete_policy ON public.payment_attempts
        FOR DELETE
        USING (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
    """)

    op.execute("DROP POLICY IF EXISTS payment_webhook_events_backend_policy ON public.payment_webhook_events;")
    op.execute("""
        CREATE POLICY payment_webhook_events_backend_policy ON public.payment_webhook_events
        FOR ALL
        USING (public.app_is_trusted_backend() OR public.app_current_role() = 'admin')
        WITH CHECK (public.app_is_trusted_backend() OR public.app_current_role() = 'admin');
    """)

    op.execute("""
        DO $$
        BEGIN
            GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE payment_attempts, payment_webhook_events TO app_authenticated, app_service;
        EXCEPTION WHEN undefined_object THEN NULL;
        END $$;
    """)


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS uq_patients_payment_attempt;")
    bind = op.get_bind()
    patient_cols = {c["name"] for c in sa.inspect(bind).get_columns("patients")}
    if "payment_attempt_id" in patient_cols:
        op.drop_column("patients", "payment_attempt_id")
    op.execute("DROP TABLE IF EXISTS payment_webhook_events;")
    op.execute("DROP TABLE IF EXISTS payment_attempts;")
