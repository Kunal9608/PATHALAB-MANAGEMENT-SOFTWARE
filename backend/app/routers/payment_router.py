"""
FastAPI Router for Cashfree Dynamic UPI QR Payments & Webhook Verification.
"""
from __future__ import annotations

import uuid
from typing import Optional
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Header, Query, Request, Response
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.app.config import settings
from backend.app.core.db import get_db
from backend.app.core.limiter import get_payment_rate_limit_key, limiter
from backend.app.dependencies import (
    get_current_user,
    get_current_user_stateless,
    get_idempotency_key,
    require_admin,
    require_admin_stateless,
)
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
from backend.app.services import (
    corporate_email_service,
    corporate_payment_link_service,
    idempotency_service,
    payment_service,
)

router = APIRouter(tags=["Cashfree Payments"])


@router.post("/api/payments/cashfree/order", response_model=CashfreePaymentResponse)
@limiter.limit(lambda: settings.PAYMENT_ORDER_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def create_or_get_cashfree_order(
    payload: CashfreeOrderRequest,
    request: Request,
    current_user=Depends(get_current_user_stateless),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """
    Create or safely reuse an active Cashfree UPI QR order for a Patient Add draft.
    Non-blocking async I/O with zero DB connections held during Cashfree API calls.
    """
    req_hash = idempotency_service.compute_request_hash(
        payload.model_dump(mode="json"), endpoint="POST:/api/payments/cashfree/order"
    )
    idem_key = idempotency_key or f"cf-{payload.registration_draft_id}-{req_hash[:16]}"
    return await payment_service.acreate_or_reuse_upi_order(
        payload, current_user, idempotency_key=idem_key
    )


@router.get("/api/payments/draft/{registration_draft_id}/active", response_model=CashfreeDraftStatusResponse)
@limiter.limit(lambda: settings.PAYMENT_STATUS_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def get_draft_payment_status(
    registration_draft_id: str,
    request: Request,
    reconcile: bool = True,
    current_user=Depends(get_current_user_stateless),
):
    """Recover existing pending/successful UPI payment for a draft on page reload or Cash toggle."""
    return await payment_service.aget_draft_payment_state(registration_draft_id, current_user, reconcile=reconcile)


@router.get("/api/payments/{payment_id}/status", response_model=CashfreePaymentResponse)
@limiter.limit(lambda: settings.PAYMENT_STATUS_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def get_payment_status(
    payment_id: uuid.UUID,
    request: Request,
    reconcile: bool = True,
    current_user=Depends(get_current_user_stateless),
):
    """Authorize staff ownership and return server-verified (reconciled) payment status."""
    return await payment_service.aget_payment_status(payment_id, current_user, reconcile=reconcile)


@router.post("/api/payments/{payment_id}/reconcile", response_model=CashfreePaymentResponse)
@limiter.limit(lambda: settings.PAYMENT_ADMIN_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def reconcile_payment_status(
    payment_id: uuid.UUID,
    request: Request,
    current_user=Depends(get_current_user_stateless),
):
    """Explicit server-side reconciliation against Cashfree API (checks active & cancelled orders)."""
    return await payment_service.aget_payment_status(
        payment_id, current_user, reconcile=True, reconcile_terminal=True
    )


@router.post("/api/payments/{payment_id}/cancel", response_model=CashfreePaymentResponse)
@limiter.limit(lambda: settings.PAYMENT_ADMIN_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def cancel_pending_payment(
    payment_id: uuid.UUID,
    request: Request,
    payload: CashfreeCancelRequest | None = None,
    current_user=Depends(get_current_user_stateless),
):
    """Verify payment isn't already paid before terminating an active unpaid Cashfree order."""
    reason = payload.reason if payload and payload.reason else "Cancelled by staff"
    return await payment_service.acancel_pending_attempt(payment_id, reason, current_user)


@router.post("/api/payments/{payment_id}/refund", response_model=CashfreePaymentResponse)
@limiter.limit("1000/minute", key_func=get_payment_rate_limit_key)
async def refund_payment(
    payment_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    request: Request,
    current_admin=Depends(require_admin_stateless),
):
    """Admin only: initiate verified Cashfree refund (tracked as REFUND_PENDING until confirmed)."""
    return await payment_service.ainitiate_refund(payment_id, payload, current_admin)


@router.post("/api/webhooks/cashfree")
async def cashfree_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
):
    """
    Public Cashfree webhook receiver.
    Verifies HMAC-SHA256 signature in memory before acquiring a DB session, executes DB update
    in threadpool, and offloads PDF/email/WhatsApp side effects to BackgroundTasks.
    """
    raw_body = await request.body()
    if len(raw_body) > 1048576:
        raise HTTPException(status_code=413, detail="Webhook payload too large")
    res, receipts, refunds, wa_events = await run_in_threadpool(
        payment_service.process_cashfree_webhook_stateless,
        dict(request.headers),
        raw_body,
    )
    if receipts or refunds:
        background_tasks.add_task(corporate_email_service.dispatch_corporate_email_batch, receipts, refunds)
    if wa_events:
        background_tasks.add_task(payment_service._dispatch_whatsapp_events_list, wa_events)
    return res


@router.post("/api/payments/patient-due/{patient_id}/order", response_model=CashfreePaymentResponse)
@limiter.limit(lambda: settings.PAYMENT_ORDER_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def create_or_get_patient_due_order(
    patient_id: uuid.UUID,
    request: Request,
    payload: PatientDueOrderRequest | None = None,
    current_user=Depends(get_current_user_stateless),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """Create or reuse an active Cashfree UPI QR order for collecting an existing patient's dues."""
    req_payload = payload or PatientDueOrderRequest()
    req_hash = idempotency_service.compute_request_hash(
        req_payload.model_dump(mode="json"), endpoint=f"POST:/api/payments/patient-due/{patient_id}/order"
    )
    idem_key = idempotency_key or f"cf-due-{patient_id}-{req_hash[:16]}"
    return await payment_service.acreate_or_reuse_patient_due_order(
        patient_id, req_payload, current_user, idempotency_key=idem_key
    )


@router.get("/api/payments/patient-due/{patient_id}/status", response_model=PatientDueStatusResponse)
@limiter.limit(lambda: settings.PAYMENT_STATUS_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def get_patient_due_status(
    patient_id: uuid.UUID,
    request: Request,
    reconcile: bool = True,
    current_user=Depends(get_current_user_stateless),
):
    """Return patient's current due balance + reconciled active/successful Cashfree due QR session."""
    return await payment_service.aget_patient_due_state(patient_id, current_user, reconcile=reconcile)


@router.post("/api/payments/patient-due/{patient_id}/settle", response_model=PatientDueSettleResponse)
@limiter.limit("60/minute")
def settle_patient_due(
    patient_id: uuid.UUID,
    payload: PatientDueSettleRequest,
    request: Request,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """Settle patient's remaining dues via Cashfree-verified UPI QR or guarded Cash collection."""
    if idempotency_key:
        op = f"POST:/api/payments/patient-due/{patient_id}/settle"
        req_hash = idempotency_service.compute_request_hash(payload.model_dump(mode="json"), endpoint=op)
        return idempotency_service.with_idempotency(
            idempotency_key,
            str(current_user.id),
            lambda: payment_service.settle_patient_due(db, patient_id, payload, current_user),
            db=db,
            operation=op,
            request_hash=req_hash,
        )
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


@router.get("/api/payments/admin/live-updates")
@limiter.limit("180/minute", key_func=get_payment_rate_limit_key)
def get_admin_live_payment_updates(
    request: Request,
    patient_ids: Optional[str] = None,
    corp_ids: Optional[str] = None,
    current_admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: O(k) primary-key lookup for only the pending IDs currently visible on screen."""
    def _parse_uuids(raw: Optional[str]) -> list[uuid.UUID]:
        out: list[uuid.UUID] = []
        for part in (raw or "").split(","):
            s = part.strip()
            if not s:
                continue
            try:
                out.append(uuid.UUID(s))
            except ValueError:
                continue
            if len(out) >= 25:
                break
        return out

    p_uuids = _parse_uuids(patient_ids)
    c_uuids = _parse_uuids(corp_ids)
    p_items = payment_service.get_live_payment_updates_by_ids(db, current_admin, p_uuids) if p_uuids else []
    c_items = corporate_payment_link_service.get_live_corporate_updates_by_ids(db, c_uuids) if c_uuids else []
    return {
        "patient_items": p_items,
        "corporate_items": c_items,
    }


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


@router.post("/api/payments/admin/auto-refund-orphans")
@limiter.limit("10/minute")
def sweep_orphan_paid_attempts_admin(
    request: Request,
    current_admin=Depends(require_admin),
):
    """
    Admin only: scan verified SUCCESS UPI payments older than 36h without a linked patient
    OR verified overpaid/duplicate payments, and initiate automatic Cashfree refunds safely.
    """
    orphan_res = payment_service.sweep_orphan_paid_attempts_for_auto_refund(limit=25)
    overpay_res = payment_service.sweep_overpaid_attempts_for_auto_refund(limit=25)
    return {
        "checked": orphan_res["checked"] + overpay_res["checked"],
        "initiated": orphan_res["initiated"] + overpay_res["initiated"],
        "refunded": orphan_res["refunded"] + overpay_res["refunded"],
        "skipped": orphan_res["skipped"] + overpay_res["skipped"],
        "failed": orphan_res["failed"] + overpay_res["failed"],
        "requires_review": orphan_res["requires_review"] + overpay_res["requires_review"],
        "hours_threshold": orphan_res["hours_threshold"],
        "orphan": orphan_res,
        "overpayment": overpay_res,
    }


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
@limiter.limit("1000/minute", key_func=get_payment_rate_limit_key)
async def refund_corporate_link(
    link_record_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_admin=Depends(require_admin_stateless),
):
    """Admin only: initiate Cashfree refund for a paid corporate payment link without blocking on email I/O."""
    resp, rc, rf, wa_events = await corporate_payment_link_service.ainitiate_corporate_refund(
        link_record_id, payload, current_admin
    )
    if rc or rf:
        background_tasks.add_task(corporate_email_service.dispatch_corporate_email_batch, rc, rf)
    if wa_events:
        background_tasks.add_task(payment_service._dispatch_whatsapp_events_list, wa_events)
    return resp
