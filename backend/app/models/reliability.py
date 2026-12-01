"""SQLAlchemy ORM Models — Enterprise Reliability, Atomic Counters, Idempotency & Outbox."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import (
    Column, String, Integer, BigInteger, Numeric, DateTime, Text, ForeignKey,
    UniqueConstraint, Index, text
)
from sqlalchemy.dialects.postgresql import UUID, JSONB

from backend.app.core.db import Base


class YearlyPatientCounter(Base):
    __tablename__ = "yearly_patient_counters"

    year = Column(Integer, primary_key=True)
    last_seq = Column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )


class YearlyStaffCounter(Base):
    __tablename__ = "yearly_staff_counters"

    year = Column(Integer, primary_key=True)
    last_seq = Column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )


class YearlyAdminCounter(Base):
    __tablename__ = "yearly_admin_counters"

    year = Column(Integer, primary_key=True)
    last_seq = Column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"

    id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id = Column(String(64), nullable=False)
    operation = Column(String(120), nullable=False)
    idempotency_key = Column(String(255), nullable=False)
    request_hash = Column(String(64), nullable=False)
    status = Column(String(20), nullable=False, default="processing", server_default=text("'processing'"))
    response_status = Column(Integer, nullable=True)
    response_body = Column(JSONB, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "operation", "idempotency_key", name="uq_idempotency_user_op_key"),
        Index("idx_idempotency_expires_at", "expires_at"),
    )


class AuditOutbox(Base):
    __tablename__ = "audit_outbox"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    actor_user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    action = Column(String(60), nullable=False)
    entity_type = Column(String(40), nullable=True)
    entity_id = Column(UUID(as_uuid=True), nullable=True)
    before_value = Column(JSONB, nullable=True)
    after_value = Column(JSONB, nullable=True)
    ip_address = Column(String(45), nullable=True)
    occurred_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
    status = Column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    attempts = Column(Integer, nullable=False, default=0, server_default=text("0"))
    max_attempts = Column(Integer, nullable=False, default=10, server_default=text("10"))
    next_retry_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
    last_error = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )

    __table_args__ = (
        Index("idx_audit_outbox_status_retry", "status", "next_retry_at", "id"),
    )


class BackgroundJob(Base):
    __tablename__ = "background_jobs"

    id = Column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    job_type = Column(String(60), nullable=False)
    idempotency_key = Column(String(255), nullable=True, unique=True)
    payload = Column(JSONB, nullable=False)
    status = Column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    attempts = Column(Integer, nullable=False, default=0, server_default=text("0"))
    max_attempts = Column(Integer, nullable=False, default=5, server_default=text("5"))
    next_retry_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
    locked_at = Column(DateTime(timezone=True), nullable=True)
    locked_by = Column(String(100), nullable=True)
    claim_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("idx_background_jobs_pending", "status", "next_retry_at", "created_at"),
    )


class PatientGlobalSummary(Base):
    """16-shard transactional rollup for O(1) pending_reports and outstanding_due across 50M+ patients."""
    __tablename__ = "patient_global_summary"

    shard_id = Column(Integer, primary_key=True)
    pending_count = Column(BigInteger, nullable=False, default=0, server_default=text("0"))
    outstanding_due = Column(Numeric(16, 2), nullable=False, default=0, server_default=text("0.00"))
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=text("now()"),
        nullable=False,
    )
