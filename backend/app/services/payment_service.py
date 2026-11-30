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

import hashlib
import json
import logging
import threading
import uuid
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import String, case, cast, func, or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.config import settings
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


def _queue_whatsapp_event(db: Session, event_type: str, mobile: Optional[str], context: Dict[str, Any]) -> None:
    clean_mobile = "".join(filter(str.isdigit, str(mobile or "")))
    if not clean_mobile:
        return
    queue = db.info.setdefault("_pending_whatsapp_events", [])
    queue.append((event_type, clean_mobile, context))


def _flush_whatsapp_events(db: Session) -> None:
    events = db.info.pop("_pending_whatsapp_events", [])
    if not events:
        return

    def _runner(evt_list):
        from backend.app.services import notification_service
        for evt_type, mobile, ctx in evt_list:
            try:
                notification_service.notify(evt_type, mobile, ctx)
            except Exception as exc:
                logger.warning("Async WhatsApp dispatch failed [%s]: %s", evt_type, exc)

    threading.Thread(target=_runner, args=(events,), daemon=True).start()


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

    if refund_reason:
        patient.refund_reason = refund_reason
    patient.refund_status = refund_state
    patient.refunded_at = patient.refunded_at or now
    if attempt.status == "REFUNDED":
        patient.refunded_at = now

    if reg_meta.get("patient_refund_applied") is not True and refund_amt > Decimal("0.00"):
        prev_paid = _q2(patient.amount_paid or 0)
        prev_refunded = _q2(getattr(patient, "refunded_amount", None) or 0)
        deduct = min(prev_paid, refund_amt)
        new_paid = max(Decimal("0.00"), _q2(prev_paid - deduct))
        patient.amount_paid = float(new_paid)
        patient.refunded_amount = float(_q2(prev_refunded + refund_amt))
        reg_meta["patient_refund_applied"] = True
        reg_meta["patient_refund_deducted"] = str(deduct)
        reg_meta["patient_refund_added"] = str(refund_amt)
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
    patient = None
    if attempt.patient_id:
        patient = (
            db.query(Patient)
            .filter(Patient.id == attempt.patient_id, Patient.deleted_at.is_(None))
            .first()
        )
    meta = dict(attempt.registration_payload or {})
    mobile = (patient.mobile if patient else None) or meta.get("mobile") or meta.get("customer_phone")
    if not mobile:
        return
    patient_name = (patient.name if patient else None) or meta.get("patient_name") or meta.get("name") or "Patient"
    patient_code = (patient.patient_code if patient else None) or attempt.invoice_ref or "N/A"
    _queue_whatsapp_event(
        db,
        "refund_update",
        mobile,
        {
            "patient_name": patient_name,
            "patient_code": patient_code,
            "mobile": mobile,
            "refund_amount": float(attempt.refund_amount or attempt.amount or 0),
            "refund_status": refund_status,
            "refund_id": attempt.refund_id,
            "cf_payment_id": attempt.cf_payment_id,
            "cashfree_order_id": attempt.cashfree_order_id,
            "bank_reference": attempt.bank_reference,
            "refund_reason": reason or attempt.refund_reason,
        },
    )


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
        reg_meta["due_applied"] = True
        reg_meta["due_apply_note"] = f"Already settled before {source}"
        attempt.registration_payload = reg_meta
        return patient

    applied_amt = min(remaining_due, credit_amt)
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

    if cf_payment_id:
        attempt.cf_payment_id = str(cf_payment_id)
    if bank_reference:
        attempt.bank_reference = str(bank_reference)
    attempt.gateway_order_status = "PAID"
    attempt.paid_at = paid_at or attempt.paid_at or datetime.now(timezone.utc)
    attempt.last_verified_at = datetime.now(timezone.utc)
    attempt.error_code = None
    attempt.error_message = None

    if attempt.status != "SUCCESS":
        transition_payment_status(attempt, "SUCCESS")
        audit_service.log(
            db,
            "payment.succeeded",
            actor_user_id=actor_user_id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after={
                "order_id": attempt.cashfree_order_id,
                "cf_payment_id": attempt.cf_payment_id,
                "bank_reference": attempt.bank_reference,
                "amount": str(expected_amt),
                "source": source,
                "overpayment": bool(attempt.overpayment_flag),
            },
        )
    if not attempt.overpayment_flag:
        _apply_due_credit_locked(db, attempt, actor_user_id=actor_user_id, source=source)


def _reconcile_locked_attempt(
    db: Session,
    attempt: PaymentAttempt,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> PaymentAttempt:
    """Query Cashfree server-side for order + payment + refund truth and reconcile local state safely."""
    if not settings.cashfree_configured:
        return attempt

    now = datetime.now(timezone.utc)
    if attempt.status == "REFUND_PENDING":
        try:
            refunds = cashfree_gateway.get_refunds(attempt.cashfree_order_id)
        except cashfree_gateway.CashfreeGatewayError as exc:
            logger.warning("Refund reconciliation deferred for order %s: %s", attempt.cashfree_order_id, exc.message)
            attempt.last_verified_at = now
            return attempt

        attempt.last_verified_at = now
        matched = next(
            (
                r for r in refunds
                if (attempt.refund_id and r.get("refund_id") == attempt.refund_id)
                or (attempt.cf_refund_id and str(r.get("cf_refund_id") or "") == str(attempt.cf_refund_id))
            ),
            refunds[0] if refunds else None,
        )
        if matched:
            r_status = str(matched.get("refund_status") or "").upper()
            attempt.refund_status = r_status or attempt.refund_status
            attempt.cf_refund_id = str(matched.get("cf_refund_id") or attempt.cf_refund_id or "") or None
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
                        "source": "gateway_reconcile",
                    },
                )
                _sync_patient_on_refund(db, attempt, actor_user_id=actor_user_id or attempt.cashier_user_id)
                _queue_refund_whatsapp(db, attempt, "SUCCESS", reason=attempt.refund_reason)
            elif r_status in ("FAILED", "CANCELLED") and attempt.status == "REFUND_PENDING":
                _restore_patient_on_failed_refund(db, attempt, r_status, actor_user_id=actor_user_id or attempt.cashier_user_id)
        return attempt

    try:
        order_data = cashfree_gateway.get_order(attempt.cashfree_order_id)
        payments = cashfree_gateway.get_order_payments(attempt.cashfree_order_id)
    except cashfree_gateway.CashfreeGatewayError as exc:
        logger.warning("Reconciliation deferred for order %s: %s", attempt.cashfree_order_id, exc.message)
        attempt.last_verified_at = now
        return attempt

    attempt.last_verified_at = now
    gw_status = str(order_data.get("order_status") or "").upper()
    if gw_status:
        attempt.gateway_order_status = gw_status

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


def _save_new_attempt_or_reuse_on_race(
    db: Session,
    attempt: PaymentAttempt,
    *,
    clinic_id: uuid.UUID,
    draft_id: str,
    current_user,
    audit_event: str,
    audit_after: Dict[str, Any],
) -> CashfreePaymentResponse:
    """Persist new PaymentAttempt atomically; on concurrent unique-constraint race, reuse winning row."""
    try:
        db.add(attempt)
        db.flush()
        audit_service.log(
            db,
            audit_event,
            actor_user_id=current_user.id,
            entity_type="payment_attempt",
            entity_id=attempt.id,
            after=audit_after,
        )
        db.commit()
        db.refresh(attempt)
        return _to_response(attempt, reused=False)
    except IntegrityError as exc:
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
            return _to_response(winner, reused=True)
        raise HTTPException(status_code=409, detail="Concurrent payment creation conflict. Please retry.") from exc


def create_or_reuse_upi_order(
    db: Session,
    payload: CashfreeOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> CashfreePaymentResponse:
    """
    Create or safely reuse a Cashfree dynamic UPI QR order for a Patient Add draft.
    Guarantees at most ONE active Cashfree order per draft & exact server-side pricing.
    """
    try:
        settings.require_cashfree_config()
    except ValueError as cfg_err:
        raise HTTPException(status_code=503, detail=str(cfg_err))

    clinic_id = resolve_clinic_id(current_user)
    _acquire_draft_lock(db, clinic_id, payload.registration_draft_id)

    # 1. Authoritative server-side billing calculation (never trust frontend amounts)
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

    # 2. Lock and inspect existing attempts for this draft
    existing_attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == payload.registration_draft_id,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .with_for_update()
        .all()
    )
    if existing_attempts:
        role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
        scope_val = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own"))
        if role_val != "admin" and scope_val != "all" and any(a.cashier_user_id != current_user.id for a in existing_attempts):
            raise HTTPException(
                status_code=403,
                detail="This registration draft belongs to another staff session.",
            )

    primary_success = next(
        (a for a in existing_attempts if a.status == "SUCCESS" and not a.overpayment_flag),
        None,
    )
    if primary_success is not None:
        if primary_success.patient_id is not None:
            raise HTTPException(
                status_code=409,
                detail="Payment is already completed and linked to a registered patient.",
            )
        # Paid but registration DB write hasn't completed yet -> return verified success without creating another order
        return _to_response(primary_success, reused=True)

    active_attempt = next(
        (a for a in existing_attempts if a.status in ("CREATED", "PENDING")),
        None,
    )
    now = datetime.now(timezone.utc)

    if active_attempt is not None:
        needs_reconcile = (
            (active_attempt.expires_at and _as_utc(active_attempt.expires_at) <= now)
            or not active_attempt.last_verified_at
            or (now - _as_utc(active_attempt.last_verified_at)).total_seconds() >= 4
        )
        if needs_reconcile:
            _reconcile_locked_attempt(db, active_attempt, actor_user_id=current_user.id)
            if active_attempt.status == "SUCCESS":
                db.commit()
                _flush_whatsapp_events(db)
                return _to_response(active_attempt, reused=True)

        if active_attempt.status in ("CREATED", "PENDING"):
            if active_attempt.bill_hash == bill_hash and (not active_attempt.expires_at or _as_utc(active_attempt.expires_at) > now):
                db.commit()
                return _to_response(active_attempt, reused=True)

            # Amount/tests changed -> reconcile again & terminate superseded order before issuing a new one
            _reconcile_locked_attempt(db, active_attempt, actor_user_id=current_user.id)
            if active_attempt.status == "SUCCESS":
                db.commit()
                return _to_response(active_attempt, reused=True)

            if active_attempt.status in ("CREATED", "PENDING"):
                if not payload.force_new_if_amount_changed:
                    raise HTTPException(
                        status_code=409,
                        detail="Pending UPI QR exists for a different amount. Verify or cancel it before recreating.",
                    )
                try:
                    cashfree_gateway.terminate_order(
                        active_attempt.cashfree_order_id,
                        idempotency_key=f"term-{active_attempt.id}-{bill_hash[:10]}",
                    )
                    active_attempt.gateway_order_status = "TERMINATED"
                    transition_payment_status(active_attempt, "CANCELLED")
                    active_attempt.reconciliation_note = "Superseded due to billing amount/test update"
                except cashfree_gateway.CashfreeGatewayError as term_err:
                    # Do NOT leave two live payable QRs if gateway says tx is active
                    active_attempt.reconciliation_note = f"Supersede terminate failed: {term_err.message}"
                    db.commit()
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot replace pending UPI order because a gateway transaction is active or unreachable. Please refresh payment status.",
                    ) from term_err
            db.flush()

    # 3. Create new Cashfree order
    next_revision = max((a.invoice_revision for a in existing_attempts), default=0) + 1
    order_id = f"AKR{now.strftime('%y%m%d')}_{uuid.uuid4().hex[:18].upper()}"
    expiry_mins = max(15, int(settings.CASHFREE_ORDER_EXPIRY_MINUTES or 30))
    expires_at = now + timedelta(minutes=expiry_mins)
    expiry_iso = expires_at.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(timespec="seconds")

    # Send ONLY minimal non-medical customer identifier/phone to Cashfree
    phone = "".join(c for c in str(payload.customer_phone or settings.LAB_PHONE or "9999999999") if c.isdigit())[-10:]
    if len(phone) != 10 or phone[0] not in "6789":
        phone = "9999999999"
    cust_seed = f"{clinic_id}:{payload.registration_draft_id}:{phone}"
    customer_id = "cust_" + hashlib.sha256(cust_seed.encode("utf-8")).hexdigest()[:20]

    base_url = (settings.APP_PUBLIC_BASE_URL or "http://localhost:8000").rstrip("/")
    notify_url = (settings.CASHFREE_WEBHOOK_URL or "").strip() or (
        f"{base_url}/api/webhooks/cashfree" if base_url.startswith("https://") else None
    )

    try:
        gw_order = cashfree_gateway.create_order(
            order_id=order_id,
            amount=float(payable_amt),
            currency="INR",
            customer_id=customer_id,
            customer_phone=phone,
            return_url=None,
            notify_url=notify_url,
            expiry_iso=expiry_iso,
            idempotency_key=f"ord-{bill_hash[:28]}-r{next_revision}",
        )
    except cashfree_gateway.CashfreeGatewayError as gw_err:
        raise HTTPException(status_code=gw_err.status_code, detail=gw_err.message)

    session_id = gw_order.get("payment_session_id")
    if not session_id:
        raise HTTPException(status_code=502, detail="Payment gateway did not return a payment_session_id")

    attempt = PaymentAttempt(
        clinic_id=clinic_id,
        registration_draft_id=payload.registration_draft_id,
        invoice_ref=f"INV-DRAFT-{payload.registration_draft_id[:36]}",
        cashier_user_id=current_user.id,
        provider="cashfree",
        cashfree_order_id=str(gw_order.get("order_id") or order_id),
        payment_session_id=str(session_id),
        amount=payable_amt,
        currency="INR",
        payment_method="upi_qr",
        status="PENDING",
        gateway_order_status=str(gw_order.get("order_status") or "ACTIVE"),
        idempotency_key=idempotency_key,
        invoice_revision=next_revision,
        bill_hash=bill_hash,
        registration_payload={
            "total_amount": str(server_total),
            "discount_amount": str(discount_amt),
            "payable_amount": str(payable_amt),
            "test_ids": sorted(str(t) for t in payload.test_ids),
        },
        expires_at=expires_at,
        last_verified_at=now,
    )
    return _save_new_attempt_or_reuse_on_race(
        db,
        attempt,
        clinic_id=clinic_id,
        draft_id=payload.registration_draft_id,
        current_user=current_user,
        audit_event="payment.order_created",
        audit_after={
            "order_id": attempt.cashfree_order_id,
            "draft_id": attempt.registration_draft_id,
            "amount": str(payable_amt),
            "revision": next_revision,
            "env": settings.CASHFREE_ENV,
        },
    )


def get_payment_status(
    db: Session,
    payment_id: uuid.UUID,
    current_user,
    *,
    reconcile: bool = True,
) -> CashfreePaymentResponse:
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Payment record not found")
    _authorize_attempt_access(attempt, current_user, db=db)

    if reconcile and attempt.status in ("CREATED", "PENDING", "REQUIRES_REVIEW", "REFUND_PENDING"):
        _reconcile_locked_attempt(db, attempt, actor_user_id=current_user.id)
        db.commit()
        _flush_whatsapp_events(db)
    return _to_response(attempt, reused=True)


def get_draft_payment_state(
    db: Session,
    registration_draft_id: str,
    current_user,
    *,
    reconcile: bool = True,
) -> CashfreeDraftStatusResponse:
    clinic_id = resolve_clinic_id(current_user)
    _acquire_draft_lock(db, clinic_id, registration_draft_id)

    attempts = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.clinic_id == clinic_id,
            PaymentAttempt.registration_draft_id == registration_draft_id,
        )
        .order_by(PaymentAttempt.created_at.desc())
        .with_for_update()
        .all()
    )
    if not attempts:
        return CashfreeDraftStatusResponse(has_attempt=False, blocks_cash_payment=False)

    role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", ""))
    scope_val = getattr(getattr(current_user, "view_scope", None), "value", getattr(current_user, "view_scope", "own"))
    if role_val != "admin" and scope_val != "all" and any(a.cashier_user_id != current_user.id for a in attempts):
        raise HTTPException(status_code=403, detail="This registration draft belongs to another staff session.")

    changed = False
    for att in attempts:
        if att.status in ("CREATED", "PENDING") and reconcile and settings.cashfree_configured:
            _reconcile_locked_attempt(db, att, actor_user_id=current_user.id)
            changed = True
    if changed:
        db.commit()
        _flush_whatsapp_events(db)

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


def cancel_pending_attempt(
    db: Session,
    payment_id: uuid.UUID,
    reason: str,
    current_user,
) -> CashfreePaymentResponse:
    """Verify gateway status first; cancel active unpaid UPI order only if gateway confirms unpaid."""
    attempt = db.query(PaymentAttempt).filter(PaymentAttempt.id == payment_id).with_for_update().first()
    if not attempt:
        raise HTTPException(status_code=404, detail="Payment record not found")
    _authorize_attempt_access(attempt, current_user, db=db)

    if attempt.status == "SUCCESS":
        raise HTTPException(
            status_code=409,
            detail="Cannot cancel a payment that has already succeeded.",
        )

    if attempt.status in ("CREATED", "PENDING"):
        if settings.cashfree_configured:
            _reconcile_locked_attempt(db, attempt, actor_user_id=current_user.id)
            if attempt.status == "SUCCESS":
                db.commit()
                return _to_response(attempt, reused=True)
            if attempt.status in ("CREATED", "PENDING"):
                try:
                    cashfree_gateway.terminate_order(
                        attempt.cashfree_order_id,
                        idempotency_key=f"cancel-{attempt.id}-{uuid.uuid4().hex[:8]}",
                    )
                    attempt.gateway_order_status = "TERMINATED"
                except cashfree_gateway.CashfreeGatewayError as exc:
                    db.commit()
                    raise HTTPException(status_code=409, detail=f"Unable to terminate pending UPI order on gateway: {exc.message}")
        if attempt.status in ("CREATED", "PENDING"):
            transition_payment_status(attempt, "CANCELLED")
            attempt.reconciliation_note = reason[:250]
            audit_service.log(
                db,
                "payment.cancelled",
                actor_user_id=current_user.id,
                entity_type="payment_attempt",
                entity_id=attempt.id,
                after={"order_id": attempt.cashfree_order_id, "reason": reason[:200]},
            )
        db.commit()
    return _to_response(attempt, reused=True)


def initiate_refund(
    db: Session,
    payment_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    current_admin,
) -> CashfreePaymentResponse:
    """Admin-only Cashfree refund initiation. Leaves state REFUND_PENDING until gateway confirms REFUNDED."""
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
    try:
        gw_ref = cashfree_gateway.create_refund(
            order_id=attempt.cashfree_order_id,
            refund_id=refund_id,
            refund_amount=float(refund_amt),
            refund_note=payload.refund_reason,
            idempotency_key=f"ref-{attempt.id}",
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    attempt.refund_id = refund_id
    attempt.cf_refund_id = str(gw_ref.get("cf_refund_id") or "") or None
    attempt.refund_amount = refund_amt
    attempt.refund_reason = payload.refund_reason
    gw_ref_status = str(gw_ref.get("refund_status") or "PENDING").upper()
    attempt.refund_status = gw_ref_status
    transition_payment_status(attempt, "REFUNDED" if gw_ref_status == "SUCCESS" else "REFUND_PENDING")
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
            "refund_id": refund_id,
            "refund_amount": str(refund_amt),
            "refund_status": attempt.refund_status,
            "reason": payload.refund_reason,
        },
    )
    _queue_refund_whatsapp(db, attempt, attempt.refund_status or "PENDING", reason=payload.refund_reason)
    db.commit()
    _flush_whatsapp_events(db)
    return _to_response(attempt, reused=True)


def process_cashfree_webhook(db: Session, headers: Dict[str, str], raw_body: bytes) -> Dict[str, Any]:
    """
    Verify Cashfree raw-body HMAC-SHA256 webhook signature and apply state transitions idempotently.
    Never logs raw signatures or secrets.
    """
    lower_hdrs = {k.lower(): v for k, v in (headers or {}).items()}
    ts = lower_hdrs.get("x-webhook-timestamp", "")
    sig = lower_hdrs.get("x-webhook-signature", "")

    if not cashfree_gateway.verify_webhook_signature(ts, raw_body, sig):
        audit_service.log_synchronous(
            db,
            "payment.webhook_invalid_signature",
            entity_type="payment_webhook",
            after={"has_timestamp": bool(ts), "has_signature": bool(sig)},
        )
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
    order_id = str(order.get("order_id") or link_id_wh or "").strip()
    cf_payment_id = str(payment.get("cf_payment_id") or order.get("transaction_id") or "").strip() or None
    event_time = str(payload.get("event_time") or ts or "").strip()

    if not event_type or (not order_id and not link_id_wh):
        raise HTTPException(status_code=400, detail="Webhook payload missing required event type or order_id")

    # Deterministic idempotency event key for webhook delivery deduplication
    body_digest = hashlib.sha256(raw_body).hexdigest()[:16]
    event_key = f"{event_type}:{order_id}:{cf_payment_id or refund.get('refund_id') or 'none'}:{body_digest}"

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
        from backend.app.services import corporate_payment_link_service
        try:
            corp_res = corporate_payment_link_service.process_corporate_link_webhook_event(db, payload)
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
        if wh_event:
            wh_event = db.query(PaymentWebhookEvent).filter(PaymentWebhookEvent.event_key == event_key).first()
            if wh_event:
                wh_event.processing_status = corp_res.get("status", "processed")
                wh_event.processed_at = datetime.now(timezone.utc)
                db.commit()
        return corp_res

    # Peek patient_id/draft_id first so locks always acquire in canonical Patient -> Draft -> PaymentAttempt order
    att_peek = (
        db.query(
            PaymentAttempt.id,
            PaymentAttempt.patient_id,
            PaymentAttempt.clinic_id,
            PaymentAttempt.registration_draft_id,
        )
        .filter(PaymentAttempt.cashfree_order_id == order_id)
        .first()
    )
    if att_peek:
        if att_peek.patient_id:
            db.query(Patient).filter(Patient.id == att_peek.patient_id).with_for_update().first()
        _acquire_draft_lock(db, att_peek.clinic_id, att_peek.registration_draft_id)

    attempt = (
        db.query(PaymentAttempt)
        .filter(PaymentAttempt.cashfree_order_id == order_id)
        .with_for_update()
        .first()
    )
    if not attempt:
        if event_type == "REFUND_STATUS_WEBHOOK" and order_id:
            from backend.app.models.corporate_billing import CorporatePaymentLink
            from backend.app.services import corporate_payment_link_service
            corp_link = (
                db.query(CorporatePaymentLink)
                .filter(CorporatePaymentLink.cashfree_order_id == order_id)
                .with_for_update()
                .first()
            )
            if corp_link:
                r_status = str(refund.get("refund_status") or "").upper()
                r_arn = str(refund.get("refund_arn") or refund.get("bank_reference") or "") or None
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
                from backend.app.services import corporate_email_service
                corporate_email_service.flush_all_corporate_emails(db)
                return {"status": "processed", "order_id": order_id, "link_status": corp_link.status}
        if wh_event:
            wh_event.processing_status = "unmatched"
            wh_event.processed_at = datetime.now(timezone.utc)
        db.commit()
        return {"status": "unmatched", "order_id": order_id}

    # Lock draft so concurrent Cash finalization / other orders serialize cleanly
    _acquire_draft_lock(db, attempt.clinic_id, attempt.registration_draft_id)

    now = datetime.now(timezone.utc)
    if event_type == "PAYMENT_SUCCESS_WEBHOOK":
        raw_paid_time = payment.get("payment_time") or event_time
        paid_dt = now
        if raw_paid_time:
            try:
                paid_dt = datetime.fromisoformat(str(raw_paid_time).replace("Z", "+00:00"))
            except ValueError:
                paid_dt = now
        _mark_attempt_success(
            db,
            attempt,
            cf_payment_id=cf_payment_id,
            bank_reference=str(payment.get("bank_reference") or "") or None,
            paid_amount=_q2(order.get("order_amount") or payment.get("payment_amount") or attempt.amount),
            paid_currency=str(order.get("order_currency") or payment.get("payment_currency") or attempt.currency),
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
        attempt.refund_status = r_status or attempt.refund_status
        attempt.cf_refund_id = str(refund.get("cf_refund_id") or attempt.cf_refund_id or "") or None
        if r_status == "SUCCESS" and attempt.status in ("SUCCESS", "REFUND_PENDING", "REQUIRES_REVIEW"):
            transition_payment_status(attempt, "REFUNDED")
            _sync_patient_on_refund(db, attempt, actor_user_id=attempt.cashier_user_id)
            audit_service.log(
                db,
                "payment.refunded",
                actor_user_id=attempt.cashier_user_id,
                entity_type="payment_attempt",
                entity_id=attempt.id,
                after={"order_id": order_id, "refund_id": attempt.refund_id, "cf_refund_id": attempt.cf_refund_id},
            )
            _queue_refund_whatsapp(db, attempt, "SUCCESS", reason=attempt.refund_reason)
        elif r_status in ("FAILED", "CANCELLED") and attempt.status == "REFUND_PENDING":
            _restore_patient_on_failed_refund(db, attempt, r_status, actor_user_id=attempt.cashier_user_id)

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
    due = max(Decimal("0.00"), _q2(net_payable - paid))
    return total, discount, net_payable, paid, due


def create_or_reuse_patient_due_order(
    db: Session,
    patient_id: uuid.UUID,
    payload: PatientDueOrderRequest,
    current_user,
    *,
    idempotency_key: str,
) -> CashfreePaymentResponse:
    """
    Create or reuse an active Cashfree UPI QR order for settling an existing patient's dues.
    Keyed deterministically to patient_id + current amount_paid so modal reopen or QR/Cash toggle reuses the active order.
    """
    try:
        settings.require_cashfree_config()
    except ValueError as cfg_err:
        raise HTTPException(status_code=503, detail=str(cfg_err))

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
        .with_for_update()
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
        return _to_response(primary_success, reused=True)

    active_attempt = next(
        (a for a in existing_attempts if a.status in ("CREATED", "PENDING")),
        None,
    )
    now = datetime.now(timezone.utc)
    if active_attempt is not None:
        needs_reconcile = (
            (active_attempt.expires_at and _as_utc(active_attempt.expires_at) <= now)
            or not active_attempt.last_verified_at
            or (now - _as_utc(active_attempt.last_verified_at)).total_seconds() >= 4
        )
        if needs_reconcile:
            _reconcile_locked_attempt(db, active_attempt, actor_user_id=current_user.id)
            if active_attempt.status == "SUCCESS":
                db.commit()
                _flush_whatsapp_events(db)
                return _to_response(active_attempt, reused=True)

        if active_attempt.status in ("CREATED", "PENDING"):
            if active_attempt.bill_hash == bill_hash and (not active_attempt.expires_at or _as_utc(active_attempt.expires_at) > now):
                db.commit()
                return _to_response(active_attempt, reused=True)

            _reconcile_locked_attempt(db, active_attempt, actor_user_id=current_user.id)
            if active_attempt.status == "SUCCESS":
                db.commit()
                return _to_response(active_attempt, reused=True)

            if active_attempt.status in ("CREATED", "PENDING"):
                if not payload.force_new_if_amount_changed:
                    raise HTTPException(
                        status_code=409,
                        detail="Pending UPI QR exists for a different due amount. Verify or cancel it first.",
                    )
                try:
                    cashfree_gateway.terminate_order(
                        active_attempt.cashfree_order_id,
                        idempotency_key=f"term-due-{active_attempt.id}-{bill_hash[:10]}",
                    )
                    active_attempt.gateway_order_status = "TERMINATED"
                    transition_payment_status(active_attempt, "CANCELLED")
                    active_attempt.reconciliation_note = "Superseded due to updated due collection amount"
                except cashfree_gateway.CashfreeGatewayError as term_err:
                    active_attempt.reconciliation_note = f"Supersede terminate failed: {term_err.message}"
                    db.commit()
                    raise HTTPException(
                        status_code=409,
                        detail="Cannot replace pending UPI order because a gateway transaction is active or unreachable. Please verify status first.",
                    ) from term_err
            db.flush()

    next_revision = max((a.invoice_revision for a in existing_attempts), default=0) + 1
    order_id = f"AKRD{now.strftime('%y%m%d')}_{uuid.uuid4().hex[:18].upper()}"
    expiry_mins = max(15, int(settings.CASHFREE_ORDER_EXPIRY_MINUTES or 30))
    expires_at = now + timedelta(minutes=expiry_mins)
    expiry_iso = expires_at.astimezone(timezone(timedelta(hours=5, minutes=30))).isoformat(timespec="seconds")

    phone = "".join(c for c in str(patient.mobile or settings.LAB_PHONE or "9999999999") if c.isdigit())[-10:]
    if len(phone) != 10 or phone[0] not in "6789":
        phone = "9999999999"
    customer_id = "cust_" + hashlib.sha256(f"{clinic_id}:due:{patient.id}:{phone}".encode("utf-8")).hexdigest()[:20]

    base_url = (settings.APP_PUBLIC_BASE_URL or "http://localhost:8000").rstrip("/")
    notify_url = (settings.CASHFREE_WEBHOOK_URL or "").strip() or (
        f"{base_url}/api/webhooks/cashfree" if base_url.startswith("https://") else None
    )

    try:
        gw_order = cashfree_gateway.create_order(
            order_id=order_id,
            amount=float(payable_amt),
            currency="INR",
            customer_id=customer_id,
            customer_phone=phone,
            return_url=None,
            notify_url=notify_url,
            expiry_iso=expiry_iso,
            idempotency_key=f"due-ord-{bill_hash[:28]}-r{next_revision}",
        )
    except cashfree_gateway.CashfreeGatewayError as gw_err:
        raise HTTPException(status_code=gw_err.status_code, detail=gw_err.message)

    session_id = gw_order.get("payment_session_id")
    if not session_id:
        raise HTTPException(status_code=502, detail="Payment gateway did not return a payment_session_id")

    attempt = PaymentAttempt(
        clinic_id=clinic_id,
        registration_draft_id=draft_id,
        invoice_ref=patient.patient_code,
        patient_id=patient.id,
        cashier_user_id=current_user.id,
        provider="cashfree",
        cashfree_order_id=str(gw_order.get("order_id") or order_id),
        payment_session_id=str(session_id),
        amount=payable_amt,
        currency="INR",
        payment_method="upi_qr",
        status="PENDING",
        gateway_order_status=str(gw_order.get("order_status") or "ACTIVE"),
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
    return _save_new_attempt_or_reuse_on_race(
        db,
        attempt,
        clinic_id=clinic_id,
        draft_id=draft_id,
        current_user=current_user,
        audit_event="payment.due_order_created",
        audit_after={
            "patient_id": str(patient.id),
            "patient_code": patient.patient_code,
            "order_id": attempt.cashfree_order_id,
            "amount": str(payable_amt),
            "revision": next_revision,
        },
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
        .with_for_update()
        .first()
    )
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)

    clinic_id = resolve_clinic_id(current_user)
    total, discount, net_payable, paid, due = _compute_patient_balances(patient)
    draft_id = _patient_due_draft_id(patient.id, paid)
    _acquire_draft_lock(db, clinic_id, draft_id)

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

    changed = False
    for att in attempts:
        if att.status in ("CREATED", "PENDING") and reconcile and settings.cashfree_configured:
            _reconcile_locked_attempt(db, att, actor_user_id=current_user.id)
            changed = True
        elif att.status == "SUCCESS" and not att.overpayment_flag:
            meta = dict(att.registration_payload or {})
            if meta.get("due_applied") is not True:
                _apply_due_credit_locked(db, att, actor_user_id=current_user.id, source="due_status_check")
                changed = True
    if changed:
        db.commit()
        _flush_whatsapp_events(db)
        db.refresh(patient)
        total, discount, net_payable, paid, due = _compute_patient_balances(patient)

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
            if not attempt or (attempt.patient_id and attempt.patient_id != patient.id):
                raise HTTPException(status_code=404, detail="Matching UPI payment attempt not found for this patient.")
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

        _apply_due_credit_locked(db, attempt, actor_user_id=current_user.id, source="settle_endpoint")
        db.commit()
        _flush_whatsapp_events(db)
        db.refresh(patient)
        total, discount, net_payable, paid, due = _compute_patient_balances(patient)
        return PatientDueSettleResponse(
            settled=True,
            already_settled=False,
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
        from backend.app.core import copilot_cache
        if patient.patient_code:
            copilot_cache.invalidate_patient_sync(str(patient.patient_code))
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
        pat = f"%{search}%"
        query = query.filter(
            or_(
                PaymentAttempt.cashfree_order_id.ilike(pat),
                PaymentAttempt.cf_payment_id.ilike(pat),
                PaymentAttempt.bank_reference.ilike(pat),
                PaymentAttempt.invoice_ref.ilike(pat),
                PaymentAttempt.registration_draft_id.ilike(pat),
                PaymentAttempt.refund_id.ilike(pat),
                PaymentAttempt.cf_refund_id.ilike(pat),
                Patient.name.ilike(pat),
                Patient.patient_code.ilike(pat),
                Patient.mobile.ilike(pat),
                cast(PaymentAttempt.registration_payload, String).ilike(pat),
            )
        )
    return query


def _compute_admin_summary(db: Session, clinic_id: uuid.UUID) -> AdminPaymentSummary:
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
    return AdminPaymentSummary(
        cashfree_configured=bool(settings.cashfree_configured),
        cashfree_env=env_label,
        total_collected=gross_collected,
        today_collected=_q2(row.today_collected),
        refunded_total=refunded_total,
        net_collected=net_collected,
        total_transactions=int(row.total_tx or 0),
        success_count=int(row.success_count or 0),
        pending_count=int(row.pending_count or 0),
        failed_count=int(row.failed_count or 0),
        refund_pending_count=int(row.refund_pending_count or 0),
        refunded_count=int(row.refunded_count or 0),
        review_count=int(row.review_count or 0),
    )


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

    total = filtered_q.count()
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
    pending_rows = (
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
    updated = 0
    for att in pending_rows:
        before_status = att.status
        before_ref_status = att.refund_status
        _reconcile_locked_attempt(db, att, actor_user_id=current_admin.id)
        if att.status != before_status or att.refund_status != before_ref_status:
            updated += 1

    db.commit()
    _flush_whatsapp_events(db)
    return AdminPaymentBulkSyncResponse(
        checked=len(pending_rows),
        updated=updated,
        message=f"Synced {len(pending_rows)} pending Cashfree record(s); {updated} updated.",
    )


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

    def _safe_csv(v: Any) -> str:
        s = "" if v is None else str(v)
        return ("'" + s) if s.startswith(("=", "+", "-", "@")) else s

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
