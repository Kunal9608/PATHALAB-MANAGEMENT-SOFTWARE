"""Pydantic Schemas — Cashfree Dynamic UPI QR Payments & Refunds."""
from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator


class CashfreeOrderRequest(BaseModel):
    registration_draft_id: str = Field(..., min_length=6, max_length=120)
    test_ids: List[uuid.UUID] = Field(..., min_length=1)
    discount_amount: Decimal = Field(default=Decimal("0.00"), ge=0)
    amount_paid: Decimal = Field(..., gt=0)
    customer_phone: Optional[str] = Field(None, max_length=15)
    customer_ref: Optional[str] = Field(None, max_length=64)
    force_new_if_amount_changed: bool = True

    @field_validator("registration_draft_id")
    @classmethod
    def sanitize_draft_id(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned or any(ch in cleaned for ch in ("\x00", " ", "/", "\\")):
            raise ValueError("Invalid registration_draft_id format")
        return cleaned


class CashfreePaymentResponse(BaseModel):
    payment_attempt_id: uuid.UUID
    registration_draft_id: str
    invoice_ref: str
    patient_id: Optional[uuid.UUID] = None
    cashfree_order_id: str
    payment_session_id: str
    cashfree_env: str
    amount: Decimal
    currency: str
    payment_method: str
    status: str
    gateway_order_status: Optional[str] = None
    cf_payment_id: Optional[str] = None
    bank_reference: Optional[str] = None
    invoice_revision: int
    overpayment_flag: bool = False
    reused: bool = False
    reconciliation_note: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    refund_id: Optional[str] = None
    refund_status: Optional[str] = None
    refund_amount: Optional[Decimal] = None
    expires_at: Optional[datetime] = None
    paid_at: Optional[datetime] = None
    last_verified_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class CashfreeDraftStatusResponse(BaseModel):
    has_attempt: bool
    active_attempt: Optional[CashfreePaymentResponse] = None
    successful_attempt: Optional[CashfreePaymentResponse] = None
    latest_attempt: Optional[CashfreePaymentResponse] = None
    blocks_cash_payment: bool = False
    message: Optional[str] = None


class CashfreeCancelRequest(BaseModel):
    reason: Optional[str] = Field(default="Staff switched or cancelled pending UPI QR", max_length=200)


class CashfreeRefundRequest(BaseModel):
    refund_amount: Optional[Decimal] = Field(None, gt=0)
    refund_reason: str = Field(..., min_length=3, max_length=255)
    cancel_order: Optional[bool] = None


class PatientDueOrderRequest(BaseModel):
    amount: Optional[Decimal] = Field(None, gt=0)
    force_new_if_amount_changed: bool = True


class PatientDueStatusResponse(BaseModel):
    patient_id: uuid.UUID
    patient_code: str
    total_amount: Decimal
    discount_amount: Decimal
    net_payable: Decimal
    amount_paid: Decimal
    due_amount: Decimal
    payment_mode: Optional[str] = None
    blocks_cash_payment: bool = False
    settled: bool = False
    active_attempt: Optional[CashfreePaymentResponse] = None
    successful_attempt: Optional[CashfreePaymentResponse] = None
    latest_attempt: Optional[CashfreePaymentResponse] = None
    message: Optional[str] = None


class PatientDueSettleRequest(BaseModel):
    payment_mode: str = Field(..., pattern="^(cash|qr)$")
    payment_attempt_id: Optional[uuid.UUID] = None
    amount: Optional[Decimal] = Field(None, gt=0)


class PatientDueSettleResponse(BaseModel):
    settled: bool
    already_settled: bool = False
    patient_id: uuid.UUID
    patient_code: str
    total_amount: Decimal
    discount_amount: Decimal
    amount_paid: Decimal
    amount_due: Decimal
    payment_mode: str
    payment_attempt_id: Optional[uuid.UUID] = None
    message: str


class AdminPaymentItem(BaseModel):
    id: uuid.UUID
    registration_draft_id: str
    invoice_ref: str
    payment_source: str
    patient_id: Optional[uuid.UUID] = None
    patient_code: Optional[str] = None
    patient_name: Optional[str] = None
    patient_mobile: Optional[str] = None
    cashier_user_id: Optional[uuid.UUID] = None
    cashier_name: Optional[str] = None
    provider: str
    cashfree_env: str
    cashfree_order_id: str
    amount: Decimal
    currency: str
    payment_method: str
    status: str
    gateway_order_status: Optional[str] = None
    cf_payment_id: Optional[str] = None
    bank_reference: Optional[str] = None
    overpayment_flag: bool = False
    reconciliation_note: Optional[str] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    refund_id: Optional[str] = None
    cf_refund_id: Optional[str] = None
    refund_status: Optional[str] = None
    refund_amount: Optional[Decimal] = None
    refund_reason: Optional[str] = None
    paid_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    last_verified_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class AdminPaymentSummary(BaseModel):
    cashfree_configured: bool
    cashfree_env: str
    total_collected: Decimal = Decimal("0.00")
    today_collected: Decimal = Decimal("0.00")
    refunded_total: Decimal = Decimal("0.00")
    net_collected: Decimal = Decimal("0.00")
    total_transactions: int = 0
    success_count: int = 0
    pending_count: int = 0
    failed_count: int = 0
    refund_pending_count: int = 0
    refunded_count: int = 0
    review_count: int = 0


class AdminPaymentListResponse(BaseModel):
    items: List[AdminPaymentItem]
    total: int
    page: int
    page_size: int
    summary: AdminPaymentSummary


class AdminPaymentBulkSyncResponse(BaseModel):
    checked: int
    updated: int
    message: str


class AdminCorporatePaymentItem(BaseModel):
    id: uuid.UUID
    invoice_id: uuid.UUID
    invoice_number: Optional[str] = None
    invoice_status: Optional[str] = None
    invoice_grand_total: Decimal = Decimal("0.00")
    invoice_outstanding_amount: Decimal = Decimal("0.00")
    company_id: uuid.UUID
    company_name: Optional[str] = None
    camp_name: Optional[str] = None
    recipient_email: Optional[str] = None
    created_by_name: Optional[str] = None
    cashfree_env: str = "sandbox"
    link_id: str
    cf_link_id: Optional[str] = None
    link_url: str
    amount: Decimal
    amount_paid: Decimal = Decimal("0.00")
    currency: str = "INR"
    status: str
    gateway_status: Optional[str] = None
    cashfree_order_id: Optional[str] = None
    cf_payment_id: Optional[str] = None
    bank_reference: Optional[str] = None
    payment_method: Optional[str] = None
    corporate_payment_id: Optional[uuid.UUID] = None
    refund_id: Optional[str] = None
    cf_refund_id: Optional[str] = None
    refund_status: Optional[str] = None
    refund_amount: Optional[Decimal] = None
    refund_reason: Optional[str] = None
    expires_at: Optional[datetime] = None
    paid_at: Optional[datetime] = None
    last_verified_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class AdminCorporatePaymentSummary(BaseModel):
    cashfree_configured: bool
    cashfree_env: str
    total_collected: Decimal = Decimal("0.00")
    today_collected: Decimal = Decimal("0.00")
    active_pending_amount: Decimal = Decimal("0.00")
    refunded_total: Decimal = Decimal("0.00")
    total_links: int = 0
    paid_count: int = 0
    active_count: int = 0
    expired_count: int = 0
    refunded_count: int = 0


class AdminCorporatePaymentListResponse(BaseModel):
    items: List[AdminCorporatePaymentItem]
    total: int
    page: int
    page_size: int
    summary: AdminCorporatePaymentSummary
