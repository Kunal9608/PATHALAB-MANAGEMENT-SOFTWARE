"""SQLAlchemy ORM Models & State Machine — Cashfree UPI Payment Attempts & Webhooks."""
import enum
import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from backend.app.core.db import Base


DEFAULT_CLINIC_UUID = uuid.UUID("00000000-0000-0000-0000-000000000000")


class PaymentStatusEnum(str, enum.Enum):
    CREATED = "CREATED"
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    REFUND_PENDING = "REFUND_PENDING"
    REFUNDED = "REFUNDED"
    REQUIRES_REVIEW = "REQUIRES_REVIEW"


VALID_PAYMENT_TRANSITIONS = {
    "CREATED": {"CREATED", "PENDING", "SUCCESS", "FAILED", "EXPIRED", "CANCELLED", "REQUIRES_REVIEW"},
    "PENDING": {"PENDING", "SUCCESS", "FAILED", "EXPIRED", "CANCELLED", "REQUIRES_REVIEW"},
    "SUCCESS": {"SUCCESS", "REFUND_PENDING", "REFUNDED", "REQUIRES_REVIEW"},
    # Late webhook or out-of-order gateway verification can move non-settled attempts to SUCCESS/REQUIRES_REVIEW
    "FAILED": {"FAILED", "SUCCESS", "REQUIRES_REVIEW"},
    "EXPIRED": {"EXPIRED", "SUCCESS", "REQUIRES_REVIEW"},
    "CANCELLED": {"CANCELLED", "SUCCESS", "REQUIRES_REVIEW"},
    "REFUND_PENDING": {"REFUND_PENDING", "REFUNDED", "SUCCESS", "REQUIRES_REVIEW"},
    "REFUNDED": {"REFUNDED"},
    "REQUIRES_REVIEW": {"REQUIRES_REVIEW", "SUCCESS", "REFUND_PENDING", "REFUNDED", "CANCELLED"},
}


def resolve_clinic_id(user) -> uuid.UUID:
    """Resolve stable clinic/tenant UUID from authenticated user branch_id or default tenant."""
    raw = getattr(user, "branch_id", None) if user is not None else None
    if isinstance(raw, uuid.UUID):
        return raw
    if raw:
        try:
            return uuid.UUID(str(raw))
        except ValueError:
            pass
    return DEFAULT_CLINIC_UUID


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"

    id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    clinic_id = Column(
        UUID(as_uuid=True),
        nullable=False,
        default=DEFAULT_CLINIC_UUID,
        server_default=text("'00000000-0000-0000-0000-000000000000'::uuid"),
    )
    registration_draft_id = Column(String(120), nullable=False)
    patient_id = Column(UUID(as_uuid=True), ForeignKey("patients.id"), nullable=True)
    invoice_ref = Column(String(120), nullable=False)
    cashier_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)

    provider = Column(String(32), nullable=False, default="cashfree", server_default=text("'cashfree'"))
    cashfree_order_id = Column(String(100), nullable=False, unique=True)
    payment_session_id = Column(Text, nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(8), nullable=False, default="INR", server_default=text("'INR'"))
    payment_method = Column(String(32), nullable=False, default="upi_qr", server_default=text("'upi_qr'"))
    status = Column(String(32), nullable=False, default="CREATED", server_default=text("'CREATED'"))
    gateway_order_status = Column(String(40), nullable=True)

    cf_payment_id = Column(String(100), nullable=True)
    bank_reference = Column(String(120), nullable=True)
    idempotency_key = Column(String(160), nullable=False)
    invoice_revision = Column(Integer, nullable=False, default=1, server_default=text("1"))
    bill_hash = Column(String(64), nullable=False)
    registration_payload = Column(JSONB, nullable=True)

    error_code = Column(String(80), nullable=True)
    error_message = Column(String(255), nullable=True)

    refund_id = Column(String(100), nullable=True)
    cf_refund_id = Column(String(100), nullable=True)
    refund_status = Column(String(32), nullable=True)
    refund_amount = Column(Numeric(12, 2), nullable=True)
    refund_reason = Column(String(255), nullable=True)

    overpayment_flag = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    reconciliation_note = Column(Text, nullable=True)

    expires_at = Column(DateTime(timezone=True), nullable=True)
    paid_at = Column(DateTime(timezone=True), nullable=True)
    last_verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )

    __table_args__ = (
        Index(
            "uq_payment_attempts_cf_payment_id",
            "cf_payment_id",
            unique=True,
            postgresql_where=text("cf_payment_id IS NOT NULL"),
            sqlite_where=text("cf_payment_id IS NOT NULL"),
        ),
        Index(
            "uq_payment_attempts_active_draft",
            "clinic_id",
            "registration_draft_id",
            unique=True,
            postgresql_where=text("status IN ('CREATED', 'PENDING')"),
            sqlite_where=text("status IN ('CREATED', 'PENDING')"),
        ),
        Index(
            "uq_payment_attempts_success_draft",
            "clinic_id",
            "registration_draft_id",
            unique=True,
            postgresql_where=text("status = 'SUCCESS' AND overpayment_flag = false"),
            sqlite_where=text("status = 'SUCCESS' AND overpayment_flag = 0"),
        ),
        Index("idx_payment_attempts_draft_created", "clinic_id", "registration_draft_id", "created_at"),
        Index(
            "idx_payment_attempts_patient",
            "patient_id",
            postgresql_where=text("patient_id IS NOT NULL"),
        ),
        Index(
            "idx_payment_attempts_refund_id",
            "refund_id",
            postgresql_where=text("refund_id IS NOT NULL"),
        ),
        Index(
            "idx_payment_attempts_cf_refund_id",
            "cf_refund_id",
            postgresql_where=text("cf_refund_id IS NOT NULL"),
        ),
        Index(
            "idx_payment_attempts_active_reconcile",
            "status",
            "last_verified_at",
            "created_at",
            postgresql_where=text("status IN ('CREATED', 'PENDING', 'REFUND_PENDING', 'REQUIRES_REVIEW')"),
        ),
    )


class PaymentWebhookEvent(Base):
    __tablename__ = "payment_webhook_events"

    id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    provider = Column(String(32), nullable=False, default="cashfree", server_default=text("'cashfree'"))
    event_key = Column(String(180), nullable=False, unique=True)
    event_type = Column(String(80), nullable=False)
    cashfree_order_id = Column(String(100), nullable=True, index=True)
    cf_payment_id = Column(String(100), nullable=True)
    signature_verified = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    processing_status = Column(String(32), nullable=False, default="processed", server_default=text("'processed'"))
    payload = Column(JSONB, nullable=False)
    received_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
    )
    processed_at = Column(DateTime(timezone=True), nullable=True)
