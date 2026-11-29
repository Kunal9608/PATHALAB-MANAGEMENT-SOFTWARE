"""
Corporate & Government Bulk Billing / Camp Invoice Management Models.
Pure SQLAlchemy 2.x models with PostgreSQL constraints and full typing.
"""
import uuid
import enum
from datetime import datetime, date, timezone
from decimal import Decimal
from sqlalchemy import (
    Column, String, Integer, SmallInteger, Enum, Numeric, Date,
    DateTime, ForeignKey, CheckConstraint, Boolean, Text, Index, text
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from backend.app.core.db import Base


class OrgTypeEnum(str, enum.Enum):
    private_company = "Private Company"
    government_department = "Government Department"
    psu = "PSU"
    school = "School"
    college = "College"
    factory = "Factory"
    ngo = "NGO"
    institution = "Institution"
    other = "Other"


class CampTypeEnum(str, enum.Enum):
    corporate_health = "Corporate Health Checkup"
    government_camp = "Government Health Camp"
    employee_screening = "Employee Screening"
    annual_health = "Annual Health Checkup"
    industrial_camp = "Industrial Health Camp"
    school_camp = "School Health Camp"
    college_camp = "College Health Camp"
    medical_screening = "Medical Screening"
    diagnostic_camp = "Diagnostic Camp"
    other = "Other"


class InvoiceStatusEnum(str, enum.Enum):
    draft = "draft"
    issued = "issued"
    partially_paid = "partially_paid"
    paid = "paid"
    overdue = "overdue"
    cancelled = "cancelled"


class PaymentModeEnum(str, enum.Enum):
    cash = "cash"
    upi = "upi"
    bank_transfer = "bank_transfer"
    neft = "neft"
    rtgs = "rtgs"
    cheque = "cheque"
    other = "other"


class CorporateCompany(Base):
    """Organization / Company profile master."""
    __tablename__ = "corporate_companies"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    company_name = Column(String(200), nullable=False, index=True)
    organization_type = Column(String(60), nullable=False, default=OrgTypeEnum.private_company.value)
    contact_person = Column(String(120), nullable=False)
    email = Column(String(255), nullable=False, index=True)
    alternate_email = Column(String(255), nullable=True)
    phone = Column(Text, nullable=False)
    alternate_phone = Column(Text, nullable=True)
    address_line1 = Column(Text, nullable=False)
    address_line2 = Column(Text, nullable=True)
    city = Column(String(100), nullable=False)
    district = Column(String(100), nullable=True)
    state = Column(String(100), nullable=False)
    pin = Column(String(10), nullable=False)
    country = Column(String(100), default="India")
    gstin = Column(Text, nullable=True, index=True)
    pan = Column(Text, nullable=True)
    registration_number = Column(Text, nullable=True)
    default_payment_terms = Column(String(255), nullable=True)
    default_due_days = Column(Integer, default=30)
    customer_code = Column(String(50), nullable=True, unique=True, index=True)
    notes = Column(Text, nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)

    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))
    deleted_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    camps = relationship("CorporateCamp", back_populates="company", cascade="all, delete-orphan")
    invoices = relationship("CorporateInvoice", back_populates="company")
    creator = relationship("User", foreign_keys=[created_by])


class CorporateCamp(Base):
    """Camp / Event details linked to a company."""
    __tablename__ = "corporate_camps"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    company_id = Column(UUID(as_uuid=True), ForeignKey("corporate_companies.id"), nullable=False, index=True)
    camp_name = Column(String(200), nullable=False, index=True)
    camp_type = Column(String(100), nullable=False, default=CampTypeEnum.corporate_health.value)
    location = Column(String(255), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    department = Column(String(120), nullable=True)
    branch = Column(String(120), nullable=True)
    project = Column(String(120), nullable=True)
    reference_id = Column(String(100), nullable=True)
    government_order_number = Column(String(100), nullable=True)
    work_order_number = Column(String(100), nullable=True)
    po_number = Column(String(100), nullable=True)
    internal_camp_id = Column(String(100), nullable=True)
    participant_count = Column(Integer, nullable=True)
    employee_count = Column(Integer, nullable=True)
    notes = Column(Text, nullable=True)

    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    company = relationship("CorporateCompany", back_populates="camps")
    invoices = relationship("CorporateInvoice", back_populates="camp")
    creator = relationship("User", foreign_keys=[created_by])


class CorporateInvoiceSequence(Base):
    """Concurrency-safe sequence table for corporate invoice numbering."""
    __tablename__ = "corporate_invoice_sequences"

    id = Column(Integer, primary_key=True, autoincrement=True)
    financial_year = Column(String(10), nullable=False, unique=True)
    current_number = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))


class CorporateInvoice(Base):
    """Consolidated Corporate / Camp Bulk Invoice."""
    __tablename__ = "corporate_invoices"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    invoice_number = Column(String(50), nullable=True, unique=True, index=True)
    company_id = Column(UUID(as_uuid=True), ForeignKey("corporate_companies.id"), nullable=False, index=True)
    camp_id = Column(UUID(as_uuid=True), ForeignKey("corporate_camps.id"), nullable=True, index=True)
    
    invoice_date = Column(Date, nullable=False, default=lambda: date.today(), index=True)
    due_date = Column(Date, nullable=False, index=True)
    payment_terms = Column(String(255), nullable=True)
    po_number = Column(String(100), nullable=True)
    government_order_number = Column(String(100), nullable=True)
    reference_number = Column(String(100), nullable=True)
    billing_period = Column(String(100), nullable=True)

    # Financial Breakdown
    subtotal = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    discount = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    discount_type = Column(String(20), default="fixed")  # percentage, fixed
    discount_rate = Column(Numeric(5, 2), default=Decimal("0.00"))
    taxable_amount = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    tax_type = Column(String(20), default="gst_split")  # gst_split (CGST+SGST), igst, none
    cgst = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    sgst = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    igst = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    additional_charges = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    additional_charges_description = Column(String(255), nullable=True)
    round_off = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    grand_total = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    paid_amount = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    outstanding_amount = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    amount_in_words = Column(String(255), nullable=True)

    status = Column(String(20), nullable=False, default=InvoiceStatusEnum.draft.value, index=True)
    notes = Column(Text, nullable=True)
    terms_and_conditions = Column(Text, nullable=True)

    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    issued_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    issued_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    cancellation_reason = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        CheckConstraint(
            "(subtotal >= 0) AND (discount >= 0) AND (discount <= subtotal) "
            "AND (grand_total >= 0) AND (paid_amount >= 0) AND (paid_amount <= grand_total) "
            "AND (outstanding_amount >= 0)",
            name="chk_corp_invoices_amounts"
        ),
        Index("idx_corp_inv_status_date", "status", "invoice_date"),
        Index("idx_corp_inv_company_status", "company_id", "status"),
    )

    # Relationships
    company = relationship("CorporateCompany", back_populates="invoices")
    camp = relationship("CorporateCamp", back_populates="invoices")
    items = relationship("CorporateInvoiceItem", back_populates="invoice", cascade="all, delete-orphan", order_by="CorporateInvoiceItem.item_order")
    payments = relationship("CorporatePayment", back_populates="invoice", cascade="all, delete-orphan", order_by="CorporatePayment.payment_date.desc()")
    email_logs = relationship("CorporateInvoiceEmailLog", back_populates="invoice", cascade="all, delete-orphan", order_by="CorporateInvoiceEmailLog.sent_at.desc()")
    creator = relationship("User", foreign_keys=[created_by])
    issuer = relationship("User", foreign_keys=[issued_by])
    canceller = relationship("User", foreign_keys=[cancelled_by])


class CorporateInvoiceItem(Base):
    """Line item in a corporate invoice."""
    __tablename__ = "corporate_invoice_items"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    invoice_id = Column(UUID(as_uuid=True), ForeignKey("corporate_invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    item_order = Column(Integer, nullable=False, default=1)
    service_id = Column(UUID(as_uuid=True), ForeignKey("tests.id"), nullable=True, index=True)
    item_type = Column(String(20), nullable=False, default="test")  # test, custom
    service_name = Column(String(200), nullable=False)
    category = Column(String(100), nullable=True)
    description = Column(Text, nullable=True)
    quantity = Column(Numeric(10, 2), nullable=False, default=Decimal("1.00"))
    unit = Column(String(50), nullable=False, default="test")
    rate = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    
    # Item-level discount
    discount_type = Column(String(20), default="percentage")  # percentage, fixed
    discount_value = Column(Numeric(12, 2), default=Decimal("0.00"))
    discount_amount = Column(Numeric(12, 2), default=Decimal("0.00"))
    taxable_amount = Column(Numeric(12, 2), default=Decimal("0.00"))

    # Item-level tax
    tax_rate = Column(Numeric(5, 2), default=Decimal("0.00"))
    cgst_rate = Column(Numeric(5, 2), default=Decimal("0.00"))
    cgst_amount = Column(Numeric(12, 2), default=Decimal("0.00"))
    sgst_rate = Column(Numeric(5, 2), default=Decimal("0.00"))
    sgst_amount = Column(Numeric(12, 2), default=Decimal("0.00"))
    igst_rate = Column(Numeric(5, 2), default=Decimal("0.00"))
    igst_amount = Column(Numeric(12, 2), default=Decimal("0.00"))
    total_amount = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))

    __table_args__ = (
        CheckConstraint(
            "(quantity > 0) AND (rate >= 0) AND (discount_amount >= 0) AND (total_amount >= 0)",
            name="chk_corp_items_quantities"
        ),
    )

    # Relationships
    invoice = relationship("CorporateInvoice", back_populates="items")
    service = relationship("Test", foreign_keys=[service_id])


class CorporatePayment(Base):
    """Payments made against a corporate invoice."""
    __tablename__ = "corporate_payments"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    invoice_id = Column(UUID(as_uuid=True), ForeignKey("corporate_invoices.id"), nullable=False, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    payment_date = Column(Date, nullable=False, default=lambda: date.today())
    payment_mode = Column(String(30), nullable=False, default=PaymentModeEnum.bank_transfer.value)
    transaction_reference = Column(String(100), nullable=True)
    bank_name = Column(String(100), nullable=True)
    cheque_number = Column(String(50), nullable=True)
    notes = Column(Text, nullable=True)

    recorded_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)

    __table_args__ = (
        CheckConstraint("amount > 0", name="chk_corp_payments_positive_amount"),
    )

    # Relationships
    invoice = relationship("CorporateInvoice", back_populates="payments")
    recorder = relationship("User", foreign_keys=[recorded_by])


class CorporateInvoiceEmailLog(Base):
    """Audit log of emails dispatched for corporate invoices."""
    __tablename__ = "corporate_invoice_email_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    invoice_id = Column(UUID(as_uuid=True), ForeignKey("corporate_invoices.id"), nullable=False, index=True)
    recipient = Column(String(255), nullable=False)
    cc = Column(String(255), nullable=True)
    bcc = Column(String(255), nullable=True)
    subject = Column(String(255), nullable=False)
    body_preview = Column(Text, nullable=True)
    attachment_name = Column(String(255), nullable=True)
    status = Column(String(20), nullable=False, default="sent")  # sent, failed, pending
    failure_reason = Column(Text, nullable=True)
    retry_count = Column(Integer, default=0, nullable=False)

    sent_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    sent_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)

    # Relationships
    invoice = relationship("CorporateInvoice", back_populates="email_logs")
    sender = relationship("User", foreign_keys=[sent_by])


class CorporatePaymentLink(Base):
    """Real-time Cashfree Payment Links generated for Corporate Invoices."""
    __tablename__ = "corporate_payment_links"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
                server_default=text("gen_random_uuid()"))
    invoice_id = Column(UUID(as_uuid=True), ForeignKey("corporate_invoices.id", ondelete="CASCADE"), nullable=False, index=True)
    company_id = Column(UUID(as_uuid=True), ForeignKey("corporate_companies.id", ondelete="CASCADE"), nullable=False, index=True)
    created_by = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=True, index=True)

    provider = Column(String(32), nullable=False, default="cashfree")
    link_id = Column(String(64), nullable=False, unique=True, index=True)
    cf_link_id = Column(String(64), nullable=True, index=True)
    link_url = Column(Text, nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    amount_paid = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    currency = Column(String(8), nullable=False, default="INR")
    status = Column(String(32), nullable=False, default="ACTIVE", index=True)
    gateway_status = Column(String(32), nullable=True)
    recipient_email = Column(String(255), nullable=True)

    cashfree_order_id = Column(String(64), nullable=True, index=True)
    cf_payment_id = Column(String(64), nullable=True, index=True)
    bank_reference = Column(String(64), nullable=True)
    payment_method = Column(String(40), nullable=True)

    corporate_payment_id = Column(UUID(as_uuid=True), ForeignKey("corporate_payments.id", ondelete="SET NULL"), nullable=True, index=True)

    refund_id = Column(String(64), nullable=True)
    cf_refund_id = Column(String(64), nullable=True)
    refund_status = Column(String(32), nullable=True)
    refund_amount = Column(Numeric(12, 2), nullable=True)
    refund_reason = Column(String(255), nullable=True)

    expires_at = Column(DateTime(timezone=True), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    last_verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc),
                        onupdate=lambda: datetime.now(timezone.utc))

    # Relationships
    invoice = relationship("CorporateInvoice", backref="payment_links")
    company = relationship("CorporateCompany")
    creator = relationship("User", foreign_keys=[created_by])
    corporate_payment = relationship("CorporatePayment", foreign_keys=[corporate_payment_id])
