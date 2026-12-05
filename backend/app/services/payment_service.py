"""
Cashfree Dynamic UPI QR Payment Orchestration & State Machine Service.
Handles:
- Server-side authoritative amount computation (never trusts client amounts)
- Stable draft-level payment identity & reuse (UPI <-> Cash toggling creates zero duplicate orders)
- PostgreSQL advisory locking + partial unique constraints against double clicks / multi-staff races
- Safe order superseding / termination only when amount or tests change
- Webhook HMAC verification, idempotency deduplication, late payment & overpayment handling
- Authorized reconciliation & admin-only refund initiation
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import threading
import time as _time
import uuid
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import String, case, cast, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.app.config import settings
from backend.app.core.db import SessionLocal
from backend.app.dependencies import check_patient_access
from backend.app.models.patient import Patient, PatientStatusEnum
from backend.app.models.patient_status_history import PatientStatusHistory
from backend.app.models.payment import (
    PaymentAttempt,
    PaymentWebhookEvent,
    VALID_PAYMENT_TRANSITIONS,
    resolve_clinic_id,
)
from backend.app.models.user import User
from backend.app.repositories import patient_repo, test_repo
from backend.app.schemas.payment import (
    AdminPaymentBulkSyncResponse,
    AdminPaymentItem,
    AdminPaymentListResponse,
    AdminPaymentSummary,
    CashfreeDraftStatusResponse,
    CashfreeOrderRequest,
    CashfreePaymentResponse,
    CashfreeRefundRequest,
    PatientDueOrderRequest,
    PatientDueSettleRequest,
    PatientDueSettleResponse,
    PatientDueStatusResponse,
)
from backend.app.services import audit_service, cashfree_gateway

logger = logging.getLogger("akriti.payment")
IST = ZoneInfo("Asia/Kolkata")
RESERVING_SESSION_SENTINEL = "__RESERVING__"
_WHATSAPP_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="akriti-wa")


def _build_wa_job_idempotency_key(event_type: str, target: str, context: Dict[str, Any]) -> str:
    pcode = str(context.get("patient_code") or "")
    if event_type == "payment_receipt":
        txn_key = context.get("cf_payment_id") or context.get("cashfree_order_id") or uuid.uuid4().hex[:8]
        return f"notify_wa:pay_rcpt:{pcode}:{txn_key}:{target}"[:120]
    if event_type == "refund_update":
        ref_key = f"{context.get('refund_id') or context.get('cashfree_order_id') or uuid.uuid4().hex[:8]}:{context.get('refund_status') or 'PENDING'}"
        return f"notify_wa:refund:{pcode}:{ref_key}:{target}"[:120]
    if event_type == "corporate_refund_update":
        ref_key = f"{context.get('link_id') or context.get('refund_id') or uuid.uuid4().hex[:8]}:{context.get('refund_status') or 'PENDING'}"
        return f"notify_wa:corp_refund:{ref_key}:{target}"[:120]
    return f"notify_wa:{event_type}:{pcode}:{uuid.uuid4().hex[:8]}:{target}"[:120]


def _queue_whatsapp_event(db: Session, event_type: str, mobile: Optional[str], context: Dict[str, Any]) -> None:
    clean_mobile = "".join(filter(str.isdigit, str(mobile or "")))
    target = clean_mobile or (str(context.get("email") or "").strip() if "@" in str(context.get("email") or "") else "")
    if not target:
        return
    try:
        from backend.app.services.background_jobs import enqueue_job
        with db.begin_nested():
            enqueue_job(
                db,
                "notify_generic",
                {
                    "event_type": event_type,
                    "recipient": target,
                    "context": dict(context or {}),
                },
                idempotency_key=_build_wa_job_idempotency_key(event_type, target, context),
            )
        db.info["_wake_jobs_worker"] = True
        db.info["_has_durable_wa_jobs"] = True
    except Exception as exc:
        logger.debug("Durable WhatsApp job enqueue fallback to in-process executor (%s): %s", event_type, exc)
        queue = db.info.setdefault("_pending_whatsapp_events", [])
        queue.append((event_type, target, context))


def _dispatch_whatsapp_events_list(evt_list: List[tuple]) -> None:
    if not evt_list:
        return
    from backend.app.services import notification_service
    for evt_type, mobile, ctx in evt_list:
        try:
            notification_service.notify(evt_type, mobile, ctx)
        except Exception as exc:
            logger.warning("Async WhatsApp dispatch failed [%s]: %s", evt_type, exc)


def _flush_whatsapp_events(db: Session) -> List[tuple]:
    has_durable = db.info.pop("_has_durable_wa_jobs", False)
    if db.info.pop("_wake_jobs_worker", False) or has_durable:
        try:
            from backend.app.services import background_jobs
            background_jobs.notify_jobs_worker()
            if not any(t.is_alive() for t in getattr(background_jobs, "_worker_threads", [])):
                _WHATSAPP_EXECUTOR.submit(background_jobs.process_pending_jobs, 10)
        except Exception:
            pass
    events = db.info.pop("_pending_whatsapp_events", [])
    if not events:
        return []
    if db.info.get("_defer_notifications"):
        deferred = db.info.setdefault("_deferred_whatsapp_events", [])
        deferred.extend(events)
        return events
    _WHATSAPP_EXECUTOR.submit(_dispatch_whatsapp_events_list, events)
    return events


def _is_cancellation_refund_reason(reason: Optional[str]) -> bool:
    txt = (reason or "").strip().lower()
    return any(k in txt for k in ("cancel", "test cancelled", "registration failed", "abort"))


def _sync_patient_on_refund(
    db: Session,
    attempt: PaymentAttempt,
    *,
    actor_user_id: Optional[uuid.UUID],
    cancel_order: Optional[bool] = None,
) -> Optional[Patient]:
    """
    Sync Cashfree refund status, amount, and reason onto the linked Patient record idempotently.
    When full order/test cancellation applies, transition patient.status -> cancelled so result
    entry, report upload, download/view, and WhatsApp release are all blocked.
    """
    if not attempt.patient_id:
        return None

    patient = (
        db.query(Patient)
        .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
        .with_for_update()
        .first()
    )
    if not patient:
        return None

    now = datetime.now(timezone.utc)
    reg_meta = dict(attempt.registration_payload or {})
    refund_amt = _q2(attempt.refund_amount if attempt.refund_amount is not None else attempt.amount)
    refund_reason = (attempt.refund_reason or "").strip()[:255] or None
    refund_state = "REFUNDED" if attempt.status == "REFUNDED" else "REFUND_PENDING"

    # Protect active patient's valid paid balance & status when refunding unapplied overpayment/duplicate excess
    non_deductible_excess = Decimal("0.00")
    if bool(attempt.overpayment_flag):
        if str(attempt.registration_draft_id or "").startswith("due_"):
            applied_part = _q2(reg_meta.get("applied_amount") or 0) if reg_meta.get("due_applied") is True else Decimal("0.00")
            non_deductible_excess = max(Decimal("0.00"), _q2(_q2(attempt.amount) - applied_part))
        elif patient.payment_attempt_id != attempt.id:
            non_deductible_excess = _q2(attempt.amount)

    deductible_refund_amt = max(Decimal("0.00"), _q2(refund_amt - non_deductible_excess))
    if bool(attempt.overpayment_flag) and deductible_refund_amt <= Decimal("0.00"):
        reg_meta["patient_refund_applied"] = True
        reg_meta["patient_refund_deducted"] = "0.00"
        reg_meta["patient_refund_added"] = str(refund_amt)
        reg_meta["overpayment_refund_preserved_patient"] = True
        attempt.registration_payload = reg_meta
        return patient

    if refund_reason:
        patient.refund_reason = refund_reason
    patient.refund_status = refund_state
    patient.refunded_at = patient.refunded_at or now
    if attempt.status == "REFUNDED":
        patient.refunded_at = now

    if reg_meta.get("patient_refund_applied") is not True and deductible_refund_amt > Decimal("0.00"):
        prev_paid = _q2(patient.amount_paid or 0)
        prev_refunded = _q2(getattr(patient, "refunded_amount", None) or 0)
        deduct = min(prev_paid, deductible_refund_amt)
        new_paid = max(Decimal("0.00"), _q2(prev_paid - deduct))
        patient.amount_paid = float(new_paid)
        patient.refunded_amount = float(_q2(prev_refunded + deductible_refund_amt))
        reg_meta["patient_refund_applied"] = True
        reg_meta["patient_refund_deducted"] = str(deduct)
        reg_meta["patient_refund_added"] = str(deductible_refund_amt)
        if cancel_order is not None:
            reg_meta["cancel_order_requested"] = bool(cancel_order)
    else:
        new_paid = _q2(patient.amount_paid or 0)

    is_full_attempt_refund = refund_amt >= _q2(attempt.amount) and _q2(attempt.amount) > Decimal("0.00")
    is_partial_attempt_refund = refund_amt < _q2(attempt.amount)
    eff_cancel = cancel_order if cancel_order is not None else reg_meta.get("cancel_order_requested")
    should_cancel = (
        eff_cancel is True
        or (new_paid <= Decimal("0.00") and float(patient.total_amount or 0) > 0)
        or (
            eff_cancel is not False
            and not is_partial_attempt_refund
            and (is_full_attempt_refund or _is_cancellation_refund_reason(refund_reason))
        )
    )

    curr_status = patient.status.value if hasattr(patient.status, "value") else str(patient.status or "")
    if should_cancel and curr_status != "cancelled":
        reg_meta["previous_patient_status"] = curr_status
        reg_meta["cancelled_by_refund"] = True
        patient.status = PatientStatusEnum.cancelled
        db.add(
            PatientStatusHistory(
                patient_id=patient.id,
                status="cancelled",
                updated_by=actor_user_id or attempt.cashier_user_id or patient.collected_by,
                extra_info={
                    "refund_id": attempt.refund_id,
                    "cf_refund_id": attempt.cf_refund_id,
                    "refund_amount": str(refund_amt),
                    "refund_status": refund_state,
                    "refund_type": "full" if (is_full_attempt_refund or new_paid <= Decimal("0.00")) else "partial",
                    "reason": refund_reason,
                },
            )
        )
    attempt.registration_payload = reg_meta
    patient.updated_at = now

    try:
        from backend.app.core import copilot_cache
        if patient.patient_code:
            copilot_cache.invalidate_patient_sync(str(patient.patient_code))
    except Exception:
        pass
    return patient


def _restore_patient_on_failed_refund(
    db: Session,
    attempt: PaymentAttempt,
    r_status: str,
    *,
    actor_user_id: Optional[uuid.UUID],
) -> None:
    """Restore PaymentAttempt and linked Patient balances/status if a Cashfree refund FAILS or CANCELS."""
    norm = str(r_status or "").upper()
    if norm not in ("FAILED", "CANCELLED"):
        return
    transition_payment_status(attempt, "SUCCESS")
    attempt.refund_status = norm

    if attempt.patient_id:
        patient = (
            db.query(Patient)
            .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
            .with_for_update()
            .first()
        )
        if patient:
            reg_meta = dict(attempt.registration_payload or {})
            if reg_meta.get("patient_refund_applied") is True:
                deduct = _q2(reg_meta.get("patient_refund_deducted") or 0)
                added = _q2(reg_meta.get("patient_refund_added") or attempt.refund_amount or 0)
                patient.amount_paid = float(_q2(_q2(patient.amount_paid or 0) + deduct))
                patient.refunded_amount = float(max(Decimal("0.00"), _q2(_q2(getattr(patient, "refunded_amount", 0) or 0) - added)))
                reg_meta["patient_refund_applied"] = False
            if reg_meta.get("cancelled_by_refund") and reg_meta.get("previous_patient_status"):
                prev_st = str(reg_meta["previous_patient_status"])
                try:
                    patient.status = PatientStatusEnum(prev_st)
                except ValueError:
                    patient.status = PatientStatusEnum.sample_collected
                reg_meta["cancelled_by_refund"] = False
            patient.refund_status = norm
            if float(patient.refunded_amount or 0) <= 0:
                patient.refund_reason = None
            attempt.registration_payload = reg_meta
            patient.updated_at = datetime.now(timezone.utc)
            try:
                from backend.app.core import copilot_cache
                if patient.patient_code:
                    copilot_cache.invalidate_patient_sync(str(patient.patient_code))
            except Exception:
                pass


def _queue_refund_whatsapp(
    db: Session,
    attempt: PaymentAttempt,
    refund_status: str,
    reason: Optional[str] = None,
) -> None:
    """Queue dual-channel (Email + WhatsApp) patient refund notification after DB commit."""
    patient = None
    if attempt.patient_id:
        patient = (
            db.query(Patient)
            .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
            .first()
        )
    meta = dict(attempt.registration_payload or {})
    mobile = (patient.mobile if patient else None) or meta.get("mobile") or meta.get("customer_phone")
    patient_email = (
        meta.get("email")
        or meta.get("customer_email")
        or meta.get("patient_email")
    )
    if patient_email:
        patient_email = str(patient_email).strip()
        if "@" not in patient_email:
            patient_email = None

    clean_mobile = "".join(filter(str.isdigit, str(mobile or "")))
    if not clean_mobile and not patient_email:
        return

    patient_name = (patient.name if patient else None) or meta.get("patient_name") or meta.get("name") or "Patient"
    patient_code = (patient.patient_code if patient else None) or attempt.invoice_ref or "N/A"
    target = clean_mobile or patient_email
    _queue_whatsapp_event(
        db,
        "refund_update",
        target,
        {
            "patient_name": patient_name,
            "patient_code": patient_code,
            "mobile": clean_mobile,
            "email": patient_email,
            "refund_amount": float(attempt.refund_amount or attempt.amount or 0),
            "refund_status": refund_status,
            "refund_id": attempt.refund_id,
            "cf_payment_id": attempt.cf_payment_id,
            "cashfree_order_id": attempt.cashfree_order_id,
            "bank_reference": attempt.bank_reference,
            "refund_reason": reason or attempt.refund_reason,
        },
    )


def _enqueue_auto_refund_admin_alert_if_applicable(
    db: Session,
    attempt: PaymentAttempt,
    *,
    refund_status: str,
    error_detail: Optional[str] = None,
) -> bool:
    """
    Send an admin email (to the exact report-release / PDF-upload recipient) when an
    automatic 36h refund is initiated (PENDING/ONHOLD/INITIATED) or settles to
    SUCCESS or FAILED/CANCELLED/REQUIRES_REVIEW.
    Manual admin-initiated refunds never trigger this alert.
    """
    meta = dict(attempt.registration_payload or {})
    if meta.get("is_auto_refund_36h") is not True:
        return False

    norm_status = str(refund_status or "").strip().upper()
    if norm_status in ("INITIATED", "INITIATING", "PENDING", "ONHOLD"):
        outcome_key = "INITIATED"
    elif norm_status in ("SUCCESS", "REFUNDED"):
        outcome_key = "SUCCESS"
    elif norm_status in ("FAILED", "CANCELLED", "REQUIRES_REVIEW"):
        outcome_key = "FAILED"
    else:
        return False

    # Same recipient chain as report_service.upload_report (`notify_report_ready`)
    admin_email = (
        getattr(settings, "MAIL_FROM", None)
        or getattr(settings, "MAIL_USERNAME", None)
        or "lab@akriti.com"
    )
    if not admin_email or "@" not in str(admin_email):
        return False

    from backend.app.services import background_jobs

    ts_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    clean_mobile = "".join(filter(str.isdigit, str(meta.get("mobile") or meta.get("customer_phone") or "")))
    patient_name = meta.get("patient_name") or meta.get("name") or "Unregistered Patient"
    patient_code = ""
    if attempt.patient_id is not None:
        pat_row = db.query(Patient.patient_code, Patient.name, Patient.mobile).filter(Patient.id == attempt.patient_id).first()
        if pat_row:
            patient_code = str(pat_row.patient_code or "").strip()
            if patient_name == "Unregistered Patient" and pat_row.name:
                patient_name = pat_row.name
            if not clean_mobile and pat_row.mobile:
                clean_mobile = "".join(filter(str.isdigit, str(pat_row.mobile)))
    if not patient_code:
        inv_ref = str(attempt.invoice_ref or "").strip()
        if inv_ref and inv_ref not in ("DRAFT", "ORPHAN_DRAFT"):
            patient_code = inv_ref

    background_jobs.enqueue_job(
        db,
        "notify_generic",
        {
            "event_type": "auto_refund_admin_alert",
            "recipient": str(admin_email).strip(),
            "context": {
                "auto_refund_kind": str(meta.get("auto_refund_kind") or "orphan"),
                "patient_name": patient_name,
                "patient_code": patient_code,
                "mobile": clean_mobile or "N/A",
                "refund_amount": float(attempt.refund_amount or attempt.amount or 0),
                "refund_status": norm_status,
                "cashfree_order_id": attempt.cashfree_order_id,
                "cf_payment_id": attempt.cf_payment_id or "N/A",
                "refund_id": attempt.refund_id or "N/A",
                "cf_refund_id": attempt.cf_refund_id or "",
                "bank_reference": attempt.bank_reference or "",
                "refund_reason": attempt.refund_reason or "Automatic 36h payment refund",
                "error_detail": error_detail or meta.get("last_auto_refund_error") or "",
                "timestamp_ist": ts_ist,
            },
        },
        idempotency_key=f"auto_refund_admin_alert:{attempt.id}:{outcome_key}",
    )
    db.info["_wake_jobs_worker"] = True
    return True


def _q2(val: Any) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive timestamps (e.g., from SQLite) to UTC-aware datetimes."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _acquire_draft_lock(db: Session, clinic_id: uuid.UUID, draft_id: str) -> None:
    """Acquire per-draft PostgreSQL transaction advisory lock (no-op on SQLite)."""
    try:
        if db.bind and db.bind.dialect.name == "sqlite":
            return
        digest = hashlib.sha256(f"{clinic_id}:{draft_id}".encode("utf-8")).digest()
        lock_key = int.from_bytes(digest[:8], "big", signed=True)
        db.execute(text("SELECT pg_advisory_xact_lock(:lk)"), {"lk": lock_key})
    except Exception:
        pass


def transition_payment_status(attempt: PaymentAttempt, new_status: str) -> None:
    """Centralized state-machine transition guard."""
    curr = attempt.status or "CREATED"
    allowed = VALID_PAYMENT_TRANSITIONS.get(curr, set())
    if new_status not in allowed:
        raise HTTPException(
            status_code=409,
            detail=f"Invalid payment state transition from {curr} to {new_status}",
        )
    attempt.status = new_status


def compute_bill_hash(
    *,
    clinic_id: uuid.UUID,
    registration_draft_id: str,
    test_ids: List[uuid.UUID],
    total_amount: Decimal,
    discount_amount: Decimal,
    payable_amount: Decimal,
    currency: str = "INR",
) -> str:
    canonical = json.dumps(
        {
            "clinic_id": str(clinic_id),
            "draft_id": registration_draft_id,
            "test_ids": sorted(str(t) for t in test_ids),
            "total_amount": str(_q2(total_amount)),
            "discount_amount": str(_q2(discount_amount)),
            "payable_amount": str(_q2(payable_amount)),
            "currency": currency,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _to_response(attempt: PaymentAttempt, *, reused: bool = False) -> CashfreePaymentResponse:
    return CashfreePaymentResponse(
        payment_attempt_id=attempt.id,
        registration_draft_id=attempt.registration_draft_id,
        invoice_ref=attempt.invoice_ref,
        patient_id=attempt.patient_id,
        cashfree_order_id=attempt.cashfree_order_id,
        payment_session_id=attempt.payment_session_id,
        cashfree_env=settings.CASHFREE_ENV,
        amount=_q2(attempt.amount),
        currency=attempt.currency,
        payment_method=attempt.payment_method,
        status=attempt.status,
        gateway_order_status=attempt.gateway_order_status,
        cf_payment_id=attempt.cf_payment_id,
        bank_reference=attempt.bank_reference,
        invoice_revision=attempt.invoice_revision,
        overpayment_flag=bool(attempt.overpayment_flag),
        reused=reused,
        reconciliation_note=attempt.reconciliation_note,
        error_code=attempt.error_code,
        error_message=attempt.error_message,
        refund_id=attempt.refund_id,
        refund_status=attempt.refund_status,
        refund_amount=_q2(attempt.refund_amount) if attempt.refund_amount is not None else None,
        expires_at=attempt.expires_at,
        paid_at=attempt.paid_at,
        last_verified_at=attempt.last_verified_at,
        created_at=attempt.created_at,
    )


def _authorize_attempt_access(attempt: PaymentAttempt, current_user, db: Optional[Session] = None) -> None:
    clinic_id = resolve_clinic_id(current_user)
    if attempt.clinic_id != clinic_id:
        raise HTTPException(status_code=403, detail="Cross-clinic payment access denied")
    role = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
    scope = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own"))
    if role == "admin" or scope == "all" or attempt.cashier_user_id == current_user.id:
        return
    if db is not None and attempt.patient_id is not None:
        patient = patient_repo.get_by_id(db, attempt.patient_id)
        if patient:
            check_patient_access(current_user, patient)
            return
    raise HTTPException(status_code=403, detail="You do not have permission to access this payment")


def _apply_due_credit_locked(
    db: Session,
    attempt: PaymentAttempt,
    *,
    actor_user_id: Optional[uuid.UUID],
    source: str,
) -> Optional[Patient]:
    """
    Atomically & idempotently apply a verified Cashfree due-collection payment to an existing Patient.
    Guarded by Patient FOR UPDATE lock + registration_payload['due_applied'] flag so webhook,
    reconciliation polling, and manual button clicks never double-credit a patient.
    """
    if (
        attempt.status != "SUCCESS"
        or bool(attempt.overpayment_flag)
        or not attempt.patient_id
        or not str(attempt.registration_draft_id or "").startswith("due_")
    ):
        return None

    reg_meta = dict(attempt.registration_payload or {})
    if reg_meta.get("due_applied") is True:
        return (
            db.query(Patient)
            .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
            .first()
        )

    patient = (
        db.query(Patient)
        .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
        .with_for_update()
        .first()
    )
    if not patient:
        return None

    net_payable = _q2(Decimal(str(patient.total_amount or 0)) - Decimal(str(patient.discount_amount or 0)))
    current_paid = _q2(patient.amount_paid or 0)
    remaining_due = max(Decimal("0.00"), _q2(net_payable - current_paid))
    credit_amt = _q2(attempt.amount or 0)

    if remaining_due <= Decimal("0.00"):
        was_late_after_cancel = bool(reg_meta.get("late_after_cancel")) or str(attempt.reconciliation_note or "").lower().startswith("late ")
        reg_meta["due_applied"] = False if was_late_after_cancel else True
        reg_meta["due_apply_note"] = f"Already settled before {source}"
        attempt.registration_payload = reg_meta
        if not attempt.overpayment_flag:
            attempt.overpayment_flag = True
            attempt.reconciliation_note = (
                f"Late/duplicate UPI payment received ({source}); patient dues were already cleared "
                f"(INR {current_paid} paid, payment_mode={getattr(patient.payment_mode, 'value', patient.payment_mode)}). "
                "Refund this duplicate UPI transaction."
            )
            audit_service.log(
                db,
                "payment.late_due_overpayment",
                actor_user_id=actor_user_id or attempt.cashier_user_id,
                entity_type="payment_attempt",
                entity_id=attempt.id,
                after={
                    "order_id": attempt.cashfree_order_id,
                    "cf_payment_id": attempt.cf_payment_id,
                    "patient_code": patient.patient_code,
                    "amount": str(credit_amt),
                    "source": source,
                },
            )
        return patient

    applied_amt = min(remaining_due, credit_amt)
    if credit_amt > remaining_due and not attempt.overpayment_flag:
        attempt.overpayment_flag = True
        attempt.reconciliation_note = (
            f"UPI payment INR {credit_amt} exceeded remaining due INR {remaining_due} ({source}). "
            "Review excess amount for partial refund."
        )
    new_paid = _q2(current_paid + applied_amt)
    patient.amount_paid = float(new_paid)
    patient.payment_mode = "qr"
    patient.payment_attempt_id = attempt.id

    reg_meta["due_applied"] = True
    reg_meta["applied_amount"] = str(applied_amt)
    reg_meta["applied_source"] = source
    attempt.registration_payload = reg_meta

    audit_service.log(
        db,
        "patient.due_settled",
        actor_user_id=actor_user_id or attempt.cashier_user_id,
        entity_type="patient",
        entity_id=patient.id,
        before={"amount_paid": str(current_paid), "amount_due": str(remaining_due)},
        after={
            "amount_paid": str(new_paid),
            "amount_due": str(max(Decimal("0.00"), _q2(net_payable - new_paid))),
            "payment_mode": "qr",
            "payment_attempt_id": str(attempt.id),
            "cashfree_order_id": attempt.cashfree_order_id,
            "cf_payment_id": attempt.cf_payment_id,
            "source": source,
        },
    )
    try:
        from backend.app.core import copilot_cache
        if patient.patient_code:
            copilot_cache.invalidate_patient_sync(str(patient.patient_code))
    except Exception:
        pass

    if patient.mobile and applied_amt > Decimal("0.00"):
        rem_due = max(Decimal("0.00"), _q2(net_payable - new_paid))
        paid_dt = attempt.paid_at or datetime.now(timezone.utc)
        paid_at_ist = paid_dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p") if paid_dt.tzinfo else paid_dt.strftime("%d %b %Y, %I:%M %p")
        _queue_whatsapp_event(
            db,
            "payment_receipt",
            patient.mobile,
            {
                "patient_name": patient.name,
                "patient_code": patient.patient_code,
                "mobile": patient.mobile,
                "paid_now": float(applied_amt),
                "total_paid": float(new_paid),
                "due_amount": float(rem_due),
                "cf_payment_id": attempt.cf_payment_id,
                "cashfree_order_id": attempt.cashfree_order_id,
                "bank_reference": attempt.bank_reference,
                "paid_at_str": paid_at_ist,
            },
        )
    return patient


def _mark_attempt_success(
    db: Session,
    attempt: PaymentAttempt,
    *,
    cf_payment_id: Optional[str],
    bank_reference: Optional[str],
    paid_amount: Optional[Decimal],
    paid_currency: Optional[str],
    paid_at: Optional[datetime],
    actor_user_id: Optional[uuid.UUID],
    source: str,
) -> None:
    """Apply verified payment success idempotently & detect overpayment/amount mismatch."""
    expected_amt = _q2(attempt.amount)
    if paid_amount is not None and _q2(paid_amount) != expected_amt:
        attempt.reconciliation_note = (
            f"Amount mismatch via {source}: expected INR {expected_amt}, gateway reported {_q2(paid_amount)}"
        )
        transition_payment_status(attempt, "REQUIRES_REVIEW")
        audit_service.log(
            db,
            "payment.amount_mismatch",
            actor_user_id=actor_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={"expected": str(expected_amt), "reported": str(paid_amount), "source": source},
        )
        return

    if paid_currency and paid_currency.upper() != (attempt.currency or "INR").upper():
        attempt.reconciliation_note = f"Currency mismatch via {source}: expected {attempt.currency}, got {paid_currency}"
        transition_payment_status(attempt, "REQUIRES_REVIEW")
        return

    # Check if another primary successful attempt already exists on this draft (late dual-pay / overpayment protection)
    prior_status = attempt.status
    was_terminal_before = prior_status in ("CANCELLED", "EXPIRED", "FAILED")

    other_primary_success = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == attempt.clinic_id,
            PaymentAttempt.registration_draft_id == attempt.registration_draft_id,
            PaymentAttempt.id != attempt.id,
            PaymentAttempt.status == "SUCCESS",
            PaymentAttempt.overpayment_flag.is_(False),
        )
        .first()
    )
    if other_primary_success is not None:
        attempt.overpayment_flag = True
        attempt.reconciliation_note = (
            f"Duplicate successful payment detected ({source}); primary payment is {other_primary_success.cashfree_order_id}. "
            "Requires admin reconciliation or refund."
        )
        audit_service.log(
            db,
            "payment.overpayment_detected",
            actor_user_id=actor_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={
                "order_id": attempt.cashfree_order_id,
                "primary_order_id": other_primary_success.cashfree_order_id,
                "cf_payment_id": cf_payment_id,
                "amount": str(expected_amt),
            },
        )
    elif (
        was_terminal_before
        and not attempt.patient_id
        and not str(attempt.registration_draft_id or "").startswith("due_")
    ):
        # Check if staff already completed this registration draft via Cash/offline sync after cancelling QR
        from backend.app.models.cached_patient_registration import CachedPatientRegistration
        already_reg_code = None
        cached_reg = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.temp_ref_id == attempt.registration_draft_id,
                CachedPatientRegistration.permanent_patient_id.isnot(None),
            )
            .first()
        )
        if cached_reg is not None:
            already_reg_code = cached_reg.permanent_patient_code or str(cached_reg.permanent_patient_id)
        else:
            reg_mobile = str((attempt.registration_payload or {}).get("mobile") or "").strip()
            if reg_mobile:
                recent_pat = (
                    db.query(Patient)
                    .filter(
                        Patient.mobile == reg_mobile,
                        Patient.deleted_at.is_(None),
                        Patient.created_at >= (_as_utc(attempt.created_at) - timedelta(minutes=30)),
                        Patient.amount_paid >= expected_amt,
                    )
                    .order_by(Patient.created_at.desc())
                    .first()
                )
                if recent_pat is not None:
                    already_reg_code = recent_pat.patient_code

        if already_reg_code:
            attempt.overpayment_flag = True
            attempt.reconciliation_note = (
                f"Late UPI payment received after order was {prior_status}; patient "
                f"{already_reg_code} was already registered (likely Cash). Refund or reconcile."
            )
        else:
            attempt.reconciliation_note = (
                f"Late UPI payment recovered after order was {prior_status} ({source}). "
                "Verify in Incomplete / Paid Registrations or refund if Cash was taken."
            )

    if cf_payment_id:
        attempt.cf_payment_id = str(cf_payment_id)
    if bank_reference:
        attempt.bank_reference = str(bank_reference)
    attempt.gateway_order_status = "PAID"
    attempt.paid_at = paid_at or attempt.paid_at or datetime.now(timezone.utc)
    attempt.last_verified_at = datetime.now(timezone.utc)
    attempt.error_code = None
    attempt.error_message = None

    if was_terminal_before:
        reg_meta = dict(attempt.registration_payload or {})
        reg_meta["late_after_cancel"] = True
        reg_meta["prior_terminal_status"] = prior_status
        attempt.registration_payload = reg_meta

    if attempt.status != "SUCCESS":
        transition_payment_status(attempt, "SUCCESS")
        audit_service.log(
            db,
            "payment.late_success_recovered" if was_terminal_before else "payment.succeeded",
            actor_user_id=actor_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={
                "order_id": attempt.cashfree_order_id,
                "cf_payment_id": attempt.cf_payment_id,
                "bank_reference": attempt.bank_reference,
                "amount": str(expected_amt),
                "prior_status": prior_status,
                "source": source,
                "overpayment": bool(attempt.overpayment_flag),
            },
        )
    if not attempt.overpayment_flag:
        if was_terminal_before and str(attempt.registration_draft_id or "").startswith("due_"):
            attempt.reconciliation_note = (
                f"Late UPI payment recovered after order was {prior_status} ({source})."
            )
        _apply_due_credit_locked(db, attempt, actor_user_id=actor_user_id, source=source)

    try:
        from backend.app.core import scale_cache
        scale_cache.invalidate_namespace("payment_summary")
        scale_cache.invalidate_namespace("finance")
    except Exception:
        pass


def _fetch_reconcile_snapshot(status: str, cashfree_order_id: str) -> Dict[str, Any]:
    """Fetch Cashfree truth outside ANY database transaction/lock (sync fallback)."""
    if not settings.cashfree_configured or not cashfree_order_id:
        return {"kind": "skip"}
    if status == "REFUND_PENDING":
        try:
            refunds = cashfree_gateway.get_refunds(cashfree_order_id)
            return {"kind": "refund", "refunds": refunds}
        except cashfree_gateway.CashfreeGatewayError as exc:
            logger.warning("Refund reconciliation deferred for order %s: %s", cashfree_order_id, exc.message)
            return {"kind": "deferred"}
    try:
        order_data = cashfree_gateway.get_order(cashfree_order_id)
        payments = cashfree_gateway.get_order_payments(cashfree_order_id)
        return {"kind": "order", "order_data": order_data, "payments": payments}
    except cashfree_gateway.CashfreeGatewayError as exc:
        logger.warning("Reconciliation deferred for order %s: %s", cashfree_order_id, exc.message)
        return {"kind": "deferred"}


async def _afetch_reconcile_snapshot(status: str, cashfree_order_id: str) -> Dict[str, Any]:
    """Non-blocking async Cashfree truth fetch with zero DB connections held."""
    if not settings.cashfree_configured or not cashfree_order_id:
        return {"kind": "skip"}
    if status == "REFUND_PENDING":
        try:
            refunds = await cashfree_gateway.aget_refunds(cashfree_order_id)
            return {"kind": "refund", "refunds": refunds}
        except cashfree_gateway.CashfreeGatewayError as exc:
            logger.warning("Refund reconciliation deferred for order %s: %s", cashfree_order_id, exc.message)
            return {"kind": "deferred"}
    try:
        order_data, payments = await asyncio.gather(
            cashfree_gateway.aget_order(cashfree_order_id),
            cashfree_gateway.aget_order_payments(cashfree_order_id),
        )
        return {"kind": "order", "order_data": order_data, "payments": payments}
    except cashfree_gateway.CashfreeGatewayError as exc:
        logger.warning("Reconciliation deferred for order %s: %s", cashfree_order_id, exc.message)
        return {"kind": "deferred"}


def _apply_reconcile_snapshot_locked(
    db: Session,
    attempt: PaymentAttempt,
    snapshot: Dict[str, Any],
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> PaymentAttempt:
    """Apply previously fetched Cashfree snapshot cleanly inside a locked DB transaction."""
    kind = snapshot.get("kind")
    if kind == "skip":
        return attempt
    now = datetime.now(timezone.utc)
    attempt.last_verified_at = now
    if kind == "deferred":
        return attempt

    if kind == "refund" and attempt.status == "REFUND_PENDING":
        refunds = snapshot.get("refunds") or []
        matched = next(
            (
                r for r in refunds
                if (attempt.refund_id and r.get("refund_id") == attempt.refund_id)
                or (attempt.cf_refund_id and str(r.get("cf_refund_id") or "") == str(attempt.cf_refund_id))
            ),
            refunds[0] if (refunds and not attempt.refund_id and not attempt.cf_refund_id) else None,
        )
        if matched:
            r_status = str(matched.get("refund_status") or "").upper()
            r_arn = str(matched.get("refund_arn") or matched.get("bank_reference") or "").strip() or None
            attempt.refund_status = r_status or attempt.refund_status
            attempt.cf_refund_id = str(matched.get("cf_refund_id") or attempt.cf_refund_id or "") or None
            if r_arn and not attempt.bank_reference:
                attempt.bank_reference = r_arn[:64]
            if r_status == "SUCCESS":
                transition_payment_status(attempt, "REFUNDED")
                audit_service.log(
                    db,
                    "payment.refunded",
                    actor_user_id=actor_user_id or attempt.cashier_user_id,
                    entity_type="payment_attempt",
                    entity_id=attempt.id,
                    after={
                        "order_id": attempt.cashfree_order_id,
                        "refund_id": attempt.refund_id,
                        "cf_refund_id": attempt.cf_refund_id,
                        "refund_arn": r_arn,
                        "source": "gateway_reconcile",
                    },
                )
                _sync_patient_on_refund(db, attempt, actor_user_id=actor_user_id or attempt.cashier_user_id)
                _queue_refund_whatsapp(db, attempt, "SUCCESS", reason=attempt.refund_reason)
                _enqueue_auto_refund_admin_alert_if_applicable(db, attempt, refund_status="SUCCESS")
            elif r_status in ("FAILED", "CANCELLED") and attempt.status == "REFUND_PENDING":
                _restore_patient_on_failed_refund(db, attempt, r_status, actor_user_id=actor_user_id or attempt.cashier_user_id)
                _queue_refund_whatsapp(db, attempt, r_status, reason=attempt.refund_reason)
                _enqueue_auto_refund_admin_alert_if_applicable(
                    db, attempt, refund_status=r_status, error_detail=f"Gateway refund {r_status}"
                )
        elif (
            str(attempt.refund_status or "").upper() == "INITIATING"
            and (now - _as_utc(attempt.updated_at or attempt.created_at)) >= timedelta(minutes=5)
        ):
            # Gateway has no refund record after 5+ min in INITIATING (worker crashed before Cashfree accepted it)
            transition_payment_status(attempt, "SUCCESS")
            attempt.refund_status = "FAILED"
            attempt.refund_id = None
            attempt.reconciliation_note = "Cleared stale INITIATING refund claim not found on Cashfree."
        return attempt

    order_data = snapshot.get("order_data") or {}
    payments = snapshot.get("payments") or []
    gw_status = str(order_data.get("order_status") or "").upper()
    if gw_status:
        attempt.gateway_order_status = gw_status

    # Recover payment_session_id if a __RESERVING__ order recovered after timeout/crash
    recovered_sid = str(order_data.get("payment_session_id") or "").strip()
    if recovered_sid and attempt.payment_session_id == RESERVING_SESSION_SENTINEL:
        attempt.payment_session_id = recovered_sid
        if attempt.status == "CREATED":
            transition_payment_status(attempt, "PENDING")

    # 1. Any verified SUCCESS transaction takes absolute precedence
    success_tx = next((p for p in payments if str(p.get("payment_status") or "").upper() == "SUCCESS"), None)
    if success_tx:
        raw_time = success_tx.get("payment_time")
        paid_dt = None
        if raw_time:
            try:
                paid_dt = datetime.fromisoformat(str(raw_time).replace("Z", "+00:00"))
            except ValueError:
                paid_dt = now
        _mark_attempt_success(
            db,
            attempt,
            cf_payment_id=str(success_tx.get("cf_payment_id") or "") or None,
            bank_reference=str(success_tx.get("bank_reference") or "") or None,
            paid_amount=_q2(success_tx.get("payment_amount", attempt.amount)),
            paid_currency=str(success_tx.get("payment_currency") or attempt.currency),
            paid_at=paid_dt,
            actor_user_id=actor_user_id,
            source="gateway_reconcile",
        )
        return attempt

    if gw_status == "PAID":
        _mark_attempt_success(
            db,
            attempt,
            cf_payment_id=attempt.cf_payment_id,
            bank_reference=attempt.bank_reference,
            paid_amount=_q2(order_data.get("order_amount", attempt.amount)),
            paid_currency=str(order_data.get("order_currency") or attempt.currency),
            paid_at=now,
            actor_user_id=actor_user_id,
            source="gateway_order_paid",
        )
        return attempt

    # 2. If gateway order itself expired or terminated, update terminal state (never mark PENDING failed prematurely!)
    if gw_status == "EXPIRED" and attempt.status in ("CREATED", "PENDING"):
        transition_payment_status(attempt, "EXPIRED")
        audit_service.log(
            db,
            "payment.expired",
            actor_user_id=actor_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={"order_id": attempt.cashfree_order_id},
        )
        return attempt

    if gw_status == "TERMINATED" and attempt.status in ("CREATED", "PENDING"):
        transition_payment_status(attempt, "CANCELLED")
        return attempt

    # 3. Record latest failed tx message while order stays ACTIVE or handle failed-only terminal state
    latest_tx = payments[0] if payments else None
    if latest_tx:
        tx_status = str(latest_tx.get("payment_status") or "").upper()
        if tx_status in ("FAILED", "CANCELLED", "USER_DROPPED"):
            attempt.error_code = str(latest_tx.get("payment_group") or tx_status)[:80]
            attempt.error_message = str(latest_tx.get("payment_message") or f"Payment {tx_status}")[:250]
            if gw_status != "ACTIVE" and attempt.status in ("CREATED", "PENDING"):
                transition_payment_status(attempt, "FAILED")
    return attempt


def _reconcile_locked_attempt(
    db: Session,
    attempt: PaymentAttempt,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> PaymentAttempt:
    """Query Cashfree server-side for order + payment + refund truth and reconcile local state safely."""
    snap = _fetch_reconcile_snapshot(attempt.status, attempt.cashfree_order_id)
    return _apply_reconcile_snapshot_locked(db, attempt, snap, actor_user_id=actor_user_id)


def _wait_for_reserving_sync(
    db: Optional[Session],
    clinic_id: uuid.UUID,
    draft_id: str,
    current_user,
    *,
    timeout_sec: float = 4.0,
) -> Optional[CashfreePaymentResponse]:
    """Wait briefly (without holding DB locks) while another worker finishes Cashfree order creation."""
    deadline = _time.monotonic() + timeout_sec
    while _time.monotonic() < deadline:
        _time.sleep(0.05)
        with SessionLocal() as poll_db:
            row = (
                poll_db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.registration_draft_id == draft_id,
                    PaymentAttempt.status.in_(("SUCCESS", "CREATED", "PENDING")),
                )
                .order_by(PaymentAttempt.created_at.desc())
                .first()
            )
            if row is None:
                return None
            if row.payment_session_id != RESERVING_SESSION_SENTINEL or row.status == "SUCCESS":
                _authorize_attempt_access(row, current_user, db=poll_db)
                return _to_response(row, reused=True)
    return None


async def _await_for_reserving_async(
    clinic_id: uuid.UUID,
    draft_id: str,
    current_user,
    *,
    timeout_sec: float = 5.0,
) -> Optional[CashfreePaymentResponse]:
    """Async non-blocking wait while another worker finishes Cashfree order creation."""
    deadline = _time.monotonic() + timeout_sec
    while _time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        def _check():
            with SessionLocal() as poll_db:
                row = (
                    poll_db.query(PaymentAttempt)
                    .filter(
                        PaymentAttempt.clinic_id == clinic_id,
                        PaymentAttempt.registration_draft_id == draft_id,
                        PaymentAttempt.status.in_(("SUCCESS", "CREATED", "PENDING")),
                    )
                    .order_by(PaymentAttempt.created_at.desc())
                    .first()
                )
                if row is None:
                    return ("none", None)
                if row.payment_session_id != RESERVING_SESSION_SENTINEL or row.status == "SUCCESS":
                    _authorize_attempt_access(row, current_user, db=poll_db)
                    return ("ready", _to_response(row, reused=True))
                return ("waiting", None)
        state, resp = await run_in_threadpool(_check)
        if state == "none":
            return None
        if state == "ready":
            return resp
    return None


def _abort_reserved_attempt(db: Session, attempt_id: uuid.UUID, err_code: str, err_msg: str) -> None:
    """Release partial-unique draft reservation cleanly if Cashfree order creation failed."""
    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == attempt_id).with_for_update().first()
    if att and att.status == "CREATED" and att.payment_session_id == RESERVING_SESSION_SENTINEL:
        transition_payment_status(att, "FAILED")
        att.gateway_order_status = "FAILED"
        att.error_code = (err_code or "GATEWAY_ERROR")[:80]
        att.error_message = (err_msg or "Payment gateway order creation failed")[:250]
        db.commit()


def _finalize_reserved_attempt(
    db: Session,
    attempt_id: uuid.UUID,
    gw_order: Dict[str, Any],
    *,
    actor_user_id: uuid.UUID,
    audit_event: str,
    audit_after: Dict[str, Any],
) -> CashfreePaymentResponse:
    """Persist Cashfree payment_session_id into reserved attempt (never downgrades fast-webhook SUCCESS)."""
    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == attempt_id).with_for_update().first()
    if not att:
        raise HTTPException(status_code=500, detail="Reserved payment attempt missing")
    session_id = str(gw_order.get("payment_session_id") or "").strip()
    if session_id and att.payment_session_id == RESERVING_SESSION_SENTINEL:
        att.payment_session_id = session_id
    if gw_order.get("order_id"):
        att.cashfree_order_id = str(gw_order["order_id"])
    if att.status == "CREATED":
        att.gateway_order_status = str(gw_order.get("order_status") or "ACTIVE")
        transition_payment_status(att, "PENDING")
    att.last_verified_at = datetime.now(timezone.utc)
    audit_service.log(
        db,
        audit_event,
        actor_user_id=actor_user_id,
        entity_type="payment_attempt",
        entity_id=att.id,
        after={**audit_after, "order_id": att.cashfree_order_id},
    )
    db.commit()
    db.refresh(att)
    return _to_response(att, reused=False)


def _commit_and_reuse_attempt(
    db: Session,
    clinic_id: uuid.UUID,
    draft_id: str,
    attempt_template: PaymentAttempt,
    current_user,
) -> tuple[bool, Any]:
    """
    Insert `CREATED` reservation row atomically and commit immediately (no lock held over HTTP!).
    Returns (won_reservation=True, attempt.id) or (False, winning_attempt_or_None).
    """
    try:
        db.add(attempt_template)
        db.commit()
        return True, attempt_template.id
    except IntegrityError:
        db.rollback()
        winner = (
            db.query(PaymentAttempt)
            .filter(
                PaymentAttempt.clinic_id == clinic_id,
                PaymentAttempt.registration_draft_id == draft_id,
                PaymentAttempt.status.in_(("SUCCESS", "CREATED", "PENDING")),
            )
            .order_by(PaymentAttempt.created_at.desc())
            .first()
        )
        if winner is not None:
            _authorize_attempt_access(winner, current_user, db=db)
            if winner.payment_session_id != RESERVING_SESSION_SENTINEL or winner.status == "SUCCESS":
                return False, _to_response(winner, reused=True)
            return False, "__WAIT__"
        raise HTTPException(status_code=409, detail="Concurrent payment creation conflict. Please retry.")


def _prepare_upi_order_phase1(
    db: Session,
    payload: CashfreeOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> Dict[str, Any]:
    """Phase 1 (short DB TX): validate billing, inspect/reserve active attempt, emit next action without calling Cashfree."""
    clinic_id = resolve_clinic_id(current_user)
    _acquire_draft_lock(db, clinic_id, payload.registration_draft_id)

    price_map = test_repo.get_current_prices(db, payload.test_ids)
    if len(price_map) != len(payload.test_ids):
        missing = [str(t) for t in payload.test_ids if str(t) not in price_map]
        raise HTTPException(status_code=400, detail=f"Selected test(s) not found: {missing}")

    server_total = _q2(sum((Decimal(str(v)) for v in price_map.values()), Decimal("0.00")))
    discount_amt = _q2(payload.discount_amount)
    if discount_amt < 0 or discount_amt > server_total:
        raise HTTPException(status_code=400, detail="Discount amount cannot exceed total bill amount")

    net_payable = _q2(server_total - discount_amt)
    payable_amt = _q2(payload.amount_paid)
    if payable_amt <= 0 or payable_amt > net_payable:
        raise HTTPException(status_code=400, detail="Payable amount must be between 0.01 and net payable")
    min_required = _q2(net_payable * Decimal("0.20"))
    if net_payable > 0 and payable_amt < min_required:
        raise HTTPException(
            status_code=400,
            detail=f"Minimum payment is 20% of net payable (INR {min_required})",
        )

    bill_hash = compute_bill_hash(
        clinic_id=clinic_id,
        registration_draft_id=payload.registration_draft_id,
        test_ids=payload.test_ids,
        total_amount=server_total,
        discount_amount=discount_amt,
        payable_amount=payable_amt,
        currency="INR",
    )

    existing_attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == payload.registration_draft_id,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .all()
    )
    if existing_attempts:
        role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
        scope_val = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own"))
        if role_val != "admin" and scope_val != "all" and any(a.cashier_user_id != current_user.id for a in existing_attempts):
            raise HTTPException(status_code=403, detail="This registration draft belongs to another staff session.")

    primary_success = next(
        (a for a in existing_attempts if a.status == "SUCCESS" and not a.overpayment_flag),
        None,
    )
    if primary_success is not None:
        if primary_success.patient_id is not None:
            raise HTTPException(status_code=409, detail="Payment is already completed and linked to a registered patient.")
        return {"action": "return", "response": _to_response(primary_success, reused=True)}

    now = datetime.now(timezone.utc)
    active_attempt = next((a for a in existing_attempts if a.status in ("CREATED", "PENDING")), None)
    if active_attempt is not None:
        is_reserving = active_attempt.payment_session_id == RESERVING_SESSION_SENTINEL
        res_age = (now - (_as_utc(active_attempt.created_at) or now)).total_seconds()
        if is_reserving and res_age < 20:
            db.commit()
            return {"action": "wait", "clinic_id": clinic_id, "draft_id": payload.registration_draft_id}

        needs_reconcile = (
            is_reserving
            or (active_attempt.expires_at and _as_utc(active_attempt.expires_at) <= now)
            or not active_attempt.last_verified_at
            or (now - _as_utc(active_attempt.last_verified_at)).total_seconds() >= 4
        )
        if needs_reconcile:
            db.commit()
            return {
                "action": "reconcile_then_retry",
                "attempt_id": active_attempt.id,
                "status": active_attempt.status,
                "cashfree_order_id": active_attempt.cashfree_order_id,
            }

        if active_attempt.bill_hash == bill_hash and (not active_attempt.expires_at or _as_utc(active_attempt.expires_at) > now):
            db.commit()
            return {"action": "return", "response": _to_response(active_attempt, reused=True)}

        if not payload.force_new_if_amount_changed:
            raise HTTPException(
                status_code=409,
                detail="Pending UPI QR exists for a different amount. Verify or cancel it before recreating.",
            )
        db.commit()
        return {
            "action": "terminate_then_retry",
            "attempt_id": active_attempt.id,
            "cashfree_order_id": active_attempt.cashfree_order_id,
            "term_key": f"term-{active_attempt.id}-{bill_hash[:10]}",
        }

    next_revision = max((a.invoice_revision for a in existing_attempts), default=0) + 1
    order_id = f"AKR{now.strftime('%y%m%d')}_{uuid.uuid4().hex[:18].upper()}"
    expiry_mins = max(15, int(settings.CASHFREE_ORDER_EXPIRY_MINUTES or 30))
    expires_at = now + timedelta(minutes=expiry_mins)
    expiry_iso = expires_at.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(timespec="seconds")

    from backend.app.core.lab_settings import get_effective_lab_settings
    eff_lab_phone = get_effective_lab_settings().get("lab_phone") or settings.LAB_PHONE
    phone = "".join(c for c in str(payload.customer_phone or eff_lab_phone or "9999999999") if c.isdigit())[-10:]
    if len(phone) != 10 or phone[0] not in "6789":
        phone = "9999999999"
    cust_seed = f"{clinic_id}:{payload.registration_draft_id}:{phone}"
    customer_id = "cust_" + hashlib.sha256(cust_seed.encode("utf-8")).hexdigest()[:20]

    base_url = (settings.APP_PUBLIC_BASE_URL or "http://localhost:8000").rstrip("/")
    notify_url = (settings.CASHFREE_WEBHOOK_URL or "").strip() or (
        f"{base_url}/api/webhooks/cashfree" if base_url.startswith("https://") else None
    )

    raw_cust_digits = "".join(c for c in str(payload.customer_phone or "") if c.isdigit())[-10:]
    has_patient_mobile = len(raw_cust_digits) == 10 and raw_cust_digits[0] in "6789" and raw_cust_digits != "9999999999"
    clean_cust_name = (getattr(payload, "customer_ref", None) or "").strip()[:120]

    reservation = PaymentAttempt(
        clinic_id=clinic_id,
        registration_draft_id=payload.registration_draft_id,
        invoice_ref=f"INV-DRAFT-{payload.registration_draft_id[:36]}",
        cashier_user_id=current_user.id,
        provider="cashfree",
        cashfree_order_id=order_id,
        payment_session_id=RESERVING_SESSION_SENTINEL,
        amount=payable_amt,
        currency="INR",
        payment_method="upi_qr",
        status="CREATED",
        gateway_order_status="RESERVING",
        idempotency_key=idempotency_key,
        invoice_revision=next_revision,
        bill_hash=bill_hash,
        registration_payload={
            "total_amount": str(server_total),
            "discount_amount": str(discount_amt),
            "payable_amount": str(payable_amt),
            "test_ids": sorted(str(t) for t in payload.test_ids),
            **({"mobile": raw_cust_digits} if has_patient_mobile else {}),
            **({"patient_name": clean_cust_name} if clean_cust_name else {}),
        },
        expires_at=expires_at,
        last_verified_at=now,
    )
    won, res_or_id = _commit_and_reuse_attempt(
        db, clinic_id, payload.registration_draft_id, reservation, current_user
    )
    if not won:
        if res_or_id == "__WAIT__":
            return {"action": "wait", "clinic_id": clinic_id, "draft_id": payload.registration_draft_id}
        return {"action": "return", "response": res_or_id}

    return {
        "action": "create_gateway",
        "attempt_id": res_or_id,
        "order_id": order_id,
        "amount": float(payable_amt),
        "customer_id": customer_id,
        "customer_phone": phone,
        "notify_url": notify_url,
        "expiry_iso": expiry_iso,
        "gw_idem_key": f"ord-{bill_hash[:28]}-r{next_revision}",
        "audit_after": {
            "draft_id": payload.registration_draft_id,
            "amount": str(payable_amt),
            "revision": next_revision,
            "env": settings.CASHFREE_ENV,
        },
    }


def _apply_terminate_supersede_locked(
    db: Session,
    attempt_id: uuid.UUID,
    term_ok: bool,
    term_err_msg: Optional[str],
    note: str,
) -> None:
    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == attempt_id).with_for_update().first()
    if not att:
        return
    if term_ok and att.status in ("CREATED", "PENDING"):
        att.gateway_order_status = "TERMINATED"
        transition_payment_status(att, "CANCELLED")
        att.reconciliation_note = note
        db.commit()
    elif not term_ok and att.status in ("CREATED", "PENDING"):
        att.reconciliation_note = f"Supersede terminate failed: {term_err_msg}"
        db.commit()


def create_or_reuse_upi_order(
    db: Session,
    payload: CashfreeOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> CashfreePaymentResponse:
    """
    Create or safely reuse a Cashfree dynamic UPI QR order for a Patient Add draft.
    Zero DB connections or row locks are held while waiting on Cashfree HTTP calls.
    """
    try:
        settings.require_cashfree_config()
    except ValueError as cfg_err:
        raise HTTPException(status_code=503, detail=str(cfg_err))

    for _ in range(4):
        plan = _prepare_upi_order_phase1(db, payload, current_user, idempotency_key=idempotency_key)
        act = plan["action"]
        if act == "return":
            return plan["response"]
        if act == "wait":
            waited = _wait_for_reserving_sync(db, plan["clinic_id"], plan["draft_id"], current_user)
            if waited is not None:
                return waited
            continue
        if act == "reconcile_then_retry":
            snap = _fetch_reconcile_snapshot(plan["status"], plan["cashfree_order_id"])
            att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
            if att:
                _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                db.commit()
                _flush_whatsapp_events(db)
                if att.status == "SUCCESS":
                    return _to_response(att, reused=True)
            continue
        if act == "terminate_then_retry":
            snap = _fetch_reconcile_snapshot("PENDING", plan["cashfree_order_id"])
            att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
            if att:
                _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                db.commit()
                if att.status == "SUCCESS":
                    return _to_response(att, reused=True)
                still_active = att.status in ("CREATED", "PENDING")
            else:
                still_active = False
            if still_active:
                try:
                    cashfree_gateway.terminate_order(plan["cashfree_order_id"], idempotency_key=plan["term_key"])
                    _apply_terminate_supersede_locked(db, plan["attempt_id"], True, None, "Superseded due to billing amount/test update")
                except cashfree_gateway.CashfreeGatewayError as term_err:
                    _apply_terminate_supersede_locked(db, plan["attempt_id"], False, term_err.message, "")
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot replace pending UPI order because a gateway transaction is active or unreachable. Please refresh payment status.",
                    ) from term_err
            continue
        if act == "create_gateway":
            try:
                gw_order = cashfree_gateway.create_order(
                    order_id=plan["order_id"],
                    amount=plan["amount"],
                    currency="INR",
                    customer_id=plan["customer_id"],
                    customer_phone=plan["customer_phone"],
                    return_url=None,
                    notify_url=plan["notify_url"],
                    expiry_iso=plan["expiry_iso"],
                    idempotency_key=plan["gw_idem_key"],
                )
            except cashfree_gateway.CashfreeGatewayError as gw_err:
                _abort_reserved_attempt(db, plan["attempt_id"], gw_err.code, gw_err.message)
                raise HTTPException(status_code=gw_err.status_code, detail=gw_err.message)
            if not gw_order.get("payment_session_id"):
                _abort_reserved_attempt(db, plan["attempt_id"], "MISSING_SESSION_ID", "Payment gateway did not return a payment_session_id")
                raise HTTPException(status_code=502, detail="Payment gateway did not return a payment_session_id")
            return _finalize_reserved_attempt(
                db,
                plan["attempt_id"],
                gw_order,
                actor_user_id=current_user.id,
                audit_event="payment.order_created",
                audit_after=plan["audit_after"],
            )
    raise HTTPException(status_code=409, detail="Concurrent payment attempt in progress. Please retry.")


async def acreate_or_reuse_upi_order(
    payload: CashfreeOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> CashfreePaymentResponse:
    """
    Async non-blocking version for FastAPI routes:
    Holds ZERO DB connections and ZERO OS threads while awaiting Cashfree HTTP.
    """
    try:
        settings.require_cashfree_config()
    except ValueError as cfg_err:
        raise HTTPException(status_code=503, detail=str(cfg_err))

    def _p1():
        with SessionLocal() as db:
            return _prepare_upi_order_phase1(db, payload, current_user, idempotency_key=idempotency_key)

    for _ in range(4):
        plan = await run_in_threadpool(_p1)
        act = plan["action"]
        if act == "return":
            return plan["response"]
        if act == "wait":
            waited = await _await_for_reserving_async(plan["clinic_id"], plan["draft_id"], current_user)
            if waited is not None:
                return waited
            continue
        if act == "reconcile_then_retry":
            snap = await _afetch_reconcile_snapshot(plan["status"], plan["cashfree_order_id"])
            def _apply_rec():
                with SessionLocal() as db:
                    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
                    if not att:
                        return None
                    _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                    db.commit()
                    _flush_whatsapp_events(db)
                    return _to_response(att, reused=True) if att.status == "SUCCESS" else None
            done_resp = await run_in_threadpool(_apply_rec)
            if done_resp is not None:
                return done_resp
            continue
        if act == "terminate_then_retry":
            snap = await _afetch_reconcile_snapshot("PENDING", plan["cashfree_order_id"])
            def _check_term():
                with SessionLocal() as db:
                    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
                    if not att:
                        return None, False
                    _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                    db.commit()
                    if att.status == "SUCCESS":
                        return _to_response(att, reused=True), False
                    return None, att.status in ("CREATED", "PENDING")
            done_resp, still_active = await run_in_threadpool(_check_term)
            if done_resp is not None:
                return done_resp
            if still_active:
                try:
                    await cashfree_gateway.aterminate_order(plan["cashfree_order_id"], idempotency_key=plan["term_key"])
                    await run_in_threadpool(
                        lambda: _tx_run(lambda db: _apply_terminate_supersede_locked(db, plan["attempt_id"], True, None, "Superseded due to billing amount/test update"))
                    )
                except cashfree_gateway.CashfreeGatewayError as term_err:
                    await run_in_threadpool(
                        lambda: _tx_run(lambda db: _apply_terminate_supersede_locked(db, plan["attempt_id"], False, term_err.message, ""))
                    )
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot replace pending UPI order because a gateway transaction is active or unreachable. Please refresh payment status.",
                    ) from term_err
            continue
        if act == "create_gateway":
            try:
                gw_order = await cashfree_gateway.acreate_order(
                    order_id=plan["order_id"],
                    amount=plan["amount"],
                    currency="INR",
                    customer_id=plan["customer_id"],
                    customer_phone=plan["customer_phone"],
                    return_url=None,
                    notify_url=plan["notify_url"],
                    expiry_iso=plan["expiry_iso"],
                    idempotency_key=plan["gw_idem_key"],
                )
            except cashfree_gateway.CashfreeGatewayError as gw_err:
                await run_in_threadpool(lambda: _tx_run(lambda db: _abort_reserved_attempt(db, plan["attempt_id"], gw_err.code, gw_err.message)))
                raise HTTPException(status_code=gw_err.status_code, detail=gw_err.message)
            if not gw_order.get("payment_session_id"):
                await run_in_threadpool(lambda: _tx_run(lambda db: _abort_reserved_attempt(db, plan["attempt_id"], "MISSING_SESSION_ID", "Payment gateway did not return a payment_session_id")))
                raise HTTPException(status_code=502, detail="Payment gateway did not return a payment_session_id")
            return await run_in_threadpool(
                lambda: _tx_run(
                    lambda db: _finalize_reserved_attempt(
                        db,
                        plan["attempt_id"],
                        gw_order,
                        actor_user_id=current_user.id,
                        audit_event="payment.order_created",
                        audit_after=plan["audit_after"],
                    )
                )
            )
    raise HTTPException(status_code=409, detail="Concurrent payment attempt in progress. Please retry.")


def _tx_run(fn):
    with SessionLocal() as db:
        return fn(db)


def _should_reconcile_attempt(attempt: PaymentAttempt, *, reconcile_terminal: bool = False) -> bool:
    if attempt.status in ("CREATED", "PENDING", "REQUIRES_REVIEW", "REFUND_PENDING"):
        return True
    if attempt.status in ("CANCELLED", "EXPIRED") and not attempt.cf_payment_id:
        if reconcile_terminal:
            return True
        now = datetime.now(timezone.utc)
        age = now - _as_utc(attempt.created_at)
        since_verified = now - _as_utc(attempt.last_verified_at) if attempt.last_verified_at else timedelta(hours=1)
        return age <= timedelta(hours=24) and since_verified >= timedelta(seconds=10)
    return False


def get_payment_status(
    db: Session,
    payment_id: uuid.UUID,
    current_user,
    *,
    reconcile: bool = True,
    reconcile_terminal: bool = False,
) -> CashfreePaymentResponse:
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Payment record not found")
    _authorize_attempt_access(attempt, current_user, db=db)

    if reconcile and _should_reconcile_attempt(attempt, reconcile_terminal=reconcile_terminal):
        st, oid = attempt.status, attempt.cashfree_order_id
        snap = _fetch_reconcile_snapshot(st, oid)
        locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
        if locked:
            _apply_reconcile_snapshot_locked(db, locked, snap, actor_user_id=current_user.id)
            db.commit()
            _flush_whatsapp_events(db)
            return _to_response(locked, reused=True)
    return _to_response(attempt, reused=True)


async def aget_payment_status(
    payment_id: uuid.UUID,
    current_user,
    *,
    reconcile: bool = True,
    reconcile_terminal: bool = False,
) -> CashfreePaymentResponse:
    def _read():
        with SessionLocal() as db:
            attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).first()
            if not attempt:
                raise HTTPException(status_code=404, detail="Payment record not found")
            _authorize_attempt_access(attempt, current_user, db=db)
            needs_rec = reconcile and _should_reconcile_attempt(attempt, reconcile_terminal=reconcile_terminal)
            return attempt.status, attempt.cashfree_order_id, needs_rec, _to_response(attempt, reused=True)

    st, oid, needs_rec, initial_resp = await run_in_threadpool(_read)
    if not needs_rec:
        return initial_resp

    snap = await _afetch_reconcile_snapshot(st, oid)

    def _apply():
        with SessionLocal() as db:
            locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
            if not locked:
                raise HTTPException(status_code=404, detail="Payment record not found")
            _apply_reconcile_snapshot_locked(db, locked, snap, actor_user_id=current_user.id)
            db.commit()
            _flush_whatsapp_events(db)
            return _to_response(locked, reused=True)

    return await run_in_threadpool(_apply)


def _build_draft_status_response(attempts: List[PaymentAttempt]) -> CashfreeDraftStatusResponse:
    success_att = next((a for a in attempts if a.status == "SUCCESS" and not a.overpayment_flag), None)
    active_att = next((a for a in attempts if a.status in ("CREATED", "PENDING")), None)
    latest_att = attempts[0]
    blocks_cash = bool(success_att or active_att)
    msg = None
    if success_att:
        msg = "A Cashfree UPI payment has already succeeded for this draft."
    elif active_att:
        msg = "An active Cashfree UPI QR payment is pending for this draft."
    return CashfreeDraftStatusResponse(
        has_attempt=True,
        active_attempt=_to_response(active_att, reused=True) if active_att else None,
        successful_attempt=_to_response(success_att, reused=True) if success_att else None,
        latest_attempt=_to_response(latest_att, reused=True),
        blocks_cash_payment=blocks_cash,
        message=msg,
    )


def get_draft_payment_state(
    db: Session,
    registration_draft_id: str,
    current_user,
    *,
    reconcile: bool = True,
) -> CashfreeDraftStatusResponse:
    clinic_id = resolve_clinic_id(current_user)
    attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == registration_draft_id,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .all()
    )
    if not attempts:
        return CashfreeDraftStatusResponse(has_attempt=False, blocks_cash_payment=False)

    role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
    scope_val = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own"))
    if role_val != "admin" and scope_val != "all" and any(a.cashier_user_id != current_user.id for a in attempts):
        raise HTTPException(status_code=403, detail="This registration draft belongs to another staff session.")

    if reconcile and settings.cashfree_configured:
        targets = [(a.id, a.status, a.cashfree_order_id) for a in attempts if a.status in ("CREATED", "PENDING")]
        snaps = [(aid, _fetch_reconcile_snapshot(st, oid)) for aid, st, oid in targets]
        if snaps:
            _acquire_draft_lock(db, clinic_id, registration_draft_id)
            for aid, snap in snaps:
                locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == aid).with_for_update().first()
                if locked and locked.status in ("CREATED", "PENDING"):
                    _apply_reconcile_snapshot_locked(db, locked, snap, actor_user_id=current_user.id)
            db.commit()
            _flush_whatsapp_events(db)
            attempts = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.registration_draft_id == registration_draft_id,
                )
                .order_by(PaymentAttempt.created_at.desc())
                .all()
            )
    return _build_draft_status_response(attempts)


async def aget_draft_payment_state(
    registration_draft_id: str,
    current_user,
    *,
    reconcile: bool = True,
) -> CashfreeDraftStatusResponse:
    clinic_id = resolve_clinic_id(current_user)

    def _read():
        with SessionLocal() as db:
            attempts = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.registration_draft_id == registration_draft_id,
                )
                .order_by(PaymentAttempt.created_at.desc())
                .all()
            )
            if not attempts:
                return None, []
            role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
            scope_val = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own"))
            if role_val != "admin" and scope_val != "all" and any(a.cashier_user_id != current_user.id for a in attempts):
                raise HTTPException(status_code=403, detail="This registration draft belongs to another staff session.")
            targets = [(a.id, a.status, a.cashfree_order_id) for a in attempts if a.status in ("CREATED", "PENDING")]
            return _build_draft_status_response(attempts), targets

    initial_resp, targets = await run_in_threadpool(_read)
    if initial_resp is None:
        return CashfreeDraftStatusResponse(has_attempt=False, blocks_cash_payment=False)
    if not (reconcile and settings.cashfree_configured and targets):
        return initial_resp

    snaps = await asyncio.gather(*(_afetch_reconcile_snapshot(st, oid) for _, st, oid in targets))
    paired = [(targets[idx][0], snaps[idx]) for idx in range(len(targets))]

    def _apply():
        with SessionLocal() as db:
            _acquire_draft_lock(db, clinic_id, registration_draft_id)
            for aid, snap in paired:
                locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == aid).with_for_update().first()
                if locked and locked.status in ("CREATED", "PENDING"):
                    _apply_reconcile_snapshot_locked(db, locked, snap, actor_user_id=current_user.id)
            db.commit()
            _flush_whatsapp_events(db)
            attempts = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.registration_draft_id == registration_draft_id,
                )
                .order_by(PaymentAttempt.created_at.desc())
                .all()
            )
            return _build_draft_status_response(attempts)

    return await run_in_threadpool(_apply)


def cancel_pending_attempt(
    db: Session,
    payment_id: uuid.UUID,
    reason: str,
    current_user,
) -> CashfreePaymentResponse:
    """Verify gateway status first; cancel active unpaid UPI order outside DB locks."""
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Payment record not found")
    _authorize_attempt_access(attempt, current_user, db=db)

    if attempt.status == "SUCCESS":
        raise HTTPException(status_code=409, detail="Cannot cancel a payment that has already succeeded.")

    if attempt.status in ("CREATED", "PENDING"):
        if settings.cashfree_configured:
            snap = _fetch_reconcile_snapshot(attempt.status, attempt.cashfree_order_id)
            locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
            if locked:
                _apply_reconcile_snapshot_locked(db, locked, snap, actor_user_id=current_user.id)
                db.commit()
                if locked.status == "SUCCESS":
                    return _to_response(locked, reused=True)
                still_active = locked.status in ("CREATED", "PENDING")
                oid = locked.cashfree_order_id
            else:
                still_active, oid = False, ""

            if still_active:
                try:
                    cashfree_gateway.terminate_order(
                        oid,
                        idempotency_key=f"cancel-{payment_id}-{uuid.uuid4().hex[:8]}",
                    )
                    gw_term = True
                except cashfree_gateway.CashfreeGatewayError as exc:
                    raise HTTPException(status_code=409, detail=f"Unable to terminate pending UPI order on gateway: {exc.message}")
            else:
                gw_term = False
        else:
            gw_term = False

        locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
        if locked and locked.status in ("CREATED", "PENDING"):
            if gw_term:
                locked.gateway_order_status = "TERMINATED"
            transition_payment_status(locked, "CANCELLED")
            locked.reconciliation_note = reason[:250]
            audit_service.log(
                db,
                "payment.cancelled",
                actor_user_id=current_user.id,
                entity_type="payment_attempt",
                entity_id=locked.id,
                after={"order_id": locked.cashfree_order_id, "reason": reason[:200]},
            )
            db.commit()
            return _to_response(locked, reused=True)
        if locked:
            return _to_response(locked, reused=True)
    return _to_response(attempt, reused=True)


async def acancel_pending_attempt(
    payment_id: uuid.UUID,
    reason: str,
    current_user,
) -> CashfreePaymentResponse:
    def _read():
        with SessionLocal() as db:
            att = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).first()
            if not att:
                raise HTTPException(status_code=404, detail="Payment record not found")
            _authorize_attempt_access(att, current_user, db=db)
            if att.status == "SUCCESS":
                raise HTTPException(status_code=409, detail="Cannot cancel a payment that has already succeeded.")
            return att.status, att.cashfree_order_id, _to_response(att, reused=True)

    st, oid, resp0 = await run_in_threadpool(_read)
    if st not in ("CREATED", "PENDING"):
        return resp0

    gw_term = False
    if settings.cashfree_configured:
        snap = await _afetch_reconcile_snapshot(st, oid)
        def _pre_cancel():
            with SessionLocal() as db:
                locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
                if not locked:
                    raise HTTPException(status_code=404, detail="Payment record not found")
                _apply_reconcile_snapshot_locked(db, locked, snap, actor_user_id=current_user.id)
                db.commit()
                if locked.status == "SUCCESS":
                    return True, _to_response(locked, reused=True)
                return locked.status not in ("CREATED", "PENDING"), _to_response(locked, reused=True)
        done, resp1 = await run_in_threadpool(_pre_cancel)
        if done:
            return resp1
        try:
            await cashfree_gateway.aterminate_order(oid, idempotency_key=f"cancel-{payment_id}-{uuid.uuid4().hex[:8]}")
            gw_term = True
        except cashfree_gateway.CashfreeGatewayError as exc:
            raise HTTPException(status_code=409, detail=f"Unable to terminate pending UPI order on gateway: {exc.message}")

    def _finish():
        with SessionLocal() as db:
            locked = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
            if not locked:
                raise HTTPException(status_code=404, detail="Payment record not found")
            if locked.status in ("CREATED", "PENDING"):
                if gw_term:
                    locked.gateway_order_status = "TERMINATED"
                transition_payment_status(locked, "CANCELLED")
                locked.reconciliation_note = reason[:250]
                audit_service.log(
                    db,
                    "payment.cancelled",
                    actor_user_id=current_user.id,
                    entity_type="payment_attempt",
                    entity_id=locked.id,
                    after={"order_id": locked.cashfree_order_id, "reason": reason[:200]},
                )
                db.commit()
            return _to_response(locked, reused=True)

    return await run_in_threadpool(_finish)


def _claim_patient_refund_phase1(
    db: Session,
    payment_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    current_admin,
) -> Dict[str, Any]:
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Payment record not found")
    _authorize_attempt_access(attempt, current_admin)

    if attempt.status in ("REFUND_PENDING", "REFUNDED"):
        raise HTTPException(status_code=409, detail=f"Refund already in state {attempt.status}")
    if attempt.status != "SUCCESS":
        raise HTTPException(status_code=409, detail="Only verified SUCCESS payments can be refunded")

    refund_amt = _q2(payload.refund_amount if payload.refund_amount is not None else attempt.amount)
    if refund_amt <= 0 or refund_amt > _q2(attempt.amount):
        raise HTTPException(status_code=400, detail="Refund amount must be > 0 and <= paid amount")

    refund_id = f"REF_{attempt.cashfree_order_id[-12:]}_{uuid.uuid4().hex[:10].upper()}"
    # Claim REFUND_PENDING upfront inside short lock so double-refund cannot race while HTTP runs
    transition_payment_status(attempt, "REFUND_PENDING")
    attempt.refund_id = refund_id
    attempt.refund_amount = refund_amt
    attempt.refund_reason = payload.refund_reason
    attempt.refund_status = "INITIATING"
    oid = attempt.cashfree_order_id
    db.commit()
    return {
        "order_id": oid,
        "refund_id": refund_id,
        "refund_amt": refund_amt,
        "idem_key": f"ref-{refund_id}",
    }


def _rollback_patient_refund_claim(db: Session, payment_id: uuid.UUID) -> None:
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
    if attempt and attempt.status == "REFUND_PENDING" and attempt.refund_status == "INITIATING":
        transition_payment_status(attempt, "SUCCESS")
        attempt.refund_status = "FAILED"
        db.commit()


def _finalize_patient_refund_phase3(
    db: Session,
    payment_id: uuid.UUID,
    gw_ref: Dict[str, Any],
    payload: CashfreeRefundRequest,
    current_admin,
) -> CashfreePaymentResponse:
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Payment record not found")

    attempt.cf_refund_id = str(gw_ref.get("cf_refund_id") or "") or None
    gw_ref_status = str(gw_ref.get("refund_status") or "PENDING").upper() or "PENDING"

    if gw_ref_status in ("FAILED", "CANCELLED"):
        if attempt.status == "REFUNDED":
            db.commit()
            return _to_response(attempt, reused=True)
        if attempt.status != "REFUND_PENDING":
            db.commit()
            return _to_response(attempt, reused=True)
        attempt.refund_status = gw_ref_status
        transition_payment_status(attempt, "SUCCESS")
        audit_service.log(
            db,
            "payment.refund_failed",
            actor_user_id=current_admin.id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={
                "order_id": attempt.cashfree_order_id,
                "refund_id": attempt.refund_id,
                "refund_amount": str(attempt.refund_amount),
                "refund_status": gw_ref_status,
                "reason": payload.refund_reason,
            },
        )
        _queue_refund_whatsapp(db, attempt, gw_ref_status, reason=payload.refund_reason)
        db.commit()
        _flush_whatsapp_events(db)
        return _to_response(attempt, reused=True)

    if not (attempt.status == "REFUNDED" and str(attempt.refund_status or "").upper() == "SUCCESS" and gw_ref_status != "SUCCESS"):
        attempt.refund_status = gw_ref_status
    if gw_ref_status == "SUCCESS" and attempt.status in ("SUCCESS", "REFUND_PENDING"):
        transition_payment_status(attempt, "REFUNDED")

    _sync_patient_on_refund(
        db,
        attempt,
        actor_user_id=current_admin.id,
        cancel_order=payload.cancel_order,
    )
    audit_service.log(
        db,
        "payment.refund_initiated",
        actor_user_id=current_admin.id,
        entity_type="payment_attempt",
        entity_id=attempt.id,
        after={
            "order_id": attempt.cashfree_order_id,
            "refund_id": attempt.refund_id,
            "refund_amount": str(attempt.refund_amount),
            "refund_status": attempt.refund_status,
            "reason": payload.refund_reason,
        },
    )
    _queue_refund_whatsapp(db, attempt, attempt.refund_status or "PENDING", reason=payload.refund_reason)
    is_refund_pending = attempt.status == "REFUND_PENDING"
    db.commit()
    _flush_whatsapp_events(db)
    if is_refund_pending:
        try:
            from backend.app.services.payment_reconciler import wake_payment_reconciler
            wake_payment_reconciler()
        except Exception:
            pass
    return _to_response(attempt, reused=True)


def initiate_refund(
    db: Session,
    payment_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    current_admin,
) -> CashfreePaymentResponse:
    """Admin-only Cashfree refund initiation without holding DB locks over Cashfree HTTP."""
    claim = _claim_patient_refund_phase1(db, payment_id, payload, current_admin)
    try:
        gw_ref = cashfree_gateway.create_refund(
            order_id=claim["order_id"],
            refund_id=claim["refund_id"],
            refund_amount=float(claim["refund_amt"]),
            refund_note=payload.refund_reason,
            idempotency_key=claim["idem_key"],
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        if not exc.retryable:
            _rollback_patient_refund_claim(db, payment_id)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return _finalize_patient_refund_phase3(db, payment_id, gw_ref, payload, current_admin)


async def ainitiate_refund(
    payment_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    current_admin,
) -> CashfreePaymentResponse:
    claim = await run_in_threadpool(lambda: _tx_run(lambda db: _claim_patient_refund_phase1(db, payment_id, payload, current_admin)))
    try:
        gw_ref = await cashfree_gateway.acreate_refund(
            order_id=claim["order_id"],
            refund_id=claim["refund_id"],
            refund_amount=float(claim["refund_amt"]),
            refund_note=payload.refund_reason,
            idempotency_key=claim["idem_key"],
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        if not exc.retryable:
            await run_in_threadpool(lambda: _tx_run(lambda db: _rollback_patient_refund_claim(db, payment_id)))
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return await run_in_threadpool(
        lambda: _tx_run(lambda db: _finalize_patient_refund_phase3(db, payment_id, gw_ref, payload, current_admin))
    )


def process_cashfree_webhook_stateless(
    headers: Dict[str, str],
    raw_body: bytes,
) -> tuple[Dict[str, Any], List[Dict[str, Any]], List[Dict[str, Any]], List[tuple]]:
    """
    Verify HMAC signature in-memory BEFORE acquiring any DB connection, run DB transaction
    quickly with deferred notifications, close DB, and return side-effect batches for BackgroundTasks.
    """
    lower_hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    ts = lower_hdrs.get("x-webhook-timestamp", "")
    sig = lower_hdrs.get("x-webhook-signature", "")
    if not cashfree_gateway.verify_webhook_signature(ts, raw_body, sig):
        raise HTTPException(status_code=401, detail="Invalid Cashfree webhook signature")

    from backend.app.services import corporate_email_service, corporate_payment_link_service
    with SessionLocal() as db:
        db.info["_defer_notifications"] = True
        res = process_cashfree_webhook(db, headers, raw_body)
        receipts, refunds = corporate_email_service.pop_pending_corporate_emails(db)
        wa_events = list(db.info.pop("_deferred_whatsapp_events", None) or [])
        wa_events.extend(corporate_payment_link_service.pop_corporate_refund_whatsapp(db))
        return res, receipts, refunds, wa_events


def process_cashfree_webhook(db: Session, headers: Dict[str, str], raw_body: bytes) -> Dict[str, Any]:
    """
    Verify Cashfree raw-body HMAC-SHA256 webhook signature and apply state transitions idempotently.
    Never logs raw signatures or secrets.
    """
    lower_hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    ts = lower_hdrs.get("x-webhook-timestamp", "")
    sig = lower_hdrs.get("x-webhook-signature", "")

    if not cashfree_gateway.verify_webhook_signature(ts, raw_body, sig):
        audit_service.log(
            db,
            "payment.webhook_invalid_signature",
            entity_type="payment_webhook",
            after={"has_timestamp": bool(ts), "has_signature": bool(sig)},
        )
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid Cashfree webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Malformed webhook JSON payload")

    event_type = str(payload.get("type") or "").strip()
    data = payload.get("data") or {}
    order = data.get("order") or {}
    payment = data.get("payment") or {}
    refund = data.get("refund") or {}

    link_id_wh = str(data.get("link_id") or "").strip()
    refund_id_wh = str(refund.get("refund_id") or data.get("refund_id") or "").strip() or None
    cf_refund_id_wh = str(refund.get("cf_refund_id") or data.get("cf_refund_id") or "").strip() or None
    order_id = str(
        order.get("order_id")
        or refund.get("order_id")
        or data.get("order_id")
        or link_id_wh
        or ""
    ).strip()
    cf_payment_id = str(payment.get("cf_payment_id") or order.get("transaction_id") or "").strip() or None
    event_time = str(payload.get("event_time") or ts or "").strip()

    if not event_type or (not order_id and not link_id_wh and not refund_id_wh and not cf_refund_id_wh):
        raise HTTPException(status_code=400, detail="Webhook payload missing required event type or order/refund identifier")

    # Deterministic idempotency event key for webhook delivery deduplication
    body_digest = hashlib.sha256(raw_body).hexdigest()[:16]
    key_ref = order_id or refund_id_wh or cf_refund_id_wh or link_id_wh or "unknown"
    event_key = f"{event_type}:{key_ref}:{cf_payment_id or refund_id_wh or 'none'}:{body_digest}"

    # Atomic deduplication insert (allows safe reclaim only if an earlier delivery failed)
    try:
        if db.bind and db.bind.dialect.name != "sqlite":
            inserted = db.execute(
                text(
                    "INSERT INTO payment_webhook_events "
                    "(id, provider, event_key, event_type, cashfree_order_id, cf_payment_id, signature_verified, processing_status, payload) "
                    "VALUES (gen_random_uuid(), 'cashfree', :ek, :et, :oid, :pid, true, 'processing', CAST(:pl AS jsonb)) "
                    "ON CONFLICT (event_key) DO UPDATE "
                    "SET processing_status = 'processing', processed_at = NULL "
                    "WHERE payment_webhook_events.processing_status = 'failed' "
                    "RETURNING id"
                ),
                {
                    "ek": event_key,
                    "et": event_type,
                    "oid": order_id,
                    "pid": cf_payment_id,
                    "pl": json.dumps(payload),
                },
            ).fetchone()
            if inserted is None:
                return {"status": "duplicate_ignored", "order_id": order_id, "event_type": event_type}
            wh_event = db.query(PaymentWebhookEvent).filter(PaymentWebhookEvent.event_key == event_key).first()
        else:
            existing_wh = db.query(PaymentWebhookEvent).filter(PaymentWebhookEvent.event_key == event_key).first()
            if existing_wh is not None:
                if existing_wh.processing_status != "failed":
                    return {"status": "duplicate_ignored", "order_id": order_id, "event_type": event_type}
                existing_wh.processing_status = "processing"
                existing_wh.processed_at = None
                wh_event = existing_wh
                db.flush()
            else:
                wh_event = PaymentWebhookEvent(
                    event_key=event_key,
                    event_type=event_type,
                    cashfree_order_id=order_id,
                    cf_payment_id=cf_payment_id,
                    signature_verified=True,
                    processing_status="processing",
                    payload=payload,
                )
                db.add(wh_event)
                db.flush()
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="Temporary database error recording webhook")

    if event_type == "PAYMENT_LINK_EVENT":
        from backend.app.services import corporate_payment_link_service, corporate_email_service
        try:
            corp_res = corporate_payment_link_service.process_corporate_link_webhook_event(
                db, payload, auto_commit=False
            )
            if wh_event:
                wh_event.processing_status = corp_res.get("status", "processed")
                wh_event.processed_at = datetime.now(timezone.utc)
            db.commit()
        except Exception as exc:
            db.rollback()
            try:
                failed_ev = db.query(PaymentWebhookEvent).filter(PaymentWebhookEvent.event_key == event_key).first()
                if failed_ev:
                    failed_ev.processing_status = "failed"
                    db.commit()
            except Exception:
                db.rollback()
            raise HTTPException(status_code=503, detail="Temporary error processing corporate payment webhook") from exc
        if not db.info.get("_defer_notifications"):
            corporate_email_service.flush_all_corporate_emails(db)
        return corp_res

    # Peek patient_id/draft_id first so locks always acquire in canonical Patient -> Draft -> PaymentAttempt order
    att_filter_clauses = []
    if order_id:
        att_filter_clauses.append(PaymentAttempt.cashfree_order_id == order_id)
    if event_type == "REFUND_STATUS_WEBHOOK":
        if refund_id_wh:
            att_filter_clauses.append(PaymentAttempt.refund_id == refund_id_wh)
        if cf_refund_id_wh:
            att_filter_clauses.append(PaymentAttempt.cf_refund_id == cf_refund_id_wh)

    att_peek = (
        db.query(
            PaymentAttempt.id,
            PaymentAttempt.patient_id,
            PaymentAttempt.clinic_id,
            PaymentAttempt.registration_draft_id,
        )
        .filter(or_(*att_filter_clauses))
        .first()
        if att_filter_clauses
        else None
    )
    if att_peek:
        if att_peek.patient_id:
            db.query(Patient).filter(Patient.id == att_peek.patient_id).with_for_update().first()
        _acquire_draft_lock(db, att_peek.clinic_id, att_peek.registration_draft_id)

    attempt = (
        db.query(PaymentAttempt)
        .filter(PaymentAttempt.id == att_peek.id if att_peek else or_(*att_filter_clauses))
        .with_for_update()
        .first()
        if att_filter_clauses
        else None
    )
    if not attempt:
        if event_type == "REFUND_STATUS_WEBHOOK" and (order_id or refund_id_wh or cf_refund_id_wh or link_id_wh):
            from backend.app.models.corporate_billing import CorporatePaymentLink
            from backend.app.services import corporate_payment_link_service
            corp_clauses = []
            if order_id:
                corp_clauses.append(CorporatePaymentLink.cashfree_order_id == order_id)
            if refund_id_wh:
                corp_clauses.append(CorporatePaymentLink.refund_id == refund_id_wh)
            if cf_refund_id_wh:
                corp_clauses.append(CorporatePaymentLink.cf_refund_id == cf_refund_id_wh)
            if link_id_wh:
                corp_clauses.append(CorporatePaymentLink.link_id == link_id_wh)
            corp_link_ref = (
                db.query(CorporatePaymentLink.id)
                .filter(or_(*corp_clauses))
                .first()
            )
            corp_link = (
                corporate_payment_link_service._lock_invoice_then_link(
                    db, link_record_id=corp_link_ref.id
                )
                if corp_link_ref
                else None
            )
            if corp_link:
                r_status = str(refund.get("refund_status") or "").upper()
                r_arn = str(refund.get("refund_arn") or refund.get("bank_reference") or "").strip() or None
                corporate_payment_link_service.apply_corporate_refund_status_locked(
                    db,
                    corp_link,
                    r_status=r_status,
                    refund_id=refund.get("refund_id"),
                    cf_refund_id=refund.get("cf_refund_id"),
                    refund_amount=refund.get("refund_amount"),
                    refund_arn=r_arn,
                    refund_reason=refund.get("refund_note"),
                    source="webhook",
                )
                if wh_event:
                    wh_event.processing_status = "processed"
                    wh_event.processed_at = datetime.now(timezone.utc)
                db.commit()
                if not db.info.get("_defer_notifications"):
                    from backend.app.services import corporate_email_service
                    corporate_email_service.flush_all_corporate_emails(db)
                    corporate_payment_link_service.flush_corporate_refund_whatsapp(db)
                return {"status": "processed", "order_id": order_id or corp_link.cashfree_order_id, "link_status": corp_link.status}
        if wh_event:
            wh_event.processing_status = "unmatched"
            wh_event.processed_at = datetime.now(timezone.utc)
        db.commit()
        return {"status": "unmatched", "order_id": order_id}

    # Lock draft so concurrent Cash finalization / other orders serialize cleanly
    _acquire_draft_lock(db, attempt.clinic_id, attempt.registration_draft_id)

    now = datetime.now(timezone.utc)
    if event_type == "PAYMENT_SUCCESS_WEBHOOK":
        if attempt.status in ("REFUND_PENDING", "REFUNDED"):
            if wh_event:
                wh_event.processing_status = "ignored_refund_state"
                wh_event.processed_at = now
            db.commit()
            return {"status": "ignored_refund_state", "order_id": order_id, "payment_status": attempt.status}
        raw_paid_time = payment.get("payment_time") or event_time
        paid_dt = now
        if raw_paid_time:
            try:
                paid_dt = datetime.fromisoformat(str(raw_paid_time).replace("Z", "+00:00"))
            except ValueError:
                paid_dt = now
        raw_paid_amt = (
            payment.get("payment_amount")
            if payment.get("payment_amount") is not None
            else order.get("order_amount")
        )
        paid_amt_val = _q2(raw_paid_amt) if raw_paid_amt is not None else Decimal("0.00")
        raw_paid_curr = str(payment.get("payment_currency") or order.get("order_currency") or "").strip() or None
        _mark_attempt_success(
            db,
            attempt,
            cf_payment_id=cf_payment_id,
            bank_reference=str(payment.get("bank_reference") or "") or None,
            paid_amount=paid_amt_val,
            paid_currency=raw_paid_curr,
            paid_at=paid_dt,
            actor_user_id=attempt.cashier_user_id,
            source="webhook",
        )
    elif event_type in ("PAYMENT_FAILED_WEBHOOK", "PAYMENT_USER_DROPPED_WEBHOOK"):
        if attempt.status == "SUCCESS":
            # Never overwrite an already verified successful payment
            if wh_event:
                wh_event.processing_status = "ignored_already_success"
                wh_event.processed_at = now
            db.commit()
            return {"status": "ignored_already_success", "order_id": order_id}
        attempt.error_code = str(payment.get("error_details", {}).get("error_code") or event_type)[:80]
        attempt.error_message = str(payment.get("payment_message") or event_type)[:250]
        attempt.last_verified_at = now
        if event_type == "PAYMENT_FAILED_WEBHOOK" and attempt.status in ("CREATED", "PENDING"):
            # Reconcile order status if needed or record failed attempt cleanly
            attempt.gateway_order_status = str(order.get("order_status") or attempt.gateway_order_status or "ACTIVE")
            if attempt.gateway_order_status != "ACTIVE":
                transition_payment_status(attempt, "FAILED")
    elif event_type == "ORDER_EXPIRED_WEBHOOK":
        if attempt.status in ("CREATED", "PENDING"):
            attempt.gateway_order_status = "EXPIRED"
            transition_payment_status(attempt, "EXPIRED")
    elif event_type == "REFUND_STATUS_WEBHOOK":
        r_status = str(refund.get("refund_status") or "").upper()
        r_arn = str(refund.get("refund_arn") or refund.get("bank_reference") or "").strip() or None
        if not (attempt.status == "REFUNDED" and str(attempt.refund_status or "").upper() == "SUCCESS"):
            attempt.refund_status = r_status or attempt.refund_status
        if refund_id_wh and not attempt.refund_id:
            attempt.refund_id = refund_id_wh[:64]
        attempt.cf_refund_id = str(refund.get("cf_refund_id") or attempt.cf_refund_id or "") or None
        raw_ref_amt = refund.get("refund_amount")
        if raw_ref_amt is not None and attempt.refund_amount is None:
            try:
                parsed_ref_amt = _q2(raw_ref_amt)
                if parsed_ref_amt > Decimal("0.00"):
                    attempt.refund_amount = parsed_ref_amt
            except Exception:
                pass
        raw_ref_note = str(refund.get("refund_note") or "").strip()
        if raw_ref_note and not attempt.refund_reason:
            attempt.refund_reason = raw_ref_note[:255]
        if r_arn and not attempt.bank_reference:
            attempt.bank_reference = r_arn[:64]
        if r_status == "SUCCESS" and attempt.status in ("SUCCESS", "REFUND_PENDING", "REQUIRES_REVIEW"):
            transition_payment_status(attempt, "REFUNDED")
            _sync_patient_on_refund(db, attempt, actor_user_id=attempt.cashier_user_id)
            audit_service.log(
                db,
                "payment.refunded",
                actor_user_id=attempt.cashier_user_id,
                entity_type="payment_attempt",
                entity_id=attempt.id,
                after={"order_id": attempt.cashfree_order_id, "refund_id": attempt.refund_id, "cf_refund_id": attempt.cf_refund_id, "refund_arn": r_arn},
            )
            _queue_refund_whatsapp(db, attempt, "SUCCESS", reason=attempt.refund_reason)
            _enqueue_auto_refund_admin_alert_if_applicable(db, attempt, refund_status="SUCCESS")
        elif r_status in ("FAILED", "CANCELLED") and attempt.status == "REFUND_PENDING":
            _restore_patient_on_failed_refund(db, attempt, r_status, actor_user_id=attempt.cashier_user_id)
            _queue_refund_whatsapp(db, attempt, r_status, reason=attempt.refund_reason)
            _enqueue_auto_refund_admin_alert_if_applicable(
                db, attempt, refund_status=r_status, error_detail=f"Cashfree webhook reported refund {r_status}"
            )

    if wh_event:
        wh_event.processing_status = "review_required" if attempt.status == "REQUIRES_REVIEW" else "processed"
        wh_event.processed_at = now
    db.commit()
    _flush_whatsapp_events(db)
    return {"status": wh_event.processing_status if wh_event else "processed", "order_id": order_id, "payment_status": attempt.status}


# ── Existing Patient Dues Collection (Cashfree UPI QR + Cash Settlement) ───────


def _patient_due_draft_id(patient_id: uuid.UUID, current_paid: Decimal) -> str:
    paid_cents = int((_q2(current_paid) * 100).to_integral_value())
    return f"due_{patient_id}_{paid_cents}"


def _compute_patient_balances(patient: Patient) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    total = _q2(patient.total_amount or 0)
    discount = _q2(patient.discount_amount or 0)
    net_payable = max(Decimal("0.00"), _q2(total - discount))
    paid = _q2(patient.amount_paid or 0)
    status_val = getattr(patient.status, "value", patient.status)
    due = Decimal("0.00") if status_val == "cancelled" else max(Decimal("0.00"), _q2(net_payable - paid))
    return total, discount, net_payable, paid, due


def _prepare_patient_due_phase1(
    db: Session,
    patient_id: uuid.UUID,
    payload: PatientDueOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> Dict[str, Any]:
    patient = (
        db.query(Patient)
        .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
        .first()
    )
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    if getattr(patient.status, "value", patient.status) == "cancelled":
        raise HTTPException(status_code=409, detail="Cancelled patients cannot accept due payments.")

    clinic_id = resolve_clinic_id(current_user)
    total, discount, net_payable, paid, due = _compute_patient_balances(patient)
    if due <= Decimal("0.00"):
        raise HTTPException(status_code=409, detail="Patient dues are already paid in full.")

    payable_amt = _q2(payload.amount) if payload.amount is not None else due
    if payable_amt <= Decimal("0.00") or payable_amt > due:
        raise HTTPException(
            status_code=400,
            detail=f"Due collection amount must be between INR 0.01 and remaining due INR {due}.",
        )

    draft_id = _patient_due_draft_id(patient.id, paid)
    _acquire_draft_lock(db, clinic_id, draft_id)

    bill_hash = compute_bill_hash(
        clinic_id=clinic_id,
        registration_draft_id=draft_id,
        test_ids=[patient.id],
        total_amount=net_payable,
        discount_amount=paid,
        payable_amount=payable_amt,
        currency="INR",
    )

    existing_attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == draft_id,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .all()
    )

    primary_success = next(
        (a for a in existing_attempts if a.status == "SUCCESS" and not a.overpayment_flag),
        None,
    )
    if primary_success is not None:
        _apply_due_credit_locked(db, primary_success, actor_user_id=current_user.id, source="due_order_reuse")
        db.commit()
        _flush_whatsapp_events(db)
        return {"action": "return", "response": _to_response(primary_success, reused=True)}

    now = datetime.now(timezone.utc)
    active_attempt = next((a for a in existing_attempts if a.status in ("CREATED", "PENDING")), None)
    if active_attempt is not None:
        is_reserving = active_attempt.payment_session_id == RESERVING_SESSION_SENTINEL
        res_age = (now - (_as_utc(active_attempt.created_at) or now)).total_seconds()
        if is_reserving and res_age < 20:
            db.commit()
            return {"action": "wait", "clinic_id": clinic_id, "draft_id": draft_id}

        needs_reconcile = (
            is_reserving
            or (active_attempt.expires_at and _as_utc(active_attempt.expires_at) <= now)
            or not active_attempt.last_verified_at
            or (now - _as_utc(active_attempt.last_verified_at)).total_seconds() >= 4
        )
        if needs_reconcile:
            db.commit()
            return {
                "action": "reconcile_then_retry",
                "attempt_id": active_attempt.id,
                "status": active_attempt.status,
                "cashfree_order_id": active_attempt.cashfree_order_id,
            }

        if active_attempt.bill_hash == bill_hash and (not active_attempt.expires_at or _as_utc(active_attempt.expires_at) > now):
            db.commit()
            return {"action": "return", "response": _to_response(active_attempt, reused=True)}

        if not payload.force_new_if_amount_changed:
            raise HTTPException(
                status_code=409,
                detail="Pending UPI QR exists for a different due amount. Verify or cancel it first.",
            )
        db.commit()
        return {
            "action": "terminate_then_retry",
            "attempt_id": active_attempt.id,
            "cashfree_order_id": active_attempt.cashfree_order_id,
            "term_key": f"term-due-{active_attempt.id}-{bill_hash[:10]}",
        }

    next_revision = max((a.invoice_revision for a in existing_attempts), default=0) + 1
    order_id = f"AKRD{now.strftime('%y%m%d')}_{uuid.uuid4().hex[:18].upper()}"
    expiry_mins = max(15, int(settings.CASHFREE_ORDER_EXPIRY_MINUTES or 30))
    expires_at = now + timedelta(minutes=expiry_mins)
    expiry_iso = expires_at.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(timespec="seconds")

    from backend.app.core.lab_settings import get_effective_lab_settings
    eff_lab_phone = get_effective_lab_settings().get("lab_phone") or settings.LAB_PHONE
    phone = "".join(c for c in str(patient.mobile or eff_lab_phone or "9999999999") if c.isdigit())[-10:]
    if len(phone) != 10 or phone[0] not in "6789":
        phone = "9999999999"
    customer_id = "cust_" + hashlib.sha256(f"{clinic_id}:due:{patient.id}:{phone}".encode("utf-8")).hexdigest()[:20]

    base_url = (settings.APP_PUBLIC_BASE_URL or "http://localhost:8000").rstrip("/")
    notify_url = (settings.CASHFREE_WEBHOOK_URL or "").strip() or (
        f"{base_url}/api/webhooks/cashfree" if base_url.startswith("https://") else None
    )

    reservation = PaymentAttempt(
        clinic_id=clinic_id,
        registration_draft_id=draft_id,
        invoice_ref=patient.patient_code,
        patient_id=patient.id,
        cashier_user_id=current_user.id,
        provider="cashfree",
        cashfree_order_id=order_id,
        payment_session_id=RESERVING_SESSION_SENTINEL,
        amount=payable_amt,
        currency="INR",
        payment_method="upi_qr",
        status="CREATED",
        gateway_order_status="RESERVING",
        idempotency_key=idempotency_key,
        invoice_revision=next_revision,
        bill_hash=bill_hash,
        registration_payload={
            "flow": "patient_due",
            "patient_code": patient.patient_code,
            "base_amount_paid": str(paid),
            "payable_amount": str(payable_amt),
            "due_applied": False,
        },
        expires_at=expires_at,
        last_verified_at=now,
    )
    won, res_or_id = _commit_and_reuse_attempt(db, clinic_id, draft_id, reservation, current_user)
    if not won:
        if res_or_id == "__WAIT__":
            return {"action": "wait", "clinic_id": clinic_id, "draft_id": draft_id}
        return {"action": "return", "response": res_or_id}

    return {
        "action": "create_gateway",
        "attempt_id": res_or_id,
        "order_id": order_id,
        "amount": float(payable_amt),
        "customer_id": customer_id,
        "customer_phone": phone,
        "notify_url": notify_url,
        "expiry_iso": expiry_iso,
        "gw_idem_key": f"due-ord-{bill_hash[:28]}-r{next_revision}",
        "audit_after": {
            "patient_id": str(patient.id),
            "patient_code": patient.patient_code,
            "amount": str(payable_amt),
            "revision": next_revision,
        },
    }


def create_or_reuse_patient_due_order(
    db: Session,
    patient_id: uuid.UUID,
    payload: PatientDueOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> CashfreePaymentResponse:
    """Create or reuse active Cashfree UPI QR order for patient dues without holding DB locks over HTTP."""
    try:
        settings.require_cashfree_config()
    except ValueError as cfg_err:
        raise HTTPException(status_code=503, detail=str(cfg_err))

    for _ in range(4):
        plan = _prepare_patient_due_phase1(db, patient_id, payload, current_user, idempotency_key=idempotency_key)
        act = plan["action"]
        if act == "return":
            return plan["response"]
        if act == "wait":
            waited = _wait_for_reserving_sync(db, plan["clinic_id"], plan["draft_id"], current_user)
            if waited is not None:
                return waited
            continue
        if act == "reconcile_then_retry":
            snap = _fetch_reconcile_snapshot(plan["status"], plan["cashfree_order_id"])
            att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
            if att:
                _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                db.commit()
                _flush_whatsapp_events(db)
                if att.status == "SUCCESS":
                    return _to_response(att, reused=True)
            continue
        if act == "terminate_then_retry":
            snap = _fetch_reconcile_snapshot("PENDING", plan["cashfree_order_id"])
            att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
            if att:
                _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                db.commit()
                if att.status == "SUCCESS":
                    return _to_response(att, reused=True)
                still_active = att.status in ("CREATED", "PENDING")
            else:
                still_active = False
            if still_active:
                try:
                    cashfree_gateway.terminate_order(plan["cashfree_order_id"], idempotency_key=plan["term_key"])
                    _apply_terminate_supersede_locked(db, plan["attempt_id"], True, None, "Superseded due to updated due collection amount")
                except cashfree_gateway.CashfreeGatewayError as term_err:
                    _apply_terminate_supersede_locked(db, plan["attempt_id"], False, term_err.message, "")
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot replace pending UPI order because a gateway transaction is active or unreachable. Please verify status first.",
                    ) from term_err
            continue
        if act == "create_gateway":
            try:
                gw_order = cashfree_gateway.create_order(
                    order_id=plan["order_id"],
                    amount=plan["amount"],
                    currency="INR",
                    customer_id=plan["customer_id"],
                    customer_phone=plan["customer_phone"],
                    return_url=None,
                    notify_url=plan["notify_url"],
                    expiry_iso=plan["expiry_iso"],
                    idempotency_key=plan["gw_idem_key"],
                )
            except cashfree_gateway.CashfreeGatewayError as gw_err:
                _abort_reserved_attempt(db, plan["attempt_id"], gw_err.code, gw_err.message)
                raise HTTPException(status_code=gw_err.status_code, detail=gw_err.message)
            if not gw_order.get("payment_session_id"):
                _abort_reserved_attempt(db, plan["attempt_id"], "MISSING_SESSION_ID", "Payment gateway did not return a payment_session_id")
                raise HTTPException(status_code=502, detail="Payment gateway did not return a payment_session_id")
            return _finalize_reserved_attempt(
                db,
                plan["attempt_id"],
                gw_order,
                actor_user_id=current_user.id,
                audit_event="payment.due_order_created",
                audit_after=plan["audit_after"],
            )
    raise HTTPException(status_code=409, detail="Concurrent payment attempt in progress. Please retry.")


async def acreate_or_reuse_patient_due_order(
    patient_id: uuid.UUID,
    payload: PatientDueOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> CashfreePaymentResponse:
    try:
        settings.require_cashfree_config()
    except ValueError as cfg_err:
        raise HTTPException(status_code=503, detail=str(cfg_err))

    for _ in range(4):
        plan = await run_in_threadpool(
            lambda: _tx_run(lambda db: _prepare_patient_due_phase1(db, patient_id, payload, current_user, idempotency_key=idempotency_key))
        )
        act = plan["action"]
        if act == "return":
            return plan["response"]
        if act == "wait":
            waited = await _await_for_reserving_async(plan["clinic_id"], plan["draft_id"], current_user)
            if waited is not None:
                return waited
            continue
        if act == "reconcile_then_retry":
            snap = await _afetch_reconcile_snapshot(plan["status"], plan["cashfree_order_id"])
            def _apply_rec():
                with SessionLocal() as db:
                    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
                    if not att:
                        return None
                    _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                    db.commit()
                    _flush_whatsapp_events(db)
                    return _to_response(att, reused=True) if att.status == "SUCCESS" else None
            done_resp = await run_in_threadpool(_apply_rec)
            if done_resp is not None:
                return done_resp
            continue
        if act == "terminate_then_retry":
            snap = await _afetch_reconcile_snapshot("PENDING", plan["cashfree_order_id"])
            def _check_term():
                with SessionLocal() as db:
                    att = db.query(PaymentAttempt).filter(PaymentAttempt.id == plan["attempt_id"]).with_for_update().first()
                    if not att:
                        return None, False
                    _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
                    db.commit()
                    if att.status == "SUCCESS":
                        return _to_response(att, reused=True), False
                    return None, att.status in ("CREATED", "PENDING")
            done_resp, still_active = await run_in_threadpool(_check_term)
            if done_resp is not None:
                return done_resp
            if still_active:
                try:
                    await cashfree_gateway.aterminate_order(plan["cashfree_order_id"], idempotency_key=plan["term_key"])
                    await run_in_threadpool(
                        lambda: _tx_run(lambda db: _apply_terminate_supersede_locked(db, plan["attempt_id"], True, None, "Superseded due to updated due collection amount"))
                    )
                except cashfree_gateway.CashfreeGatewayError as term_err:
                    await run_in_threadpool(
                        lambda: _tx_run(lambda db: _apply_terminate_supersede_locked(db, plan["attempt_id"], False, term_err.message, ""))
                    )
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot replace pending UPI order because a gateway transaction is active or unreachable. Please verify status first.",
                    ) from term_err
            continue
        if act == "create_gateway":
            try:
                gw_order = await cashfree_gateway.acreate_order(
                    order_id=plan["order_id"],
                    amount=plan["amount"],
                    currency="INR",
                    customer_id=plan["customer_id"],
                    customer_phone=plan["customer_phone"],
                    return_url=None,
                    notify_url=plan["notify_url"],
                    expiry_iso=plan["expiry_iso"],
                    idempotency_key=plan["gw_idem_key"],
                )
            except cashfree_gateway.CashfreeGatewayError as gw_err:
                await run_in_threadpool(lambda: _tx_run(lambda db: _abort_reserved_attempt(db, plan["attempt_id"], gw_err.code, gw_err.message)))
                raise HTTPException(status_code=gw_err.status_code, detail=gw_err.message)
            if not gw_order.get("payment_session_id"):
                await run_in_threadpool(lambda: _tx_run(lambda db: _abort_reserved_attempt(db, plan["attempt_id"], "MISSING_SESSION_ID", "Payment gateway did not return a payment_session_id")))
                raise HTTPException(status_code=502, detail="Payment gateway did not return a payment_session_id")
            return await run_in_threadpool(
                lambda: _tx_run(
                    lambda db: _finalize_reserved_attempt(
                        db,
                        plan["attempt_id"],
                        gw_order,
                        actor_user_id=current_user.id,
                        audit_event="payment.due_order_created",
                        audit_after=plan["audit_after"],
                    )
                )
            )
    raise HTTPException(status_code=409, detail="Concurrent payment attempt in progress. Please retry.")


def _build_patient_due_response(
    patient: Patient,
    attempts: List[PaymentAttempt],
) -> PatientDueStatusResponse:
    total, discount, net_payable, paid, due = _compute_patient_balances(patient)
    draft_id = _patient_due_draft_id(patient.id, paid)
    current_attempts = [a for a in attempts if a.registration_draft_id == draft_id]
    success_att = next((a for a in attempts if a.status == "SUCCESS" and not a.overpayment_flag), None)
    active_att = next((a for a in current_attempts if a.status in ("CREATED", "PENDING")), None)
    latest_att = attempts[0] if attempts else None

    settled = due <= Decimal("0.00")
    blocks_cash = (not settled) and bool(active_att or next((a for a in current_attempts if a.status == "SUCCESS" and not a.overpayment_flag), None))
    msg = None
    if settled:
        msg = "Patient dues are settled in full."
    elif active_att:
        msg = "An active Cashfree UPI QR payment is pending for this due balance."

    return PatientDueStatusResponse(
        patient_id=patient.id,
        patient_code=patient.patient_code,
        total_amount=total,
        discount_amount=discount,
        net_payable=net_payable,
        amount_paid=paid,
        due_amount=due,
        payment_mode=getattr(patient.payment_mode, "value", patient.payment_mode),
        blocks_cash_payment=blocks_cash,
        settled=settled,
        active_attempt=_to_response(active_att, reused=True) if active_att else None,
        successful_attempt=_to_response(success_att, reused=True) if success_att else None,
        latest_attempt=_to_response(latest_att, reused=True) if latest_att else None,
        message=msg,
    )


def get_patient_due_state(
    db: Session,
    patient_id: uuid.UUID,
    current_user,
    *,
    reconcile: bool = True,
) -> PatientDueStatusResponse:
    patient = (
        db.query(Patient)
        .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
        .first()
    )
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)

    clinic_id = resolve_clinic_id(current_user)
    attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.patient_id == patient.id,
            PaymentAttempt.registration_draft_id.like(f"due_{patient.id}%"),
        )
        .order_by(PaymentAttempt.created_at.desc())
        .all()
    )

    targets = [(a.id, a.status, a.cashfree_order_id) for a in attempts if _should_reconcile_attempt(a)] if (reconcile and settings.cashfree_configured) else []
    snaps = [(aid, _fetch_reconcile_snapshot(st, oid)) for aid, st, oid in targets]
    has_unapplied_success = any(
        a.status == "SUCCESS" and not a.overpayment_flag and dict(a.registration_payload or {}).get("due_applied") is not True
        for a in attempts
    )

    if snaps or has_unapplied_success:
        patient = (
            db.query(Patient)
            .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
            .with_for_update()
            .first()
        )
        attempts = (
            db.query(PaymentAttempt)
            .filter(
                PaymentAttempt.clinic_id == clinic_id,
                PaymentAttempt.patient_id == patient.id,
                PaymentAttempt.registration_draft_id.like(f"due_{patient.id}%"),
            )
            .order_by(PaymentAttempt.created_at.desc())
            .with_for_update()
            .all()
        )
        att_map = {a.id: a for a in attempts}
        for aid, snap in snaps:
            att = att_map.get(aid)
            if att and att.status in ("CREATED", "PENDING", "CANCELLED", "EXPIRED"):
                _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
        for att in attempts:
            if att.status == "SUCCESS" and not att.overpayment_flag:
                meta = dict(att.registration_payload or {})
                if meta.get("due_applied") is not True:
                    _apply_due_credit_locked(db, att, actor_user_id=current_user.id, source="due_status_check")
        db.commit()
        _flush_whatsapp_events(db)
        db.refresh(patient)

    return _build_patient_due_response(patient, attempts)


async def aget_patient_due_state(
    patient_id: uuid.UUID,
    current_user,
    *,
    reconcile: bool = True,
) -> PatientDueStatusResponse:
    clinic_id = resolve_clinic_id(current_user)

    def _read():
        with SessionLocal() as db:
            patient = (
                db.query(Patient)
                .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
                .first()
            )
            if not patient:
                raise HTTPException(status_code=404, detail="Patient not found")
            check_patient_access(current_user, patient)
            attempts = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.patient_id == patient.id,
                    PaymentAttempt.registration_draft_id.like(f"due_{patient.id}%"),
                )
                .order_by(PaymentAttempt.created_at.desc())
                .all()
            )
            targets = [(a.id, a.status, a.cashfree_order_id) for a in attempts if _should_reconcile_attempt(a)] if (reconcile and settings.cashfree_configured) else []
            has_unapplied = any(
                a.status == "SUCCESS" and not a.overpayment_flag and dict(a.registration_payload or {}).get("due_applied") is not True
                for a in attempts
            )
            if not targets and not has_unapplied:
                return _build_patient_due_response(patient, attempts), [], False
            return None, targets, has_unapplied

    quick_resp, targets, has_unapplied = await run_in_threadpool(_read)
    if quick_resp is not None:
        return quick_resp

    snaps = await asyncio.gather(*(_afetch_reconcile_snapshot(st, oid) for _, st, oid in targets)) if targets else []
    paired = [(targets[idx][0], snaps[idx]) for idx in range(len(targets))]

    def _apply():
        with SessionLocal() as db:
            patient = (
                db.query(Patient)
                .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
                .with_for_update()
                .first()
            )
            if not patient:
                raise HTTPException(status_code=404, detail="Patient not found")
            attempts = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.patient_id == patient.id,
                    PaymentAttempt.registration_draft_id.like(f"due_{patient.id}%"),
                )
                .order_by(PaymentAttempt.created_at.desc())
                .with_for_update()
                .all()
            )
            att_map = {a.id: a for a in attempts}
            for aid, snap in paired:
                att = att_map.get(aid)
                if att and att.status in ("CREATED", "PENDING", "CANCELLED", "EXPIRED"):
                    _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=current_user.id)
            for att in attempts:
                if att.status == "SUCCESS" and not att.overpayment_flag:
                    meta = dict(att.registration_payload or {})
                    if meta.get("due_applied") is not True:
                        _apply_due_credit_locked(db, att, actor_user_id=current_user.id, source="due_status_check")
            db.commit()
            _flush_whatsapp_events(db)
            db.refresh(patient)
            return _build_patient_due_response(patient, attempts)

    return await run_in_threadpool(_apply)


def settle_patient_due(
    db: Session,
    patient_id: uuid.UUID,
    payload: PatientDueSettleRequest,
    current_user,
) -> PatientDueSettleResponse:
    """
    Settle remaining patient dues via verified Cashfree UPI QR (webhook/reconciled) or Cash.
    Authorized via check_patient_access(current_user, patient) for both Admin and allowed Staff.
    """
    from backend.app.models.user import RoleEnum

    role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
    if role_val not in (RoleEnum.admin, RoleEnum.staff, "admin", "staff"):
        raise HTTPException(status_code=403, detail="Only authorized staff or administrators can settle patient dues.")

    patient = (
        db.query(Patient)
        .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
        .with_for_update()
        .first()
    )
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    if getattr(patient.status, "value", patient.status) == "cancelled":
        raise HTTPException(status_code=409, detail="Cancelled patients cannot settle dues.")

    clinic_id = resolve_clinic_id(current_user)
    total, discount, net_payable, paid, due = _compute_patient_balances(patient)
    draft_id = _patient_due_draft_id(patient.id, paid)
    _acquire_draft_lock(db, clinic_id, draft_id)

    if payload.payment_mode == "qr":
        attempt = None
        if payload.payment_attempt_id is not None:
            attempt = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.id == payload.payment_attempt_id,
                    PaymentAttempt.clinic_id == clinic_id,
                )
                .with_for_update()
                .first()
            )
            if (
                not attempt
                or attempt.patient_id != patient.id
                or not str(attempt.registration_draft_id or "").startswith(f"due_{patient.id}")
            ):
                raise HTTPException(status_code=404, detail="Matching UPI payment attempt not found for this patient.")
            _authorize_attempt_access(attempt, current_user, db=db)
        else:
            attempt = (
                db.query(PaymentAttempt)
                .filter(
                    PaymentAttempt.clinic_id == clinic_id,
                    PaymentAttempt.patient_id == patient.id,
                    PaymentAttempt.registration_draft_id.like(f"due_{patient.id}%"),
                )
                .order_by(PaymentAttempt.created_at.desc())
                .with_for_update()
                .first()
            )

        if not attempt:
            if due <= Decimal("0.00"):
                return PatientDueSettleResponse(
                    settled=True,
                    already_settled=True,
                    patient_id=patient.id,
                    patient_code=patient.patient_code,
                    total_amount=total,
                    discount_amount=discount,
                    amount_paid=paid,
                    amount_due=due,
                    payment_mode=getattr(patient.payment_mode, "value", patient.payment_mode) or "qr",
                    payment_attempt_id=patient.payment_attempt_id,
                    message="Patient dues are already settled.",
                )
            raise HTTPException(
                status_code=400,
                detail="No Cashfree UPI QR payment session found. Generate QR and complete payment first.",
            )

        if attempt.status in ("CREATED", "PENDING", "REQUIRES_REVIEW") and settings.cashfree_configured:
            _reconcile_locked_attempt(db, attempt, actor_user_id=current_user.id)

        if attempt.status != "SUCCESS" or attempt.overpayment_flag:
            if due <= Decimal("0.00") and patient.payment_attempt_id == attempt.id:
                db.commit()
                return PatientDueSettleResponse(
                    settled=True,
                    already_settled=True,
                    patient_id=patient.id,
                    patient_code=patient.patient_code,
                    total_amount=total,
                    discount_amount=discount,
                    amount_paid=paid,
                    amount_due=due,
                    payment_mode=getattr(patient.payment_mode, "value", patient.payment_mode) or "qr",
                    payment_attempt_id=attempt.id,
                    message="Patient dues already settled via verified UPI payment.",
                )
            db.commit()
            raise HTTPException(
                status_code=409,
                detail="Cashfree has not confirmed UPI payment yet. Please ask the patient to finish paying or verify QR status.",
            )

        was_already_applied = dict(attempt.registration_payload or {}).get("due_applied") is True
        _apply_due_credit_locked(db, attempt, actor_user_id=current_user.id, source="settle_endpoint")
        db.commit()
        _flush_whatsapp_events(db)
        db.refresh(patient)
        total, discount, net_payable, paid, due = _compute_patient_balances(patient)
        if not was_already_applied and due > Decimal("0.00") and dict(attempt.registration_payload or {}).get("due_applied") is not True:
            raise HTTPException(
                status_code=409,
                detail="Verified UPI payment could not be applied to patient dues. Please contact administrator.",
            )
        return PatientDueSettleResponse(
            settled=True,
            already_settled=was_already_applied,
            patient_id=patient.id,
            patient_code=patient.patient_code,
            total_amount=total,
            discount_amount=discount,
            amount_paid=paid,
            amount_due=due,
            payment_mode="qr",
            payment_attempt_id=attempt.id,
            message="Cashfree UPI payment verified and patient dues cleared.",
        )

    # Cash mode settlement
    if due <= Decimal("0.00"):
        return PatientDueSettleResponse(
            settled=True,
            already_settled=True,
            patient_id=patient.id,
            patient_code=patient.patient_code,
            total_amount=total,
            discount_amount=discount,
            amount_paid=paid,
            amount_due=due,
            payment_mode=getattr(patient.payment_mode, "value", patient.payment_mode) or "cash",
            payment_attempt_id=patient.payment_attempt_id,
            message="Patient dues are already paid in full.",
        )

    existing_due_attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == draft_id,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .with_for_update()
        .all()
    )
    for att in existing_due_attempts:
        if att.status in ("CREATED", "PENDING") and settings.cashfree_configured:
            _reconcile_locked_attempt(db, att, actor_user_id=current_user.id)

    paid_upi = next((a for a in existing_due_attempts if a.status == "SUCCESS" and not a.overpayment_flag), None)
    if paid_upi:
        _apply_due_credit_locked(db, paid_upi, actor_user_id=current_user.id, source="cash_guard")
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="UPI_ALREADY_PAID: Cashfree UPI payment has already succeeded for this due balance.",
        )

    active_upi = next((a for a in existing_due_attempts if a.status in ("CREATED", "PENDING")), None)
    if active_upi:
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="ACTIVE_UPI_PENDING: A Cashfree UPI QR session is currently active for this due balance. Verify or cancel the UPI QR before accepting Cash.",
        )

    cash_amt = _q2(payload.amount) if payload.amount is not None else due
    if cash_amt <= Decimal("0.00") or cash_amt > due:
        raise HTTPException(
            status_code=400,
            detail=f"Cash collection amount must be between INR 0.01 and INR {due}.",
        )

    new_paid = _q2(paid + cash_amt)
    new_due = max(Decimal("0.00"), _q2(net_payable - new_paid))
    patient.amount_paid = float(new_paid)
    patient.payment_mode = "cash"

    audit_service.log(
        db,
        "patient.due_settled_cash",
        actor_user_id=current_user.id,
        entity_type="patient",
        entity_id=patient.id,
        before={"amount_paid": str(paid), "amount_due": str(due)},
        after={"amount_paid": str(new_paid), "amount_due": str(new_due), "payment_mode": "cash"},
    )
    db.commit()
    try:
        from backend.app.core import copilot_cache, scale_cache
        if patient.patient_code:
            copilot_cache.invalidate_patient_sync(str(patient.patient_code))
        scale_cache.invalidate_namespace("finance")
        scale_cache.invalidate_namespace("payment_summary")
    except Exception:
        pass

    return PatientDueSettleResponse(
        settled=True,
        already_settled=False,
        patient_id=patient.id,
        patient_code=patient.patient_code,
        total_amount=total,
        discount_amount=discount,
        amount_paid=new_paid,
        amount_due=new_due,
        payment_mode="cash",
        payment_attempt_id=patient.payment_attempt_id,
        message="Cash payment recorded and patient dues cleared.",
    )


def release_patient_without_payment(
    db: Session,
    patient_id: uuid.UUID,
    current_user,
) -> Dict[str, Any]:
    """Audit-log report release/view without clearing remaining dues; auto-credits if UPI actually succeeded."""
    patient = (
        db.query(Patient)
        .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
        .with_for_update()
        .first()
    )
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)

    clinic_id = resolve_clinic_id(current_user)
    _, _, _, paid, due = _compute_patient_balances(patient)
    draft_id = _patient_due_draft_id(patient.id, paid)
    _acquire_draft_lock(db, clinic_id, draft_id)

    active_attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == draft_id,
            PaymentAttempt.status.in_(("CREATED", "PENDING")),
        )
        .with_for_update()
        .all()
    )
    for att in active_attempts:
        if settings.cashfree_configured:
            _reconcile_locked_attempt(db, att, actor_user_id=current_user.id)

    db.refresh(patient)
    _, _, _, paid, due = _compute_patient_balances(patient)
    if due <= Decimal("0.00"):
        db.commit()
        _flush_whatsapp_events(db)
        return {
            "released": True,
            "already_settled": True,
            "due_amount": 0.0,
            "message": "UPI payment was already completed! Dues cleared automatically.",
        }

    audit_service.log(
        db,
        "patient.due_released_without_payment",
        actor_user_id=current_user.id,
        entity_type="patient",
        entity_id=patient.id,
        after={
            "patient_code": patient.patient_code,
            "due_amount": str(due),
        },
    )
    db.commit()
    return {
        "released": True,
        "already_settled": False,
        "due_amount": float(due),
        "message": "Report released without clearing remaining dues.",
    }


# ── Admin Track Payments Dashboard (Cashfree Gateway Ledger) ──────────────────


def _resolve_payment_source(attempt: PaymentAttempt) -> str:
    draft_id = str(attempt.registration_draft_id or "")
    if draft_id.startswith("due_"):
        return "Due Settlement"
    if attempt.patient_id is not None:
        return "Patient Registration"
    return "Unsaved / Failed Draft"


def _to_admin_payment_item(
    attempt: PaymentAttempt,
    patient: Optional[Patient],
    cashier: Optional[User],
) -> AdminPaymentItem:
    meta = dict(attempt.registration_payload or {})
    p_name = (patient.name if patient else None) or meta.get("patient_name") or meta.get("name")
    p_mobile = (patient.mobile if patient else None) or meta.get("mobile") or meta.get("customer_phone")
    p_code = (patient.patient_code if patient else None) or (
        attempt.invoice_ref if attempt.patient_id else None
    )
    return AdminPaymentItem(
        id=attempt.id,
        registration_draft_id=attempt.registration_draft_id,
        invoice_ref=attempt.invoice_ref,
        payment_source=_resolve_payment_source(attempt),
        patient_id=attempt.patient_id,
        patient_code=p_code,
        patient_name=p_name,
        patient_mobile=p_mobile,
        cashier_user_id=attempt.cashier_user_id,
        cashier_name=cashier.name if cashier else None,
        provider=attempt.provider or "cashfree",
        cashfree_env="sandbox" if "sandbox" in (settings.CASHFREE_ENV or "").lower() else "production",
        cashfree_order_id=attempt.cashfree_order_id,
        amount=_q2(attempt.amount),
        currency=attempt.currency or "INR",
        payment_method=attempt.payment_method or "upi_qr",
        status=attempt.status,
        gateway_order_status=attempt.gateway_order_status,
        cf_payment_id=attempt.cf_payment_id,
        bank_reference=attempt.bank_reference,
        overpayment_flag=bool(attempt.overpayment_flag),
        reconciliation_note=attempt.reconciliation_note,
        error_code=attempt.error_code,
        error_message=attempt.error_message,
        refund_id=attempt.refund_id,
        cf_refund_id=attempt.cf_refund_id,
        refund_status=attempt.refund_status,
        refund_amount=_q2(attempt.refund_amount) if attempt.refund_amount is not None else None,
        refund_reason=attempt.refund_reason,
        paid_at=attempt.paid_at,
        expires_at=attempt.expires_at,
        last_verified_at=attempt.last_verified_at,
        created_at=attempt.created_at,
        updated_at=attempt.updated_at,
    )


def _apply_admin_payment_filters(
    query,
    *,
    q: Optional[str] = None,
    status: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
):
    status_norm = (status or "").strip().upper()
    if status_norm and status_norm != "ALL":
        if status_norm in ("REFUND_ALL", "REFUNDS"):
            query = query.filter(PaymentAttempt.status.in_(("REFUND_PENDING", "REFUNDED")))
        elif status_norm == "FAILED_ALL":
            query = query.filter(PaymentAttempt.status.in_(("FAILED", "EXPIRED", "CANCELLED")))
        elif status_norm == "PENDING_ALL":
            query = query.filter(PaymentAttempt.status.in_(("CREATED", "PENDING")))
        elif status_norm == "REVIEW":
            query = query.filter(
                or_(PaymentAttempt.status == "REQUIRES_REVIEW", PaymentAttempt.overpayment_flag.is_(True))
            )
        else:
            query = query.filter(PaymentAttempt.status == status_norm)

    ts_expr = func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at)
    if from_date:
        try:
            d_from = datetime.strptime(from_date.strip(), "%Y-%m-%d").date()
            start_dt = datetime.combine(d_from, time.min, tzinfo=IST).astimezone(timezone.utc)
            query = query.filter(ts_expr >= start_dt)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid from_date format; expected YYYY-MM-DD")

    if to_date:
        try:
            d_to = datetime.strptime(to_date.strip(), "%Y-%m-%d").date()
            end_dt = datetime.combine(d_to, time.max, tzinfo=IST).astimezone(timezone.utc)
            query = query.filter(ts_expr <= end_dt)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid to_date format; expected YYYY-MM-DD")

    search = (q or "").strip()
    if search:
        esc_search = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pat = f"%{esc_search}%"
        query = query.filter(
            or_(
                PaymentAttempt.cashfree_order_id.ilike(pat, escape="\\"),
                PaymentAttempt.cf_payment_id.ilike(pat, escape="\\"),
                PaymentAttempt.bank_reference.ilike(pat, escape="\\"),
                PaymentAttempt.invoice_ref.ilike(pat, escape="\\"),
                PaymentAttempt.registration_draft_id.ilike(pat, escape="\\"),
                PaymentAttempt.refund_id.ilike(pat, escape="\\"),
                PaymentAttempt.cf_refund_id.ilike(pat, escape="\\"),
                Patient.name.ilike(pat, escape="\\"),
                Patient.patient_code.ilike(pat, escape="\\"),
                Patient.mobile.ilike(pat, escape="\\"),
                PaymentAttempt.registration_payload["name"].astext.ilike(pat, escape="\\"),
                PaymentAttempt.registration_payload["mobile"].astext.ilike(pat, escape="\\"),
            )
        )
    return query


def _compute_admin_summary(db: Session, clinic_id: uuid.UUID) -> AdminPaymentSummary:
    from backend.app.core import scale_cache

    def _compute() -> dict:
        now_ist = datetime.now(IST)
        today_start_utc = datetime.combine(now_ist.date(), time.min, tzinfo=IST).astimezone(timezone.utc)

        collected_statuses = ("SUCCESS", "REFUND_PENDING", "REFUNDED")
        row = (
            db.query(
                func.count(PaymentAttempt.id).label("total_tx"),
                func.coalesce(
                    func.sum(
                        case(
                            (PaymentAttempt.status.in_(collected_statuses), PaymentAttempt.amount),
                            else_=0,
                        )
                    ),
                    0,
                ).label("gross_collected"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                (PaymentAttempt.status.in_(collected_statuses))
                                & (func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at) >= today_start_utc),
                                PaymentAttempt.amount,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("today_collected"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                PaymentAttempt.status.in_(("REFUND_PENDING", "REFUNDED")),
                                func.coalesce(PaymentAttempt.refund_amount, PaymentAttempt.amount),
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("refunded_total"),
                func.coalesce(func.sum(case((PaymentAttempt.status == "SUCCESS", 1), else_=0)), 0).label("success_count"),
                func.coalesce(
                    func.sum(case((PaymentAttempt.status.in_(("CREATED", "PENDING")), 1), else_=0)), 0
                ).label("pending_count"),
                func.coalesce(
                    func.sum(case((PaymentAttempt.status.in_(("FAILED", "EXPIRED", "CANCELLED")), 1), else_=0)), 0
                ).label("failed_count"),
                func.coalesce(
                    func.sum(case((PaymentAttempt.status == "REFUND_PENDING", 1), else_=0)), 0
                ).label("refund_pending_count"),
                func.coalesce(
                    func.sum(case((PaymentAttempt.status == "REFUNDED", 1), else_=0)), 0
                ).label("refunded_count"),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                (PaymentAttempt.status == "REQUIRES_REVIEW") | (PaymentAttempt.overpayment_flag.is_(True)),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("review_count"),
            )
            .filter(PaymentAttempt.clinic_id == clinic_id)
            .one()
        )

        gross_collected = _q2(row.gross_collected)
        refunded_total = _q2(row.refunded_total)
        net_collected = max(Decimal("0.00"), _q2(gross_collected - refunded_total))
        env_label = "sandbox" if "sandbox" in (settings.CASHFREE_ENV or "").lower() else "production"
        return {
            "cashfree_configured": bool(settings.cashfree_configured),
            "cashfree_env": env_label,
            "total_collected": str(gross_collected),
            "today_collected": str(_q2(row.today_collected)),
            "refunded_total": str(refunded_total),
            "net_collected": str(net_collected),
            "total_transactions": int(row.total_tx or 0),
            "success_count": int(row.success_count or 0),
            "pending_count": int(row.pending_count or 0),
            "failed_count": int(row.failed_count or 0),
            "refund_pending_count": int(row.refund_pending_count or 0),
            "refunded_count": int(row.refunded_count or 0),
            "review_count": int(row.review_count or 0),
        }

    data = scale_cache.get_or_compute(
        "payment_summary",
        f"clinic:{clinic_id}",
        _compute,
        redis_ttl=15,
        l1_ttl=2.0,
        distributed_singleflight=True,
    )
    return AdminPaymentSummary(**data)


def list_admin_payments(
    db: Session,
    current_admin,
    *,
    page: int = 1,
    page_size: int = 20,
    q: Optional[str] = None,
    status: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> AdminPaymentListResponse:
    clinic_id = resolve_clinic_id(current_admin)
    base_q = (
        db.query(PaymentAttempt, Patient, User)
        .outerjoin(Patient, PaymentAttempt.patient_id == Patient.id)
        .outerjoin(User, PaymentAttempt.cashier_user_id == User.id)
        .filter(PaymentAttempt.clinic_id == clinic_id)
    )
    filtered_q = _apply_admin_payment_filters(
        base_q, q=q, status=status, from_date=from_date, to_date=to_date
    )

    if (q or "").strip():
        total = filtered_q.count()
    else:
        # Fast scalar count without outer joins when no text search is active
        count_q = _apply_admin_payment_filters(
            db.query(func.count()).select_from(PaymentAttempt).filter(PaymentAttempt.clinic_id == clinic_id),
            q=None, status=status, from_date=from_date, to_date=to_date,
        )
        total = int(count_q.scalar() or 0)
    offset = max(0, (page - 1) * page_size)
    rows = (
        filtered_q.order_by(
            func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at).desc(),
            PaymentAttempt.created_at.desc(),
        )
        .offset(offset)
        .limit(page_size)
        .all()
    )
    items = [_to_admin_payment_item(att, pat, usr) for att, pat, usr in rows]
    summary = _compute_admin_summary(db, clinic_id)
    return AdminPaymentListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        summary=summary,
    )


def sync_pending_admin_payments(
    db: Session,
    current_admin,
    *,
    limit: int = 15,
) -> AdminPaymentBulkSyncResponse:
    if not settings.cashfree_configured:
        return AdminPaymentBulkSyncResponse(
            checked=0,
            updated=0,
            message="Cashfree gateway is not configured.",
        )

    clinic_id = resolve_clinic_id(current_admin)
    recent_terminal_cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    active_rows = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.status.in_(("CREATED", "PENDING", "REFUND_PENDING", "REQUIRES_REVIEW")),
        )
        .order_by(PaymentAttempt.created_at.desc())
        .limit(max(1, min(limit, 30)))
        .with_for_update()
        .all()
    )
    terminal_rows = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.status.in_(("CANCELLED", "EXPIRED")),
            PaymentAttempt.cf_payment_id.is_(None),
            PaymentAttempt.created_at >= recent_terminal_cutoff,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .limit(10)
        .with_for_update()
        .all()
    )
    pending_rows = active_rows + terminal_rows
    updated = 0
    for att in pending_rows:
        before_status = att.status
        before_ref_status = att.refund_status
        _reconcile_locked_attempt(db, att, actor_user_id=current_admin.id)
        if att.status != before_status or att.refund_status != before_ref_status:
            updated += 1

    db.commit()
    if updated > 0:
        try:
            from backend.app.core import scale_cache
            scale_cache.invalidate_namespace("payment_summary")
            scale_cache.invalidate_namespace("finance")
        except Exception:
            pass
    _flush_whatsapp_events(db)
    return AdminPaymentBulkSyncResponse(
        checked=len(pending_rows),
        updated=updated,
        message=f"Synced {len(pending_rows)} Cashfree record(s); {updated} updated.",
    )


def reconcile_stale_patient_payments_batch(limit: int = 100) -> tuple[int, bool]:
    """
    Out-of-transaction reconciler batch for autonomous background sync.
    Uses partial index scan, bounded parallel Cashfree HTTP outside DB locks, and canonical
    lock order (Patient -> Draft -> PaymentAttempt with skip_locked) to prevent deadlocks
    under 50M rows + 500 concurrent refunds.
    """
    if not settings.cashfree_configured:
        return 0, False

    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(seconds=20)
    with SessionLocal() as db:
        initiating_cutoff = now - timedelta(seconds=30)
        refund_targets = (
            db.query(
                PaymentAttempt.id,
                PaymentAttempt.status,
                PaymentAttempt.cashfree_order_id,
                PaymentAttempt.patient_id,
                PaymentAttempt.clinic_id,
                PaymentAttempt.registration_draft_id,
            )
            .filter(
                PaymentAttempt.status == "REFUND_PENDING",
                PaymentAttempt.cashfree_order_id.isnot(None),
                or_(
                    PaymentAttempt.refund_status != "INITIATING",
                    PaymentAttempt.refund_status.is_(None),
                    func.coalesce(PaymentAttempt.updated_at, PaymentAttempt.created_at) <= initiating_cutoff,
                ),
            )
            .order_by(func.coalesce(PaymentAttempt.last_verified_at, PaymentAttempt.created_at).asc())
            .limit(max(1, min(limit, 100)))
            .all()
        )
        order_targets = (
            db.query(
                PaymentAttempt.id,
                PaymentAttempt.status,
                PaymentAttempt.cashfree_order_id,
                PaymentAttempt.patient_id,
                PaymentAttempt.clinic_id,
                PaymentAttempt.registration_draft_id,
            )
            .filter(
                PaymentAttempt.status.in_(("CREATED", "PENDING")),
                PaymentAttempt.created_at <= stale_cutoff,
                or_(
                    PaymentAttempt.last_verified_at.is_(None),
                    PaymentAttempt.last_verified_at <= stale_cutoff,
                ),
            )
            .order_by(PaymentAttempt.created_at.asc())
            .limit(20)
            .all()
        )
        recent_cancel_cutoff = now - timedelta(hours=24)
        cancel_verify_cutoff = now - timedelta(seconds=60)
        late_cancel_targets = (
            db.query(
                PaymentAttempt.id,
                PaymentAttempt.status,
                PaymentAttempt.cashfree_order_id,
                PaymentAttempt.patient_id,
                PaymentAttempt.clinic_id,
                PaymentAttempt.registration_draft_id,
            )
            .filter(
                PaymentAttempt.status.in_(("CANCELLED", "EXPIRED")),
                PaymentAttempt.cf_payment_id.is_(None),
                PaymentAttempt.created_at >= recent_cancel_cutoff,
                or_(
                    PaymentAttempt.last_verified_at.is_(None),
                    PaymentAttempt.last_verified_at <= cancel_verify_cutoff,
                ),
            )
            .order_by(func.coalesce(PaymentAttempt.last_verified_at, PaymentAttempt.created_at).asc())
            .limit(10)
            .all()
        )

    candidates = list(refund_targets) + list(order_targets) + list(late_cancel_targets)
    if not candidates:
        return 0, False

    # Phase 2: Bounded parallel Cashfree HTTP calls outside ANY DB transaction/lock
    if len(candidates) <= 1:
        snapshots = [(c[0], c[3], c[4], c[5], _fetch_reconcile_snapshot(c[1], c[2])) for c in candidates]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(candidates))) as pool:
            futs = [
                (c[0], c[3], c[4], c[5], pool.submit(_fetch_reconcile_snapshot, c[1], c[2]))
                for c in candidates
            ]
            snapshots = [(aid, pid, cid, did, fut.result()) for aid, pid, cid, did, fut in futs]

    # Phase 3: Canonical lock order (Patient -> Draft -> PaymentAttempt) with skip_locked=True
    updated = 0
    remaining_refund_pending = False
    wa_events: List[tuple] = []
    with SessionLocal() as db:
        for aid, pid, cid, did, snap in snapshots:
            if snap.get("kind") in ("skip", "deferred"):
                continue
            if pid:
                pat_locked = (
                    db.query(Patient)
                    .filter(Patient.id == pid)
                    .with_for_update(skip_locked=True)
                    .first()
                )
                if pat_locked is None:
                    # Busy under another worker; defer cleanly to next tick without deadlock
                    continue
            _acquire_draft_lock(db, cid, did)
            att = (
                db.query(PaymentAttempt)
                .filter(PaymentAttempt.id == aid)
                .with_for_update(skip_locked=True)
                .first()
            )
            if not att:
                continue
            before = (att.status, att.refund_status)
            _apply_reconcile_snapshot_locked(db, att, snap, actor_user_id=att.cashier_user_id)
            if (att.status, att.refund_status) != before:
                updated += 1
            if att.status == "REFUND_PENDING":
                remaining_refund_pending = True
        db.commit()
        wake_jobs = bool(db.info.pop("_wake_jobs_worker", False))
        wa_events = list(db.info.pop("_pending_whatsapp_events", None) or [])

    if wake_jobs:
        try:
            from backend.app.services.background_jobs import notify_jobs_worker
            notify_jobs_worker()
        except Exception:
            pass
    if wa_events:
        _WHATSAPP_EXECUTOR.submit(_dispatch_whatsapp_events_list, wa_events)
    return updated, (remaining_refund_pending or bool(refund_targets))


def get_live_payment_updates_by_ids(
    db: Session,
    current_admin,
    payment_ids: List[uuid.UUID],
) -> List[AdminPaymentItem]:
    """O(k) primary-key lookup for specific pending payment/refund IDs (never scans full table)."""
    if not payment_ids:
        return []
    clinic_id = resolve_clinic_id(current_admin)
    rows = (
        db.query(PaymentAttempt, Patient, User)
        .outerjoin(Patient, PaymentAttempt.patient_id == Patient.id)
        .outerjoin(User, PaymentAttempt.cashier_user_id == User.id)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.id.in_(payment_ids[:25]),
        )
        .all()
    )
    return [_to_admin_payment_item(att, pat, usr) for att, pat, usr in rows]


def export_admin_payments_csv(
    db: Session,
    current_admin,
    *,
    q: Optional[str] = None,
    status: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> str:
    import csv
    import io

    clinic_id = resolve_clinic_id(current_admin)
    base_q = (
        db.query(PaymentAttempt, Patient, User)
        .outerjoin(Patient, PaymentAttempt.patient_id == Patient.id)
        .outerjoin(User, PaymentAttempt.cashier_user_id == User.id)
        .filter(PaymentAttempt.clinic_id == clinic_id)
    )
    filtered_q = _apply_admin_payment_filters(
        base_q, q=q, status=status, from_date=from_date, to_date=to_date
    )
    rows = (
        filtered_q.order_by(
            func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at).desc(),
            PaymentAttempt.created_at.desc(),
        )
        .limit(2000)
        .all()
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Date (IST)",
        "Patient Name",
        "Patient Code",
        "Mobile",
        "Source",
        "Amount (INR)",
        "Status",
        "Cashfree Txn ID",
        "Order Ref",
        "Bank / UTR Ref",
        "Refund ID",
        "Refund Amount (INR)",
        "Refund Status",
        "Refund Reason",
        "Cashier",
    ])

    from backend.app.core.security import sanitize_csv_cell as _safe_csv

    for att, pat, usr in rows:
        item = _to_admin_payment_item(att, pat, usr)
        ts = item.paid_at or item.created_at
        ts_str = ts.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S") if ts and ts.tzinfo else (ts.strftime("%Y-%m-%d %H:%M:%S") if ts else "")
        writer.writerow([
            _safe_csv(ts_str),
            _safe_csv(item.patient_name or ""),
            _safe_csv(item.patient_code or ""),
            _safe_csv(item.patient_mobile or ""),
            _safe_csv(item.payment_source),
            f"{item.amount:.2f}",
            _safe_csv(item.status),
            _safe_csv(item.cf_payment_id or ""),
            _safe_csv(item.cashfree_order_id),
            _safe_csv(item.bank_reference or ""),
            _safe_csv(item.refund_id or ""),
            f"{item.refund_amount:.2f}" if item.refund_amount is not None else "",
            _safe_csv(item.refund_status or ""),
            _safe_csv(item.refund_reason or ""),
            _safe_csv(item.cashier_name or ""),
        ])
    return buf.getvalue()


# ── 36-Hour Orphan Patient Payment Auto-Refund Engine ─────────────────────────


def _link_if_patient_already_exists_locked(
    db: Session,
    attempt: PaymentAttempt,
) -> Optional[str]:
    """
    Defense-in-depth before initiating a 36h orphan refund:
    Return 'linked' (and repair PaymentAttempt.patient_id), 'syncing', or None.
    """
    from backend.app.models.cached_patient_registration import CachedPatientRegistration

    now = datetime.now(timezone.utc)
    existing_pat = (
        db.query(Patient)
        .filter(Patient.payment_attempt_id == attempt.id, Patient.deleted_at.is_(None))
        .first()
    )
    if existing_pat:
        attempt.patient_id = existing_pat.id
        if existing_pat.patient_code:
            attempt.invoice_ref = existing_pat.patient_code
        attempt.reconciliation_note = "Linked to existing registered patient; skipped 36h auto-refund."
        return "linked"

    att_str = str(attempt.id)
    draft_str = (attempt.registration_draft_id or "").strip()
    _cached_cutoff = datetime.now(timezone.utc) - timedelta(days=30)
    _match_clauses = [
        CachedPatientRegistration.idempotency_key == f"paid-unsaved-{att_str}",
        CachedPatientRegistration.created_at >= _cached_cutoff,
    ]
    if draft_str:
        _match_clauses.append(CachedPatientRegistration.temp_ref_id == draft_str)
    cached_rows = (
        db.query(CachedPatientRegistration)
        .filter(
            CachedPatientRegistration.status.in_(("SUCCESS", "SYNCING")),
            or_(*_match_clauses),
        )
        .order_by(CachedPatientRegistration.created_at.desc())
        .limit(500)
        .all()
    )
    for rec in cached_rows:
        pdata = dict(rec.patient_data or {})
        rec_att = str(pdata.get("payment_attempt_id") or "").strip()
        rec_draft = str(pdata.get("registration_draft_id") or "").strip()
        matches = (
            rec_att == att_str
            or rec.idempotency_key == f"paid-unsaved-{att_str}"
            or (draft_str and rec_draft == draft_str)
        )
        if not matches:
            continue
        if rec.status == "SUCCESS" and rec.permanent_patient_id:
            pat = (
                db.query(Patient)
                .filter(Patient.id == rec.permanent_patient_id, Patient.deleted_at.is_(None))
                .first()
            )
            if pat:
                attempt.patient_id = pat.id
                if pat.patient_code:
                    attempt.invoice_ref = pat.patient_code
                attempt.reconciliation_note = "Linked via completed cached registration; skipped 36h auto-refund."
                return "linked"
        elif rec.status == "SYNCING":
            last_try = _as_utc(rec.last_attempt_at or rec.updated_at or rec.created_at)
            if last_try and (now - last_try) < timedelta(seconds=120):
                return "syncing"
    return None


def _claim_orphan_auto_refund_phase1(
    db: Session,
    attempt_id: uuid.UUID,
    *,
    hours: int,
) -> Dict[str, Any]:
    """
    Phase 1: Acquire canonical Draft -> PaymentAttempt lock, verify no patient is linked,
    and atomically claim REFUND_PENDING before issuing any Cashfree HTTP call.
    """
    peek = db.query(PaymentAttempt.clinic_id, PaymentAttempt.registration_draft_id).filter(
        PaymentAttempt.id == attempt_id
    ).first()
    if not peek:
        return {"action": "skip"}

    if peek.registration_draft_id:
        _acquire_draft_lock(db, peek.clinic_id, peek.registration_draft_id)

    attempt = (
        db.query(PaymentAttempt)
        .filter(PaymentAttempt.id == attempt_id)
        .with_for_update(skip_locked=True)
        .first()
    )
    if not attempt:
        return {"action": "skip"}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(1, int(hours)))
    paid_ref_time = _as_utc(attempt.paid_at or attempt.created_at)
    if (
        attempt.status != "SUCCESS"
        or attempt.patient_id is not None
        or str(attempt.registration_draft_id or "").startswith("due_")
        or bool(attempt.refund_id)
        or bool(attempt.cf_refund_id)
        or str(attempt.refund_status or "").upper() in ("INITIATING", "PENDING", "ONHOLD", "SUCCESS")
        or _q2(attempt.amount) <= Decimal("0.00")
        or not paid_ref_time
        or paid_ref_time > cutoff
    ):
        return {"action": "skip"}

    link_state = _link_if_patient_already_exists_locked(db, attempt)
    if link_state == "linked":
        db.commit()
        return {"action": "skip"}
    if link_state == "syncing":
        return {"action": "skip"}

    from backend.app.models.cached_patient_registration import CachedPatientRegistration

    reg_meta = dict(attempt.registration_payload or {})
    prev_failures = int(reg_meta.get("auto_refund_attempts") or 0)
    if prev_failures >= 5:
        transition_payment_status(attempt, "REQUIRES_REVIEW")
        attempt.reconciliation_note = (
            f"36h auto-refund halted after {prev_failures} gateway failures; manual admin review required."
        )
        audit_service.log(
            db,
            "payment.auto_refund_36h_halted",
            actor_user_id=attempt.cashier_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={"order_id": attempt.cashfree_order_id, "attempts": prev_failures},
        )
        db.commit()
        return {"action": "requires_review"}

    att_str = str(attempt.id)
    draft_str = (attempt.registration_draft_id or "").strip()
    if not reg_meta.get("mobile") or not reg_meta.get("patient_name"):
        _cached_cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        _match_clauses = [
            CachedPatientRegistration.idempotency_key == f"paid-unsaved-{att_str}",
            CachedPatientRegistration.created_at >= _cached_cutoff,
        ]
        if draft_str:
            _match_clauses.append(CachedPatientRegistration.temp_ref_id == draft_str)
        cached_rows = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.status.in_(("FAILED", "PENDING", "SYNCING", "REFUNDED")),
                or_(*_match_clauses),
            )
            .order_by(CachedPatientRegistration.created_at.desc())
            .limit(500)
            .all()
        )
        for rec in cached_rows:
            pdata = dict(rec.patient_data or {})
            rec_att = str(pdata.get("payment_attempt_id") or "").strip()
            rec_draft = str(pdata.get("registration_draft_id") or "").strip()
            if (
                rec_att == att_str
                or rec.idempotency_key == f"paid-unsaved-{att_str}"
                or (draft_str and rec_draft == draft_str)
            ):
                if not reg_meta.get("mobile") and pdata.get("mobile"):
                    reg_meta["mobile"] = pdata.get("mobile")
                if not reg_meta.get("patient_name") and pdata.get("name"):
                    reg_meta["patient_name"] = pdata.get("name")
                if not reg_meta.get("email") and pdata.get("email"):
                    reg_meta["email"] = pdata.get("email")

    next_try = int(reg_meta.get("auto_refund_attempts") or 0) + 1
    refund_id = f"AREF_{attempt.id.hex[:20].upper()}_{next_try}"
    idem_key = f"auto-refund-36h-{refund_id}"
    refund_amt = _q2(attempt.amount)
    refund_reason = f"Automatic refund: no patient registered within {hours}h of UPI payment"

    reg_meta["is_auto_refund_36h"] = True
    attempt.registration_payload = reg_meta
    transition_payment_status(attempt, "REFUND_PENDING")
    attempt.refund_id = refund_id
    attempt.refund_amount = refund_amt
    attempt.refund_reason = refund_reason[:255]
    attempt.refund_status = "INITIATING"
    attempt.reconciliation_note = f"36h orphan auto-refund initiated at {now.isoformat()}"
    oid = attempt.cashfree_order_id
    needs_contact_lookup = not bool(reg_meta.get("mobile") or reg_meta.get("customer_phone"))
    db.commit()
    return {
        "action": "claim",
        "order_id": oid,
        "refund_id": refund_id,
        "refund_amt": refund_amt,
        "refund_reason": refund_reason,
        "idem_key": idem_key,
        "needs_contact_lookup": needs_contact_lookup,
    }


def _merge_contact_into_meta(reg_meta: Dict[str, Any], extra_contact: Optional[Dict[str, str]]) -> Dict[str, Any]:
    if not extra_contact:
        return reg_meta
    if not reg_meta.get("mobile") and extra_contact.get("mobile"):
        reg_meta["mobile"] = extra_contact["mobile"]
    if not reg_meta.get("patient_name") and extra_contact.get("patient_name"):
        reg_meta["patient_name"] = extra_contact["patient_name"]
    if not reg_meta.get("email") and extra_contact.get("email"):
        reg_meta["email"] = extra_contact["email"]
    return reg_meta


def _rollback_orphan_auto_refund_claim(
    db: Session,
    attempt_id: uuid.UUID,
    err_msg: str,
    *,
    extra_contact: Optional[Dict[str, str]] = None,
) -> str:
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == attempt_id).with_for_update().first()
    if not attempt or attempt.status != "REFUND_PENDING" or attempt.refund_status != "INITIATING":
        return "noop"

    err_txt = str(err_msg or "Gateway refund rejected")
    reg_meta = _merge_contact_into_meta(dict(attempt.registration_payload or {}), extra_contact)
    reg_meta["is_auto_refund_36h"] = True
    attempts = int(reg_meta.get("auto_refund_attempts") or 0) + 1
    reg_meta["auto_refund_attempts"] = attempts
    reg_meta["last_auto_refund_error"] = err_txt[:240]
    attempt.registration_payload = reg_meta
    attempt.refund_id = None
    attempt.refund_status = "FAILED"
    attempt.reconciliation_note = f"36h auto-refund error (attempt {attempts}/5): {err_txt[:180]}"

    if attempts >= 5:
        transition_payment_status(attempt, "REQUIRES_REVIEW")
        result_state = "requires_review"
        alert_status = "REQUIRES_REVIEW"
    else:
        transition_payment_status(attempt, "SUCCESS")
        result_state = "failed"
        alert_status = "FAILED"

    _queue_refund_whatsapp(db, attempt, "FAILED", reason=attempt.refund_reason)
    _enqueue_auto_refund_admin_alert_if_applicable(
        db,
        attempt,
        refund_status=alert_status,
        error_detail=err_txt[:240],
    )
    db.commit()
    _flush_whatsapp_events(db)
    return result_state


def _finalize_orphan_auto_refund_phase3(
    db: Session,
    attempt_id: uuid.UUID,
    gw_ref: Dict[str, Any],
    refund_reason: str,
    hours: int,
    *,
    extra_contact: Optional[Dict[str, str]] = None,
) -> str:
    from backend.app.models.cached_patient_registration import CachedPatientRegistration

    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == attempt_id).with_for_update().first()
    if not attempt:
        return "skipped"

    gw_refund_id = str(gw_ref.get("refund_id") or "").strip()
    if gw_refund_id and not attempt.refund_id:
        attempt.refund_id = gw_refund_id[:100]
    attempt.cf_refund_id = str(gw_ref.get("cf_refund_id") or attempt.cf_refund_id or "") or None
    gw_ref_status = str(gw_ref.get("refund_status") or "PENDING").upper()
    attempt.refund_status = gw_ref_status
    r_arn = str(gw_ref.get("refund_arn") or gw_ref.get("bank_reference") or "").strip() or None
    if r_arn and not attempt.bank_reference:
        attempt.bank_reference = r_arn[:64]

    final_state = "initiated"
    if gw_ref_status == "SUCCESS" and attempt.status in ("SUCCESS", "REFUND_PENDING"):
        transition_payment_status(attempt, "REFUNDED")
        final_state = "refunded"
    elif gw_ref_status in ("FAILED", "CANCELLED") and attempt.status == "REFUND_PENDING":
        transition_payment_status(attempt, "SUCCESS")
        attempt.refund_status = gw_ref_status
        attempt.refund_id = None
        final_state = "failed"

    now = datetime.now(timezone.utc)
    reg_meta = _merge_contact_into_meta(dict(attempt.registration_payload or {}), extra_contact)
    reg_meta["is_auto_refund_36h"] = True
    is_overpayment_refund = str(reg_meta.get("auto_refund_kind") or "") == "overpayment" or bool(attempt.overpayment_flag)
    if final_state in ("initiated", "refunded") and not is_overpayment_refund:
        att_str = str(attempt.id)
        draft_str = (attempt.registration_draft_id or "").strip()
        _cached_cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        _match_clauses = [
            CachedPatientRegistration.idempotency_key == f"paid-unsaved-{att_str}",
            CachedPatientRegistration.created_at >= _cached_cutoff,
        ]
        if draft_str:
            _match_clauses.append(CachedPatientRegistration.temp_ref_id == draft_str)
        cached_candidates = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.status.in_(("FAILED", "PENDING")),
                or_(*_match_clauses),
            )
            .order_by(CachedPatientRegistration.created_at.desc())
            .limit(500)
            .all()
        )
        for rec in cached_candidates:
            pdata = dict(rec.patient_data or {})
            rec_att = str(pdata.get("payment_attempt_id") or "").strip()
            rec_draft = str(pdata.get("registration_draft_id") or "").strip()
            if (
                rec_att == att_str
                or rec.idempotency_key == f"paid-unsaved-{att_str}"
                or (draft_str and rec_draft == draft_str)
            ):
                if not reg_meta.get("mobile") and pdata.get("mobile"):
                    reg_meta["mobile"] = pdata.get("mobile")
                if not reg_meta.get("patient_name") and pdata.get("name"):
                    reg_meta["patient_name"] = pdata.get("name")
                if not reg_meta.get("email") and pdata.get("email"):
                    reg_meta["email"] = pdata.get("email")
                rec.status = "REFUNDED"
                rec.failure_reason = f"Auto-refunded after {hours}h (no patient registered). Ref: {attempt.refund_id}"
                rec.synced_at = now
    if final_state in ("initiated", "refunded") and attempt.status == "REFUNDED" and attempt.patient_id and is_overpayment_refund:
        _sync_patient_on_refund(db, attempt, actor_user_id=attempt.cashier_user_id)
    attempt.registration_payload = reg_meta

    audit_service.log(
        db,
        "payment.auto_refund_36h_initiated",
        actor_user_id=attempt.cashier_user_id,
        entity_type="payment_attempt",
        entity_id=attempt.id,
        after={
            "order_id": attempt.cashfree_order_id,
            "cf_payment_id": attempt.cf_payment_id,
            "refund_id": attempt.refund_id,
            "cf_refund_id": attempt.cf_refund_id,
            "refund_amount": str(attempt.refund_amount or attempt.amount),
            "refund_status": attempt.refund_status,
            "hours_threshold": hours,
            "reason": refund_reason,
        },
    )
    _queue_refund_whatsapp(db, attempt, attempt.refund_status or "PENDING", reason=refund_reason)
    if gw_ref_status in ("SUCCESS", "PENDING", "ONHOLD", "INITIATED", "FAILED", "CANCELLED"):
        _enqueue_auto_refund_admin_alert_if_applicable(
            db,
            attempt,
            refund_status=gw_ref_status,
            error_detail=(f"Cashfree returned refund {gw_ref_status}" if gw_ref_status in ("FAILED", "CANCELLED") else None),
        )
    db.commit()
    _flush_whatsapp_events(db)
    return final_state


def _fetch_gateway_customer_contact(order_id: str) -> Optional[Dict[str, str]]:
    """Best-effort outside-lock lookup of real customer mobile/name/email from Cashfree order."""
    try:
        order = cashfree_gateway.get_order(order_id) or {}
    except Exception:
        return None
    cust = order.get("customer_details") or {}
    if not isinstance(cust, dict):
        return None
    from backend.app.core.lab_settings import get_effective_lab_settings
    eff_lab_phone = get_effective_lab_settings().get("lab_phone") or getattr(settings, "LAB_PHONE", "")
    lab_digits = "".join(c for c in str(eff_lab_phone or "") if c.isdigit())[-10:]
    raw_phone = "".join(c for c in str(cust.get("customer_phone") or "") if c.isdigit())[-10:]
    mobile = ""
    if len(raw_phone) == 10 and raw_phone[0] in "6789" and raw_phone not in ("9999999999", lab_digits):
        mobile = raw_phone
    name = str(cust.get("customer_name") or "").strip()[:120]
    email = str(cust.get("customer_email") or "").strip()
    if "@" not in email:
        email = ""
    if not mobile and not name and not email:
        return None
    return {"mobile": mobile, "patient_name": name, "email": email}


def _execute_auto_refund_36h(
    attempt_id: uuid.UUID,
    claim_fn,
    *,
    hours: Optional[int] = None,
    log_label: str = "36h auto-refund",
) -> str:
    """Shared 3-phase lock-free Cashfree refund execution for 36h orphan and verified overpayment refunds."""
    eff_hours = max(1, int(hours if hours is not None else getattr(settings, "ORPHAN_PAYMENT_AUTO_REFUND_HOURS", 36) or 36))
    claim = _tx_run(lambda db: claim_fn(db, attempt_id, hours=eff_hours))
    if claim.get("action") == "requires_review":
        return "requires_review"
    if claim.get("action") != "claim":
        return "skipped"

    extra_contact: Optional[Dict[str, str]] = None
    if claim.get("needs_contact_lookup"):
        extra_contact = _fetch_gateway_customer_contact(claim["order_id"])

    gw_ref: Optional[Dict[str, Any]] = None
    try:
        # Pre-check Cashfree to avoid duplicate refunds if a dashboard/prior refund already exists
        existing_refunds = cashfree_gateway.get_refunds(claim["order_id"]) or []
        gw_ref = next(
            (
                r for r in existing_refunds
                if r.get("refund_id") == claim["refund_id"]
                or str(r.get("refund_status") or "").upper() in ("SUCCESS", "PENDING", "ONHOLD")
            ),
            None,
        )
    except cashfree_gateway.CashfreeGatewayError as pre_exc:
        logger.warning(
            "Pre-refund Cashfree lookup failed for order %s (continuing with idempotency key): %s",
            claim["order_id"],
            pre_exc.message,
        )

    if gw_ref is None:
        try:
            gw_ref = cashfree_gateway.create_refund(
                order_id=claim["order_id"],
                refund_id=claim["refund_id"],
                refund_amount=float(claim["refund_amt"]),
                refund_note=claim["refund_reason"],
                idempotency_key=claim["idem_key"],
            )
        except cashfree_gateway.CashfreeGatewayError as exc:
            logger.warning(
                "%s gateway call failed for order %s (retryable=%s): %s",
                log_label,
                claim["order_id"],
                exc.retryable,
                exc.message,
            )
            if not exc.retryable:
                return _tx_run(
                    lambda db: _rollback_orphan_auto_refund_claim(
                        db, attempt_id, exc.message, extra_contact=extra_contact
                    )
                )
            # Retryable error: keep REFUND_PENDING/INITIATING briefly so reconciler verifies Cashfree truth
            return "failed"

    outcome = _tx_run(
        lambda db: _finalize_orphan_auto_refund_phase3(
            db, attempt_id, gw_ref, claim["refund_reason"], eff_hours, extra_contact=extra_contact
        )
    )
    if outcome == "initiated":
        try:
            from backend.app.services.payment_reconciler import wake_payment_reconciler
            wake_payment_reconciler()
        except Exception:
            pass
    try:
        from backend.app.core import scale_cache
        scale_cache.invalidate_namespace("payment_summary")
    except Exception:
        pass
    return outcome


def process_single_orphan_auto_refund(
    attempt_id: uuid.UUID,
    *,
    hours: Optional[int] = None,
) -> str:
    """Execute 3-phase automatic refund for a single 36h+ unlinked SUCCESS PaymentAttempt."""
    return _execute_auto_refund_36h(
        attempt_id,
        _claim_orphan_auto_refund_phase1,
        hours=hours,
        log_label="36h orphan auto-refund",
    )


def _verify_overpayment_refund_amount_locked(
    db: Session,
    attempt: PaymentAttempt,
) -> tuple[Decimal, Optional[str]]:
    """
    Strictly verify that an overpayment_flag=True PaymentAttempt represents genuine unapplied
    overpayment/duplicate collection before initiating an automatic 36h Cashfree refund.
    Returns (verified_refund_amount, reason_label) or (0.00, None) when verification fails.
    """
    if not bool(attempt.overpayment_flag) or attempt.status != "SUCCESS":
        return Decimal("0.00"), None

    reg_meta = dict(attempt.registration_payload or {})
    draft_id = str(attempt.registration_draft_id or "").strip()
    attempt_amt = _q2(attempt.amount)
    if attempt_amt <= Decimal("0.00"):
        return Decimal("0.00"), None

    patient = None
    if attempt.patient_id is not None:
        patient = (
            db.query(Patient)
            .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
            .with_for_update()
            .first()
        )
        if patient:
            pat_status = patient.status.value if hasattr(patient.status, "value") else str(patient.status or "")
            if pat_status == "cancelled":
                return Decimal("0.00"), None

    # 1. Verified duplicate payment on the same registration/due draft alongside an active primary SUCCESS payment
    other_primary = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == attempt.clinic_id,
            PaymentAttempt.registration_draft_id == draft_id,
            PaymentAttempt.id != attempt.id,
            PaymentAttempt.status == "SUCCESS",
            PaymentAttempt.overpayment_flag.is_(False),
            PaymentAttempt.refund_id.is_(None),
            PaymentAttempt.cf_refund_id.is_(None),
        )
        .first()
    )
    if other_primary is not None:
        if attempt.patient_id is None or (
            reg_meta.get("due_applied") is not True
            and (patient is None or patient.payment_attempt_id != attempt.id)
        ):
            return attempt_amt, f"duplicate UPI payment alongside {other_primary.cashfree_order_id}"

    # 2. Due-collection overpayment (paid after Cash/UPI already cleared dues, or excess over remaining due)
    if draft_id.startswith("due_") and patient is not None:
        _, _, _, _, due = _compute_patient_balances(patient)
        if due > Decimal("0.00"):
            return Decimal("0.00"), None
        if reg_meta.get("due_applied") is not True and patient.payment_attempt_id != attempt.id:
            return attempt_amt, f"duplicate due payment after {patient.patient_code} was already settled"
        if reg_meta.get("due_applied") is True:
            applied_part = _q2(reg_meta.get("applied_amount") or 0)
            excess = _q2(attempt_amt - applied_part)
            if excess > Decimal("0.00"):
                return excess, f"excess INR {excess} over due balance on {patient.patient_code}"

    # 3. Unlinked registration draft where patient was already registered via Cash/offline sync
    if attempt.patient_id is None and not draft_id.startswith("due_"):
        from backend.app.models.cached_patient_registration import CachedPatientRegistration

        linked_pat = None
        cached_reg = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.temp_ref_id == draft_id,
                CachedPatientRegistration.permanent_patient_id.isnot(None),
            )
            .first()
        )
        if cached_reg is not None:
            linked_pat = (
                db.query(Patient)
                .filter(Patient.id == cached_reg.permanent_patient_id, Patient.deleted_at.is_(None))
                .with_for_update()
                .first()
            )
        if linked_pat is None:
            reg_mobile = str(reg_meta.get("mobile") or "").strip()
            if reg_mobile:
                linked_pat = (
                    db.query(Patient)
                    .filter(
                        Patient.mobile == reg_mobile,
                        Patient.deleted_at.is_(None),
                        Patient.created_at >= (_as_utc(attempt.created_at) - timedelta(minutes=30)),
                        Patient.amount_paid >= attempt_amt,
                    )
                    .order_by(Patient.created_at.desc())
                    .with_for_update()
                    .first()
                )
        if linked_pat is not None and linked_pat.payment_attempt_id != attempt.id:
            _, _, _, _, linked_due = _compute_patient_balances(linked_pat)
            if linked_due <= Decimal("0.00"):
                return attempt_amt, f"duplicate payment after {linked_pat.patient_code} registered separately"

    return Decimal("0.00"), None


def _claim_overpayment_auto_refund_phase1(
    db: Session,
    attempt_id: uuid.UUID,
    *,
    hours: int,
) -> Dict[str, Any]:
    """
    Phase 1: Acquire canonical locks, verify the overpayment is genuinely unapplied/duplicate,
    and atomically claim REFUND_PENDING before calling Cashfree.
    """
    peek = db.query(
        PaymentAttempt.clinic_id,
        PaymentAttempt.registration_draft_id,
        PaymentAttempt.patient_id,
    ).filter(PaymentAttempt.id == attempt_id).first()
    if not peek:
        return {"action": "skip"}

    if peek.patient_id:
        db.query(Patient).filter(Patient.id == peek.patient_id).with_for_update().first()
    if peek.registration_draft_id:
        _acquire_draft_lock(db, peek.clinic_id, peek.registration_draft_id)

    attempt = (
        db.query(PaymentAttempt)
        .filter(PaymentAttempt.id == attempt_id)
        .with_for_update(skip_locked=True)
        .first()
    )
    if not attempt:
        return {"action": "skip"}

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max(1, int(hours)))
    paid_ref_time = _as_utc(attempt.paid_at or attempt.created_at)
    if (
        attempt.status != "SUCCESS"
        or not bool(attempt.overpayment_flag)
        or bool(attempt.refund_id)
        or bool(attempt.cf_refund_id)
        or str(attempt.refund_status or "").upper() in ("INITIATING", "PENDING", "ONHOLD", "SUCCESS")
        or _q2(attempt.amount) <= Decimal("0.00")
        or not paid_ref_time
        or paid_ref_time > cutoff
    ):
        return {"action": "skip"}

    reg_meta = dict(attempt.registration_payload or {})
    prev_failures = int(reg_meta.get("auto_refund_attempts") or 0)
    if prev_failures >= 5:
        transition_payment_status(attempt, "REQUIRES_REVIEW")
        attempt.reconciliation_note = (
            f"36h overpayment auto-refund halted after {prev_failures} gateway failures; manual admin review required."
        )
        audit_service.log(
            db,
            "payment.overpayment_auto_refund_36h_halted",
            actor_user_id=attempt.cashier_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={"order_id": attempt.cashfree_order_id, "attempts": prev_failures},
        )
        db.commit()
        return {"action": "requires_review"}

    verified_refund_amt, reason_detail = _verify_overpayment_refund_amount_locked(db, attempt)
    if verified_refund_amt <= Decimal("0.00") or not reason_detail:
        return {"action": "skip"}

    if attempt.patient_id and (not reg_meta.get("mobile") or not reg_meta.get("patient_name")):
        pat_row = db.query(Patient).filter(Patient.id == attempt.patient_id).first()
        if pat_row:
            if not reg_meta.get("mobile") and pat_row.mobile:
                reg_meta["mobile"] = pat_row.mobile
            if not reg_meta.get("patient_name") and pat_row.name:
                reg_meta["patient_name"] = pat_row.name

    next_try = prev_failures + 1
    refund_id = f"AOVP_{attempt.id.hex[:20].upper()}_{next_try}"
    idem_key = f"auto-refund-overpay-36h-{refund_id}"
    refund_reason = f"Automatic 36h overpayment refund: {reason_detail}"[:255]

    reg_meta["is_auto_refund_36h"] = True
    reg_meta["auto_refund_kind"] = "overpayment"
    attempt.registration_payload = reg_meta
    transition_payment_status(attempt, "REFUND_PENDING")
    attempt.refund_id = refund_id
    attempt.refund_amount = verified_refund_amt
    attempt.refund_reason = refund_reason
    attempt.refund_status = "INITIATING"
    attempt.reconciliation_note = f"36h verified overpayment auto-refund initiated at {now.isoformat()}"
    oid = attempt.cashfree_order_id
    needs_contact_lookup = not bool(reg_meta.get("mobile") or reg_meta.get("customer_phone"))
    db.commit()
    return {
        "action": "claim",
        "order_id": oid,
        "refund_id": refund_id,
        "refund_amt": verified_refund_amt,
        "refund_reason": refund_reason,
        "idem_key": idem_key,
        "needs_contact_lookup": needs_contact_lookup,
    }


def process_single_overpayment_auto_refund(
    attempt_id: uuid.UUID,
    *,
    hours: Optional[int] = None,
) -> str:
    """Execute 3-phase automatic refund for a single 36h+ verified overpaid PaymentAttempt."""
    return _execute_auto_refund_36h(
        attempt_id,
        _claim_overpayment_auto_refund_phase1,
        hours=hours,
        log_label="36h overpayment auto-refund",
    )


def sweep_overpaid_attempts_for_auto_refund(
    *,
    limit: int = 20,
    hours: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Find verified SUCCESS UPI payments flagged as overpayment after `hours` (default 36h),
    strictly confirm overpayment truth against patient balances / primary orders, and initiate
    automatic Cashfree refunds without impacting active patient paid balances.
    """
    eff_hours = max(1, int(hours if hours is not None else getattr(settings, "ORPHAN_PAYMENT_AUTO_REFUND_HOURS", 36) or 36))
    if not settings.cashfree_configured or not getattr(settings, "ORPHAN_PAYMENT_AUTO_REFUND_ENABLED", True):
        return {
            "checked": 0,
            "initiated": 0,
            "refunded": 0,
            "skipped": 0,
            "failed": 0,
            "requires_review": 0,
            "hours_threshold": eff_hours,
        }

    cutoff = datetime.now(timezone.utc) - timedelta(hours=eff_hours)
    with SessionLocal() as db:
        candidate_ids = [
            row[0]
            for row in (
                db.query(PaymentAttempt.id)
                .filter(
                    PaymentAttempt.status == "SUCCESS",
                    PaymentAttempt.overpayment_flag.is_(True),
                    PaymentAttempt.refund_id.is_(None),
                    PaymentAttempt.cf_refund_id.is_(None),
                    PaymentAttempt.amount > 0,
                    func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at) <= cutoff,
                )
                .order_by(func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at).asc())
                .limit(max(1, min(int(limit or 20), 50)))
                .all()
            )
        ]

    summary = {
        "checked": len(candidate_ids),
        "initiated": 0,
        "refunded": 0,
        "skipped": 0,
        "failed": 0,
        "requires_review": 0,
        "hours_threshold": eff_hours,
    }
    for aid in candidate_ids:
        res = process_single_overpayment_auto_refund(aid, hours=eff_hours)
        if res in summary:
            summary[res] += 1
    return summary


def sweep_orphan_paid_attempts_for_auto_refund(
    *,
    limit: int = 20,
    hours: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Find verified SUCCESS UPI payments with no registered patient after `hours` (default 36h)
    and initiate automatic Cashfree refunds safely without double-refunding.
    """
    eff_hours = max(1, int(hours if hours is not None else getattr(settings, "ORPHAN_PAYMENT_AUTO_REFUND_HOURS", 36) or 36))
    if not settings.cashfree_configured or not getattr(settings, "ORPHAN_PAYMENT_AUTO_REFUND_ENABLED", True):
        return {
            "checked": 0,
            "initiated": 0,
            "refunded": 0,
            "skipped": 0,
            "failed": 0,
            "requires_review": 0,
            "hours_threshold": eff_hours,
        }

    cutoff = datetime.now(timezone.utc) - timedelta(hours=eff_hours)
    with SessionLocal() as db:
        candidate_ids = [
            row[0]
            for row in (
                db.query(PaymentAttempt.id)
                .filter(
                    PaymentAttempt.status == "SUCCESS",
                    PaymentAttempt.overpayment_flag.is_(False),
                    PaymentAttempt.patient_id.is_(None),
                    ~PaymentAttempt.registration_draft_id.like("due_%"),
                    PaymentAttempt.refund_id.is_(None),
                    PaymentAttempt.cf_refund_id.is_(None),
                    PaymentAttempt.amount > 0,
                    func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at) <= cutoff,
                )
                .order_by(func.coalesce(PaymentAttempt.paid_at, PaymentAttempt.created_at).asc())
                .limit(max(1, min(int(limit or 20), 50)))
                .all()
            )
        ]

    summary = {
        "checked": len(candidate_ids),
        "initiated": 0,
        "refunded": 0,
        "skipped": 0,
        "failed": 0,
        "requires_review": 0,
        "hours_threshold": eff_hours,
    }
    for aid in candidate_ids:
        res = process_single_orphan_auto_refund(aid, hours=eff_hours)
        if res in summary:
            summary[res] += 1
    return summary
