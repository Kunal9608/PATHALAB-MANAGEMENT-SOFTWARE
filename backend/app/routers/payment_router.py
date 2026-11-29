"""
FastAPI Router for Cashfree Dynamic UPI QR Payments & Webhook Verification.
"""
from __future__ import annotations

import uuid
from typing import Optional
from fastapi import APIRouter, Depends, Header, Query, Request, Response
from sqlalchemy.orm import Session

from backend.app.core.db import get_db
from backend.app.core.limiter import limiter
from backend.app.dependencies import get_current_user, get_idempotency_key, require_admin
from backend.app.schemas.corporate_billing import CorporatePaymentLinkResponse
from backend.app.schemas.payment import (
    AdminCorporatePaymentListResponse,
    AdminPaymentBulkSyncResponse,
    AdminPaymentListResponse,
    CashfreeCancelRequest,
    CashfreeDraftStatusResponse,
    CashfreeOrderRequest,
    CashfreePaymentResponse,
    CashfreeRefundRequest,
    PatientDueOrderRequest,
    PatientDueSettleRequest,
    PatientDueSettleResponse,
    PatientDueStatusResponse,
)
from backend.app.services import corporate_payment_link_service, idempotency_service, payment_service

router = APIRouter(tags=["Cashfree Payments"])


@router.post("/api/payments/cashfree/order", response_model=CashfreePaymentResponse)
@limiter.limit("120/minute")
def create_or_get_cashfree_order(
    payload: CashfreeOrderRequest,
    request: Request,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """
    Create or safely reuse an active Cashfree UPI QR order for a Patient Add registration draft.
    Never creates duplicate gateway orders for unchanged bills during UPI/Cash toggling or retries.
    """
    req_hash = idempotency_service.compute_request_hash(
        payload.model_dump(mode="json"), endpoint="POST:/api/payments/cashfree/order"
    )
    idem_key = idempotency_key or f"cf-{payload.registration_draft_id}-{req_hash[:16]}"
    # Orchestrate directly against PostgreSQL advisory lock & partial unique indexes so live
    # webhook/reconciliation status transitions (PENDING -> SUCCESS) are never masked by stale cache.
    return payment_service.create_or_reuse_upi_order(
        db, payload, current_user, idempotency_key=idem_key
    )


@router.get("/api/payments/draft/{registration_draft_id}/active", response_model=CashfreeDraftStatusResponse)
@limiter.limit("240/minute")
def get_draft_payment_status(
    registration_draft_id: str,
    request: Request,
    reconcile: bool = True,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Recover existing pending/successful UPI payment for a draft on page reload or Cash toggle."""
    return payment_service.get_draft_payment_state(db, registration_draft_id, current_user, reconcile=reconcile)


@router.get("/api/payments/corporate/status")
@limiter.limit("60/minute")
def verify_corporate_link_admin_status(
    request: Request,
    link_id: str = Query(..., min_length=4, max_length=64),
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: reconciles corporate Cashfree payment link and returns invoice settlement status."""
    return corporate_payment_link_service.public_verify_corporate_payment_link(db, link_id)


@router.get("/api/payments/{payment_id}/status", response_model=CashfreePaymentResponse)
@limiter.limit("300/minute")
def get_payment_status(
    payment_id: uuid.UUID,
    request: Request,
    reconcile: bool = True,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authorize staff ownership and return server-verified (reconciled) payment status."""
    return payment_service.get_payment_status(db, payment_id, current_user, reconcile=reconcile)


@router.post("/api/payments/{payment_id}/reconcile", response_model=CashfreePaymentResponse)
@limiter.limit("60/minute")
def reconcile_payment_status(
    payment_id: uuid.UUID,
    request: Request,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Explicit server-side reconciliation against Cashfree API (never accepts client payment truth)."""
    return payment_service.get_payment_status(db, payment_id, current_user, reconcile=True)


@router.post("/api/payments/{payment_id}/cancel", response_model=CashfreePaymentResponse)
@limiter.limit("60/minute")
def cancel_pending_payment(
    payment_id: uuid.UUID,
    request: Request,
    payload: CashfreeCancelRequest | None = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Verify payment isn't already paid before terminating an active unpaid Cashfree order."""
    reason = payload.reason if payload and payload.reason else "Cancelled by staff"
    return payment_service.cancel_pending_attempt(db, payment_id, reason, current_user)


@router.post("/api/payments/{payment_id}/refund", response_model=CashfreePaymentResponse)
@limiter.limit("30/minute")
def refund_payment(
    payment_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    request: Request,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: initiate verified Cashfree refund (tracked as REFUND_PENDING until confirmed)."""
    return payment_service.initiate_refund(db, payment_id, payload, current_admin)


@router.post("/api/webhooks/cashfree")
async def cashfree_webhook(
    request: Request,
    db: Session = Depends(get_db),
):
    """
    Public Cashfree webhook receiver.
    Authenticated strictly via HMAC-SHA256 verification on exact raw request bytes before JSON parsing.
    """
    raw_body = await request.body()
    return payment_service.process_cashfree_webhook(db, dict(request.headers), raw_body)


@router.post("/api/payments/patient-due/{patient_id}/order", response_model=CashfreePaymentResponse)
@limiter.limit("120/minute")
def create_or_get_patient_due_order(
    patient_id: uuid.UUID,
    request: Request,
    payload: PatientDueOrderRequest | None = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """Create or reuse an active Cashfree UPI QR order for collecting an existing patient's dues."""
    req_payload = payload or PatientDueOrderRequest()
    req_hash = idempotency_service.compute_request_hash(
        req_payload.model_dump(mode="json"), endpoint=f"POST:/api/payments/patient-due/{patient_id}/order"
    )
    idem_key = idempotency_key or f"cf-due-{patient_id}-{req_hash[:16]}"
    return payment_service.create_or_reuse_patient_due_order(
        db, patient_id, req_payload, current_user, idempotency_key=idem_key
    )


@router.get("/api/payments/patient-due/{patient_id}/status", response_model=PatientDueStatusResponse)
@limiter.limit("240/minute")
def get_patient_due_status(
    patient_id: uuid.UUID,
    request: Request,
    reconcile: bool = True,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return patient's current due balance + reconciled active/successful Cashfree due QR session."""
    return payment_service.get_patient_due_state(db, patient_id, current_user, reconcile=reconcile)


@router.post("/api/payments/patient-due/{patient_id}/settle", response_model=PatientDueSettleResponse)
@limiter.limit("60/minute")
def settle_patient_due(
    patient_id: uuid.UUID,
    payload: PatientDueSettleRequest,
    request: Request,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Settle patient's remaining dues via Cashfree-verified UPI QR or guarded Cash collection."""
    return payment_service.settle_patient_due(db, patient_id, payload, current_user)


@router.post("/api/payments/patient-due/{patient_id}/release-without-payment")
@limiter.limit("60/minute")
def release_without_payment(
    patient_id: uuid.UUID,
    request: Request,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Record report release/view without clearing remaining dues (auto-credits if UPI actually succeeded)."""
    return payment_service.release_patient_without_payment(db, patient_id, current_user)


@router.get("/api/payments/admin/transactions", response_model=AdminPaymentListResponse)
@limiter.limit("120/minute")
def list_admin_payments(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: Optional[str] = Query(None, max_length=120),
    status: Optional[str] = Query(None, max_length=40),
    from_date: Optional[str] = Query(None, max_length=16),
    to_date: Optional[str] = Query(None, max_length=16),
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: paginated Cashfree UPI payment tracking ledger & KPI summary."""
    return payment_service.list_admin_payments(
        db,
        current_admin,
        page=page,
        page_size=page_size,
        q=q,
        status=status,
        from_date=from_date,
        to_date=to_date,
    )


@router.post("/api/payments/admin/sync-pending", response_model=AdminPaymentBulkSyncResponse)
@limiter.limit("20/minute")
def sync_pending_admin_payments(
    request: Request,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: reconcile pending UPI orders and pending refunds directly with Cashfree."""
    return payment_service.sync_pending_admin_payments(db, current_admin)


@router.get("/api/payments/admin/export-csv")
@limiter.limit("30/minute")
def export_admin_payments_csv(
    request: Request,
    q: Optional[str] = Query(None, max_length=120),
    status: Optional[str] = Query(None, max_length=40),
    from_date: Optional[str] = Query(None, max_length=16),
    to_date: Optional[str] = Query(None, max_length=16),
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: export filtered Cashfree UPI payment ledger to CSV."""
    csv_body = payment_service.export_admin_payments_csv(
        db,
        current_admin,
        q=q,
        status=status,
        from_date=from_date,
        to_date=to_date,
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="cashfree_payments.csv"'},
    )


# ── Corporate Billing Cashfree Payment Links & Admin Section ──────────────────


@router.get("/api/payments/admin/corporate/transactions", response_model=AdminCorporatePaymentListResponse)
@limiter.limit("120/minute")
def list_admin_corporate_payments(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    q: Optional[str] = Query(None, max_length=120),
    status: Optional[str] = Query(None, max_length=40),
    from_date: Optional[str] = Query(None, max_length=16),
    to_date: Optional[str] = Query(None, max_length=16),
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: paginated Corporate Billing Cashfree Payment Links ledger & KPI summary."""
    return corporate_payment_link_service.list_admin_corporate_payments(
        db,
        page=page,
        page_size=page_size,
        q=q,
        status=status,
        from_date=from_date,
        to_date=to_date,
    )


@router.post("/api/payments/admin/corporate/sync-pending", response_model=AdminPaymentBulkSyncResponse)
@limiter.limit("20/minute")
def sync_pending_corporate_payments(
    request: Request,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: reconcile active/pending corporate Cashfree payment links and auto-settle invoices."""
    return corporate_payment_link_service.sync_pending_corporate_payments(db, current_admin)


@router.get("/api/payments/admin/corporate/export-csv")
@limiter.limit("30/minute")
def export_admin_corporate_payments_csv(
    request: Request,
    q: Optional[str] = Query(None, max_length=120),
    status: Optional[str] = Query(None, max_length=40),
    from_date: Optional[str] = Query(None, max_length=16),
    to_date: Optional[str] = Query(None, max_length=16),
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: export filtered Corporate Cashfree payment links ledger to CSV."""
    csv_body = corporate_payment_link_service.export_admin_corporate_payments_csv(
        db, q=q, status=status, from_date=from_date, to_date=to_date
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="corporate_cashfree_payments.csv"'},
    )


@router.post("/api/payments/corporate/links/{link_record_id}/reconcile", response_model=CorporatePaymentLinkResponse)
@limiter.limit("60/minute")
def reconcile_corporate_link(
    link_record_id: uuid.UUID,
    request: Request,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: sync a single corporate Cashfree payment link and credit invoice if paid."""
    return corporate_payment_link_service.reconcile_corporate_link_by_id(db, link_record_id, current_admin)


@router.post("/api/payments/corporate/links/{link_record_id}/cancel", response_model=CorporatePaymentLinkResponse)
@limiter.limit("30/minute")
def cancel_corporate_link(
    link_record_id: uuid.UUID,
    request: Request,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: cancel an unpaid Cashfree corporate payment link."""
    return corporate_payment_link_service.cancel_corporate_payment_link(db, link_record_id, current_admin)


@router.post("/api/payments/corporate/links/{link_record_id}/refund", response_model=CorporatePaymentLinkResponse)
@limiter.limit("30/minute")
def refund_corporate_link(
    link_record_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    request: Request,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: initiate Cashfree refund for a paid corporate payment link and rebalance invoice."""
    return corporate_payment_link_service.initiate_corporate_refund(db, link_record_id, payload, current_admin)
