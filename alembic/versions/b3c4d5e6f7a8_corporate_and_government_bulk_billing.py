"""corporate_and_government_bulk_billing

Revision ID: b3c4d5e6f7a8
Revises: a2b3c4d5e6f7
Create Date: 2026-11-24 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.engine.reflection import Inspector
from sqlalchemy.dialects.postgresql import UUID

# revision identifiers, used by Alembic.
revision = 'b3c4d5e6f7a8'
down_revision = 'a2b3c4d5e6f7'
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    existing_tables = set(inspector.get_table_names())
    is_postgres = conn.dialect.name == "postgresql"
    uuid_type = UUID(as_uuid=True) if is_postgres else sa.String(36)
    server_default_uuid = sa.text("gen_random_uuid()") if is_postgres else None

    # 1. Corporate Companies Master Table
    if "corporate_companies" not in existing_tables:
        op.create_table(
            "corporate_companies",
            sa.Column("id", uuid_type, primary_key=True, server_default=server_default_uuid),
            sa.Column("company_name", sa.String(200), nullable=False),
            sa.Column("organization_type", sa.String(60), nullable=False, server_default="Private Company"),
            sa.Column("contact_person", sa.String(120), nullable=False),
            sa.Column("email", sa.String(255), nullable=False),
            sa.Column("alternate_email", sa.String(255), nullable=True),
            sa.Column("phone", sa.Text(), nullable=False),
            sa.Column("alternate_phone", sa.Text(), nullable=True),
            sa.Column("address_line1", sa.Text(), nullable=False),
            sa.Column("address_line2", sa.Text(), nullable=True),
            sa.Column("city", sa.String(100), nullable=False),
            sa.Column("district", sa.String(100), nullable=True),
            sa.Column("state", sa.String(100), nullable=False),
            sa.Column("pin", sa.String(10), nullable=False),
            sa.Column("country", sa.String(100), server_default="India"),
            sa.Column("gstin", sa.Text(), nullable=True),
            sa.Column("pan", sa.Text(), nullable=True),
            sa.Column("registration_number", sa.Text(), nullable=True),
            sa.Column("default_payment_terms", sa.String(255), nullable=True),
            sa.Column("default_due_days", sa.Integer(), server_default="30"),
            sa.Column("customer_code", sa.String(50), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
            sa.Column("created_by", uuid_type, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_corporate_companies_company_name", "corporate_companies", ["company_name"])
        op.create_index("ix_corporate_companies_email", "corporate_companies", ["email"])
        op.create_index("ix_corporate_companies_gstin", "corporate_companies", ["gstin"])
        op.create_index("ix_corporate_companies_customer_code", "corporate_companies", ["customer_code"])
        op.create_index("ix_corporate_companies_created_by", "corporate_companies", ["created_by"])
        op.create_index("ix_corporate_companies_created_at", "corporate_companies", ["created_at"])

    # 2. Corporate Camps Table
    if "corporate_camps" not in existing_tables:
        op.create_table(
            "corporate_camps",
            sa.Column("id", uuid_type, primary_key=True, server_default=server_default_uuid),
            sa.Column("company_id", uuid_type, sa.ForeignKey("corporate_companies.id"), nullable=False),
            sa.Column("camp_name", sa.String(200), nullable=False),
            sa.Column("camp_type", sa.String(100), nullable=False, server_default="Corporate Health Checkup"),
            sa.Column("location", sa.String(255), nullable=False),
            sa.Column("start_date", sa.Date(), nullable=False),
            sa.Column("end_date", sa.Date(), nullable=False),
            sa.Column("department", sa.String(120), nullable=True),
            sa.Column("branch", sa.String(120), nullable=True),
            sa.Column("project", sa.String(120), nullable=True),
            sa.Column("reference_id", sa.String(100), nullable=True),
            sa.Column("government_order_number", sa.String(100), nullable=True),
            sa.Column("work_order_number", sa.String(100), nullable=True),
            sa.Column("po_number", sa.String(100), nullable=True),
            sa.Column("internal_camp_id", sa.String(100), nullable=True),
            sa.Column("participant_count", sa.Integer(), nullable=True),
            sa.Column("employee_count", sa.Integer(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("created_by", uuid_type, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_corporate_camps_company_id", "corporate_camps", ["company_id"])
        op.create_index("ix_corporate_camps_camp_name", "corporate_camps", ["camp_name"])
        op.create_index("ix_corporate_camps_created_by", "corporate_camps", ["created_by"])

    # 3. Corporate Invoice Sequences Table
    if "corporate_invoice_sequences" not in existing_tables:
        op.create_table(
            "corporate_invoice_sequences",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("financial_year", sa.String(10), nullable=False, unique=True),
            sa.Column("current_number", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )

    # 4. Corporate Invoices Table
    if "corporate_invoices" not in existing_tables:
        op.create_table(
            "corporate_invoices",
            sa.Column("id", uuid_type, primary_key=True, server_default=server_default_uuid),
            sa.Column("invoice_number", sa.String(50), nullable=True, unique=True),
            sa.Column("company_id", uuid_type, sa.ForeignKey("corporate_companies.id"), nullable=False),
            sa.Column("camp_id", uuid_type, sa.ForeignKey("corporate_camps.id"), nullable=True),
            sa.Column("invoice_date", sa.Date(), nullable=False),
            sa.Column("due_date", sa.Date(), nullable=False),
            sa.Column("payment_terms", sa.String(255), nullable=True),
            sa.Column("po_number", sa.String(100), nullable=True),
            sa.Column("government_order_number", sa.String(100), nullable=True),
            sa.Column("reference_number", sa.String(100), nullable=True),
            sa.Column("billing_period", sa.String(100), nullable=True),

            sa.Column("subtotal", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("discount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("discount_type", sa.String(20), server_default="fixed"),
            sa.Column("discount_rate", sa.Numeric(5, 2), server_default="0.00"),
            sa.Column("taxable_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("tax_type", sa.String(20), server_default="gst_split"),
            sa.Column("cgst", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("sgst", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("igst", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("additional_charges", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("additional_charges_description", sa.String(255), nullable=True),
            sa.Column("round_off", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("grand_total", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("paid_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("outstanding_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("amount_in_words", sa.String(255), nullable=True),

            sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("terms_and_conditions", sa.Text(), nullable=True),

            sa.Column("created_by", uuid_type, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("issued_by", uuid_type, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancelled_by", uuid_type, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancellation_reason", sa.Text(), nullable=True),

            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_corporate_invoices_invoice_number", "corporate_invoices", ["invoice_number"])
        op.create_index("ix_corporate_invoices_company_id", "corporate_invoices", ["company_id"])
        op.create_index("ix_corporate_invoices_camp_id", "corporate_invoices", ["camp_id"])
        op.create_index("ix_corporate_invoices_invoice_date", "corporate_invoices", ["invoice_date"])
        op.create_index("ix_corporate_invoices_due_date", "corporate_invoices", ["due_date"])
        op.create_index("ix_corporate_invoices_status", "corporate_invoices", ["status"])
        op.create_index("ix_corporate_invoices_created_by", "corporate_invoices", ["created_by"])
        op.create_index("ix_corporate_invoices_created_at", "corporate_invoices", ["created_at"])
        op.create_index("idx_corp_inv_status_date", "corporate_invoices", ["status", "invoice_date"])
        op.create_index("idx_corp_inv_company_status", "corporate_invoices", ["company_id", "status"])

        op.create_check_constraint(
            "chk_corp_invoices_amounts",
            "corporate_invoices",
            "(subtotal >= 0) AND (discount >= 0) AND (discount <= subtotal) "
            "AND (grand_total >= 0) AND (paid_amount >= 0) AND (paid_amount <= grand_total) "
            "AND (outstanding_amount >= 0)"
        )

    # 5. Corporate Invoice Line Items Table
    if "corporate_invoice_items" not in existing_tables:
        op.create_table(
            "corporate_invoice_items",
            sa.Column("id", uuid_type, primary_key=True, server_default=server_default_uuid),
            sa.Column("invoice_id", uuid_type, sa.ForeignKey("corporate_invoices.id", ondelete="CASCADE"), nullable=False),
            sa.Column("item_order", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("service_id", uuid_type, sa.ForeignKey("tests.id"), nullable=True),
            sa.Column("item_type", sa.String(20), nullable=False, server_default="test"),
            sa.Column("service_name", sa.String(200), nullable=False),
            sa.Column("category", sa.String(100), nullable=True),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("quantity", sa.Numeric(10, 2), nullable=False, server_default="1.00"),
            sa.Column("unit", sa.String(50), nullable=False, server_default="test"),
            sa.Column("rate", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
            sa.Column("discount_type", sa.String(20), server_default="percentage"),
            sa.Column("discount_value", sa.Numeric(12, 2), server_default="0.00"),
            sa.Column("discount_amount", sa.Numeric(12, 2), server_default="0.00"),
            sa.Column("taxable_amount", sa.Numeric(12, 2), server_default="0.00"),
            sa.Column("tax_rate", sa.Numeric(5, 2), server_default="0.00"),
            sa.Column("cgst_rate", sa.Numeric(5, 2), server_default="0.00"),
            sa.Column("cgst_amount", sa.Numeric(12, 2), server_default="0.00"),
            sa.Column("sgst_rate", sa.Numeric(5, 2), server_default="0.00"),
            sa.Column("sgst_amount", sa.Numeric(12, 2), server_default="0.00"),
            sa.Column("igst_rate", sa.Numeric(5, 2), server_default="0.00"),
            sa.Column("igst_amount", sa.Numeric(12, 2), server_default="0.00"),
            sa.Column("total_amount", sa.Numeric(12, 2), nullable=False, server_default="0.00"),
        )
        op.create_index("ix_corporate_invoice_items_invoice_id", "corporate_invoice_items", ["invoice_id"])
        op.create_index("ix_corporate_invoice_items_service_id", "corporate_invoice_items", ["service_id"])

        op.create_check_constraint(
            "chk_corp_items_quantities",
            "corporate_invoice_items",
            "(quantity > 0) AND (rate >= 0) AND (discount_amount >= 0) AND (total_amount >= 0)"
        )

    # 6. Corporate Payments Table
    if "corporate_payments" not in existing_tables:
        op.create_table(
            "corporate_payments",
            sa.Column("id", uuid_type, primary_key=True, server_default=server_default_uuid),
            sa.Column("invoice_id", uuid_type, sa.ForeignKey("corporate_invoices.id"), nullable=False),
            sa.Column("amount", sa.Numeric(12, 2), nullable=False),
            sa.Column("payment_date", sa.Date(), nullable=False),
            sa.Column("payment_mode", sa.String(30), nullable=False, server_default="bank_transfer"),
            sa.Column("transaction_reference", sa.String(100), nullable=True),
            sa.Column("bank_name", sa.String(100), nullable=True),
            sa.Column("cheque_number", sa.String(50), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("recorded_by", uuid_type, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_corporate_payments_invoice_id", "corporate_payments", ["invoice_id"])
        op.create_index("ix_corporate_payments_payment_date", "corporate_payments", ["payment_date"])
        op.create_index("ix_corporate_payments_recorded_by", "corporate_payments", ["recorded_by"])

        op.create_check_constraint(
            "chk_corp_payments_positive_amount",
            "corporate_payments",
            "amount > 0"
        )

    # 7. Corporate Invoice Email Logs Table
    if "corporate_invoice_email_logs" not in existing_tables:
        op.create_table(
            "corporate_invoice_email_logs",
            sa.Column("id", uuid_type, primary_key=True, server_default=server_default_uuid),
            sa.Column("invoice_id", uuid_type, sa.ForeignKey("corporate_invoices.id"), nullable=False),
            sa.Column("recipient", sa.String(255), nullable=False),
            sa.Column("cc", sa.String(255), nullable=True),
            sa.Column("bcc", sa.String(255), nullable=True),
            sa.Column("subject", sa.String(255), nullable=False),
            sa.Column("body_preview", sa.Text(), nullable=True),
            sa.Column("attachment_name", sa.String(255), nullable=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="sent"),
            sa.Column("failure_reason", sa.Text(), nullable=True),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sent_by", uuid_type, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("sent_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_corporate_invoice_email_logs_invoice_id", "corporate_invoice_email_logs", ["invoice_id"])
        op.create_index("ix_corporate_invoice_email_logs_sent_by", "corporate_invoice_email_logs", ["sent_by"])
        op.create_index("ix_corporate_invoice_email_logs_sent_at", "corporate_invoice_email_logs", ["sent_at"])


def downgrade() -> None:
    conn = op.get_bind()
    inspector = Inspector.from_engine(conn)
    existing_tables = set(inspector.get_table_names())

    for t in [
        "corporate_invoice_email_logs",
        "corporate_payments",
        "corporate_invoice_items",
        "corporate_invoices",
        "corporate_invoice_sequences",
        "corporate_camps",
        "corporate_companies"
    ]:
        if t in existing_tables:
            op.drop_table(t)
