"""
Cashfree Payment Links Service for Corporate & Government Bulk Invoices.
Handles:
- Authoritative amount validation & active link reuse/rotation
- Real-time Cashfree hosted payment link generation with locked amount
- Automatic invoice settlement & CorporatePayment creation on payment completion
- Webhook (PAYMENT_LINK_EVENT) + Return URL verification + Admin reconciliation & refunds
- Dedicated Track Payments -> Corporate Ledger queries & CSV export
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import threading
import uuid
import weakref
from datetime import datetime, time, timedelta, timezone, date
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import case, func, or_
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from backend.app.config import settings
from backend.app.core.crypto_vault import decrypt_vault_text
from backend.app.core.db import SessionLocal
from backend.app.models.corporate_billing import (
    CorporateCamp,
    CorporateCompany,
    CorporateInvoice,
    CorporatePayment,
    CorporatePaymentLink,
    InvoiceStatusEnum,
)
from backend.app.models.user import User
from backend.app.schemas.corporate_billing import CorporatePaymentLinkResponse
from backend.app.schemas.payment import (
    AdminCorporatePaymentItem,
    AdminCorporatePaymentListResponse,
    AdminCorporatePaymentSummary,
    AdminPaymentBulkSyncResponse,
    CashfreeRefundRequest,
)
from backend.app.services import audit_service, cashfree_gateway

logger = logging.getLogger("akriti.corporate_payment")
IST = ZoneInfo("Asia/Kolkata")


def _q2(val: Any) -> Decimal:
    return Decimal(str(val or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive timestamps (e.g., from SQLite) to UTC-aware datetimes."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _extract_customer_phone(company: Optional[CorporateCompany]) -> str:
    if not company:
        return "9999999999"
    raw = decrypt_vault_text(company.phone) or ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) >= 10:
        return digits[-10:]
    return "9999999999"


def _cashfree_env_label() -> str:
    return "sandbox" if "sandbox" in (settings.CASHFREE_ENV or "").lower() else "production"


def _to_link_response(
    link_row: CorporatePaymentLink,
    invoice: Optional[CorporateInvoice] = None,
    company: Optional[CorporateCompany] = None,
    *,
    reused: bool = False,
    message: Optional[str] = None,
) -> CorporatePaymentLinkResponse:
    inv = invoice or link_row.invoice
    comp = company or link_row.company or (inv.company if inv else None)
    return CorporatePaymentLinkResponse(
        id=link_row.id,
        invoice_id=link_row.invoice_id,
        invoice_number=inv.invoice_number if inv else None,
        invoice_status=inv.status if inv else None,
        invoice_grand_total=_q2(inv.grand_total) if inv else None,
        invoice_outstanding_amount=_q2(inv.outstanding_amount) if inv else None,
        company_id=link_row.company_id,
        company_name=comp.company_name if comp else None,
        recipient_email=link_row.recipient_email,
        cashfree_env=_cashfree_env_label(),
        link_id=link_row.link_id,
        cf_link_id=link_row.cf_link_id,
        link_url=link_row.link_url,
        amount=_q2(link_row.amount),
        amount_paid=_q2(link_row.amount_paid),
        currency=link_row.currency or "INR",
        status=link_row.status,
        gateway_status=link_row.gateway_status,
        cashfree_order_id=link_row.cashfree_order_id,
        cf_payment_id=link_row.cf_payment_id,
        bank_reference=link_row.bank_reference,
        payment_method=link_row.payment_method,
        corporate_payment_id=link_row.corporate_payment_id,
        refund_id=link_row.refund_id,
        refund_status=link_row.refund_status,
        refund_amount=_q2(link_row.refund_amount) if link_row.refund_amount is not None else None,
        refund_reason=link_row.refund_reason,
        expires_at=link_row.expires_at,
        paid_at=link_row.paid_at,
        last_verified_at=link_row.last_verified_at,
        created_at=link_row.created_at,
        reused=reused,
        message=message,
    )


def _apply_corporate_link_payment_locked(
    db: Session,
    link_row: CorporatePaymentLink,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
    source: str = "reconcile",
) -> Optional[CorporatePayment]:
    """Idempotently credit a PAID Cashfree payment link onto its CorporateInvoice."""
    if link_row.status not in ("PAID", "PARTIALLY_PAID") or link_row.corporate_payment_id is not None:
        return link_row.corporate_payment

    invoice = (
        db.query(CorporateInvoice)
        .filter(CorporateInvoice.id == link_row.invoice_id)
        .with_for_update()
        .first()
    )
    if not invoice or invoice.status == InvoiceStatusEnum.cancelled.value:
        return None

    outstanding = _q2(invoice.outstanding_amount)
    if outstanding <= Decimal("0.00"):
        return None

    gw_paid = _q2(link_row.amount_paid if _q2(link_row.amount_paid) > Decimal("0.00") else link_row.amount)
    if gw_paid <= Decimal("0.00"):
        return None

    credit_amt = min(outstanding, gw_paid)
    paid_dt = link_row.paid_at or datetime.now(timezone.utc)
    pay_date_ist = paid_dt.astimezone(IST).date() if paid_dt.tzinfo else date.today()
    tx_ref = link_row.cf_payment_id or link_row.cashfree_order_id or link_row.link_id

    note_parts = [f"Cashfree Payment Link ({link_row.link_id})"]
    if link_row.bank_reference:
        note_parts.append(f"UTR: {link_row.bank_reference}")
    if gw_paid > outstanding:
        note_parts.append(f"Gateway paid INR {gw_paid} (excess INR {_q2(gw_paid - outstanding)})")
    note_parts.append(f"Synced via {source}")

    corp_payment = CorporatePayment(
        invoice_id=invoice.id,
        amount=credit_amt,
        payment_date=pay_date_ist,
        payment_mode="upi",
        transaction_reference=str(tx_ref)[:100],
        bank_name=(link_row.payment_method or "Cashfree Gateway")[:100],
        notes=" | ".join(note_parts),
        recorded_by=actor_user_id or link_row.created_by or invoice.created_by,
    )
    db.add(corp_payment)
    db.flush()

    new_paid = _q2(_q2(invoice.paid_amount) + credit_amt)
    new_outstanding = max(Decimal("0.00"), _q2(_q2(invoice.grand_total) - new_paid))
    invoice.paid_amount = new_paid
    invoice.outstanding_amount = new_outstanding
    invoice.status = (
        InvoiceStatusEnum.paid.value
        if new_outstanding == Decimal("0.00")
        else InvoiceStatusEnum.partially_paid.value
    )
    invoice.updated_at = datetime.now(timezone.utc)

    link_row.corporate_payment_id = corp_payment.id
    link_row.updated_at = datetime.now(timezone.utc)

    audit_service.log(
        db,
        "corporate_invoice.cashfree_payment_received",
        actor_user_id=actor_user_id or link_row.created_by or invoice.created_by,
        entity_type="corporate_invoice",
        entity_id=invoice.id,
        after={
            "invoice_number": invoice.invoice_number,
            "link_id": link_row.link_id,
            "cashfree_order_id": link_row.cashfree_order_id,
            "cf_payment_id": link_row.cf_payment_id,
            "bank_reference": link_row.bank_reference,
            "amount_credited": str(credit_amt),
            "new_outstanding": str(new_outstanding),
            "invoice_status": invoice.status,
            "source": source,
        },
    )
    from backend.app.services import corporate_email_service
    corporate_email_service.queue_corporate_payment_receipt_email(
        db,
        invoice_id=invoice.id,
        payment_id=corp_payment.id,
        recipient_override=link_row.recipient_email,
        link_id=link_row.link_id,
        cashfree_order_id=link_row.cashfree_order_id,
        cf_payment_id=link_row.cf_payment_id,
        bank_reference=link_row.bank_reference,
        payment_method=link_row.payment_method,
        actor_user_id=actor_user_id or link_row.created_by or invoice.created_by,
    )
    return corp_payment


def _hydrate_link_order_payment_details(link_row: CorporatePaymentLink) -> None:
    """Query Cashfree link orders + order payments to capture cf_payment_id & UTR bank reference."""
    try:
        orders = cashfree_gateway.get_payment_link_orders(link_row.link_id)
    except cashfree_gateway.CashfreeGatewayError:
        return

    if not orders:
        return

    paid_order = next(
        (o for o in orders if str(o.get("order_status") or "").upper() == "PAID"),
        orders[0],
    )
    order_id = str(paid_order.get("order_id") or "").strip()
    if order_id:
        link_row.cashfree_order_id = order_id

    if order_id:
        try:
            payments = cashfree_gateway.get_order_payments(order_id)
        except cashfree_gateway.CashfreeGatewayError:
            payments = []

        success_tx = next(
            (p for p in payments if str(p.get("payment_status") or "").upper() == "SUCCESS"),
            None,
        )
        if success_tx:
            link_row.cf_payment_id = str(success_tx.get("cf_payment_id") or link_row.cf_payment_id or "") or None
            link_row.bank_reference = str(success_tx.get("bank_reference") or link_row.bank_reference or "") or None
            link_row.payment_method = str(
                success_tx.get("payment_group") or link_row.payment_method or "cashfree"
            )[:40]
            raw_pt = success_tx.get("payment_time")
            if raw_pt and not link_row.paid_at:
                try:
                    link_row.paid_at = datetime.fromisoformat(str(raw_pt).replace("Z", "+00:00"))
                except ValueError:
                    pass
            if _q2(link_row.amount_paid) <= Decimal("0.00"):
                link_row.amount_paid = _q2(success_tx.get("payment_amount") or link_row.amount)


def _rebalance_invoice_for_refund_locked(
    db: Session,
    invoice: Optional[CorporateInvoice],
    refund_amt: Decimal,
    *,
    deduct: bool,
    refund_reason: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    r_status: Optional[str] = None,
) -> Optional[CorporateInvoice]:
    """
    Adjust CorporateInvoice paid/outstanding/status when a corporate refund is deducted or restored.
    A full refund (remaining paid == 0.00) cancels the corporate invoice automatically with reason;
    a partial refund keeps the invoice in partially_paid with remaining outstanding balance.
    """
    if not invoice:
        return None
    if deduct and invoice.status == InvoiceStatusEnum.cancelled.value:
        return invoice

    prev_paid = _q2(invoice.paid_amount)
    grand_tot = _q2(invoice.grand_total)
    now = datetime.now(timezone.utc)

    if deduct:
        delta = min(prev_paid, _q2(refund_amt))
        new_paid = max(Decimal("0.00"), _q2(prev_paid - delta))
        if new_paid == Decimal("0.00"):
            # Full refund -> cancel corporate invoice immediately & zero outstanding due
            invoice.paid_amount = Decimal("0.00")
            invoice.outstanding_amount = Decimal("0.00")
            invoice.status = InvoiceStatusEnum.cancelled.value
            invoice.cancelled_by = invoice.cancelled_by or actor_user_id or invoice.created_by
            invoice.cancelled_at = invoice.cancelled_at or now
            prefix = "Full Refunded" if str(r_status or "").upper() == "SUCCESS" else "Full Refund Initiated"
            reason_clean = (refund_reason or "").strip() or "Full payment refunded"
            invoice.cancellation_reason = f"{prefix}: {reason_clean}"[:500]
        else:
            new_out = max(Decimal("0.00"), _q2(grand_tot - new_paid))
            invoice.paid_amount = new_paid
            invoice.outstanding_amount = new_out
            invoice.status = InvoiceStatusEnum.partially_paid.value
    else:
        room = max(Decimal("0.00"), _q2(grand_tot - prev_paid))
        delta = min(room, _q2(refund_amt))
        new_paid = min(grand_tot, _q2(prev_paid + delta)) if grand_tot > Decimal("0.00") else _q2(prev_paid + delta)
        new_out = max(Decimal("0.00"), _q2(grand_tot - new_paid))
        invoice.paid_amount = new_paid
        invoice.outstanding_amount = new_out
        if new_out == Decimal("0.00") and new_paid > Decimal("0.00"):
            invoice.status = InvoiceStatusEnum.paid.value
        elif new_paid == Decimal("0.00"):
            invoice.status = InvoiceStatusEnum.issued.value
        else:
            invoice.status = InvoiceStatusEnum.partially_paid.value
        # Undo auto-cancellation when a full refund attempt fails/cancels
        invoice.cancelled_by = None
        invoice.cancelled_at = None
        invoice.cancellation_reason = None

    invoice.updated_at = now
    return invoice


def _queue_corporate_refund_whatsapp(
    db: Session,
    link_row: CorporatePaymentLink,
    invoice: Optional[CorporateInvoice],
    *,
    refund_status: str,
    refund_amount: Any,
    refund_id: Optional[str] = None,
    bank_reference: Optional[str] = None,
    refund_reason: Optional[str] = None,
) -> None:
    """Queue durable corporate refund WhatsApp alert for company phone if configured."""
    company = getattr(invoice, "company", None) if invoice else None
    if company is None and link_row.company_id:
        company = db.query(CorporateCompany).filter(CorporateCompany.id == link_row.company_id).first()
    if not company:
        return
    raw_phone = company.phone or company.alternate_phone
    clean_mobile = "".join(filter(str.isdigit, str(raw_phone or "")))
    if not clean_mobile:
        return
    from backend.app.services import payment_service
    payment_service._queue_whatsapp_event(
        db,
        "corporate_refund_update",
        clean_mobile,
        {
            "link_id": link_row.link_id,
            "invoice_number": invoice.invoice_number if invoice else "INVOICE",
            "company_name": company.company_name or "Corporate Client",
            "mobile": clean_mobile,
            "refund_amount": float(refund_amount or 0),
            "refund_status": refund_status,
            "refund_id": refund_id or link_row.refund_id,
            "bank_reference": bank_reference,
            "refund_reason": refund_reason or link_row.refund_reason,
        },
    )


def pop_corporate_refund_whatsapp(db: Session) -> list:
    return list(db.info.pop("_corp_refund_wa_events", None) or [])


def flush_corporate_refund_whatsapp(db: Session) -> None:
    from backend.app.services import payment_service
    events = pop_corporate_refund_whatsapp(db)
    if events:
        payment_service._WHATSAPP_EXECUTOR.submit(payment_service._dispatch_whatsapp_events_list, events)
    payment_service._flush_whatsapp_events(db)


def apply_corporate_refund_status_locked(
    db: Session,
    link_row: CorporatePaymentLink,
    *,
    r_status: str,
    refund_id: Optional[str] = None,
    cf_refund_id: Optional[str] = None,
    refund_amount: Optional[Any] = None,
    refund_arn: Optional[str] = None,
    refund_reason: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    source: str = "webhook",
) -> None:
    """Apply authoritative Cashfree refund status to a CorporatePaymentLink & rebalance invoice + queue email."""
    norm_status = str(r_status or "").strip().upper()
    prior_status = link_row.status
    prior_refund_status = str(link_row.refund_status or "").strip().upper()
    already_deducted = (prior_status == "REFUNDED") or (
        prior_status == "REFUND_PENDING" and prior_refund_status != "INITIATING"
    )
    if norm_status == "SUCCESS" and prior_status == "REFUNDED" and prior_refund_status == "SUCCESS":
        return
    if norm_status:
        link_row.refund_status = norm_status
    if refund_id and not link_row.refund_id:
        link_row.refund_id = str(refund_id)[:64]
    if cf_refund_id:
        link_row.cf_refund_id = str(cf_refund_id)[:64]

    eff_amt = _q2(refund_amount) if refund_amount is not None and _q2(refund_amount) > Decimal("0.00") else _q2(
        link_row.refund_amount if link_row.refund_amount is not None else (link_row.amount_paid or link_row.amount)
    )
    if eff_amt > Decimal("0.00") and link_row.refund_amount is None:
        link_row.refund_amount = eff_amt
    if refund_reason and not link_row.refund_reason:
        link_row.refund_reason = str(refund_reason)[:255]

    invoice = (
        db.query(CorporateInvoice)
        .filter(CorporateInvoice.id == link_row.invoice_id)
        .with_for_update()
        .first()
    )
    actor_id = actor_user_id or link_row.created_by or (invoice.created_by if invoice else None)
    from backend.app.services import corporate_email_service

    if norm_status == "SUCCESS" and prior_status in ("PAID", "REFUND_PENDING", "REFUNDED"):
        if not already_deducted:
            _rebalance_invoice_for_refund_locked(
                db,
                invoice,
                eff_amt,
                deduct=True,
                refund_reason=link_row.refund_reason,
                actor_user_id=actor_id,
                r_status=norm_status,
            )
        elif invoice and invoice.status == InvoiceStatusEnum.cancelled.value and invoice.cancellation_reason and invoice.cancellation_reason.startswith("Full Refund Initiated:"):
            reason_clean = (link_row.refund_reason or "").strip() or "Full payment refunded"
            invoice.cancellation_reason = f"Full Refunded: {reason_clean}"[:500]
            invoice.updated_at = datetime.now(timezone.utc)
        link_row.status = "REFUNDED"
        link_row.updated_at = datetime.now(timezone.utc)
        audit_service.log_synchronous(
            db,
            "corporate_invoice.cashfree_refund_succeeded",
            actor_user_id=actor_id,
            entity_type="corporate_payment_link",
            entity_id=link_row.id,
            after={
                "invoice_id": str(link_row.invoice_id),
                "link_id": link_row.link_id,
                "refund_id": link_row.refund_id,
                "cf_refund_id": link_row.cf_refund_id,
                "refund_amount": str(eff_amt),
                "refund_arn": refund_arn,
                "invoice_status": invoice.status if invoice else None,
                "source": source,
            },
        )
        corporate_email_service.queue_corporate_refund_email(
            db,
            link_record_id=link_row.id,
            stage="success",
            refund_id=link_row.refund_id,
            cf_refund_id=link_row.cf_refund_id,
            refund_status=norm_status,
            refund_amount=eff_amt,
            refund_reason=link_row.refund_reason,
            bank_reference=refund_arn,
            actor_user_id=actor_id,
        )
        _queue_corporate_refund_whatsapp(
            db, link_row, invoice,
            refund_status=norm_status, refund_amount=eff_amt,
            refund_id=link_row.refund_id, bank_reference=refund_arn,
        )
    elif norm_status in ("FAILED", "CANCELLED") and prior_status in ("REFUND_PENDING", "PAID"):
        was_pending = already_deducted and prior_status == "REFUND_PENDING"
        if was_pending:
            _rebalance_invoice_for_refund_locked(
                db, invoice, eff_amt, deduct=False, actor_user_id=actor_id
            )
        link_row.status = "PAID"
        link_row.updated_at = datetime.now(timezone.utc)
        audit_service.log_synchronous(
            db,
            "corporate_invoice.cashfree_refund_failed",
            actor_user_id=actor_id,
            entity_type="corporate_payment_link",
            entity_id=link_row.id,
            after={
                "invoice_id": str(link_row.invoice_id),
                "link_id": link_row.link_id,
                "refund_id": link_row.refund_id,
                "cf_refund_id": link_row.cf_refund_id,
                "refund_amount": str(eff_amt),
                "refund_status": norm_status,
                "balance_restored": was_pending,
                "source": source,
            },
        )
        corporate_email_service.queue_corporate_refund_email(
            db,
            link_record_id=link_row.id,
            stage="failed",
            refund_id=link_row.refund_id,
            cf_refund_id=link_row.cf_refund_id,
            refund_status=norm_status,
            refund_amount=eff_amt,
            refund_reason=link_row.refund_reason,
            bank_reference=refund_arn,
            actor_user_id=actor_id,
        )
        _queue_corporate_refund_whatsapp(
            db, link_row, invoice,
            refund_status=norm_status, refund_amount=eff_amt,
            refund_id=link_row.refund_id, bank_reference=refund_arn,
        )
    elif norm_status in ("PENDING", "ONHOLD") and link_row.status == "PAID":
        _rebalance_invoice_for_refund_locked(
            db,
            invoice,
            eff_amt,
            deduct=True,
            refund_reason=link_row.refund_reason,
            actor_user_id=actor_id,
            r_status=norm_status,
        )
        link_row.status = "REFUND_PENDING"
        link_row.updated_at = datetime.now(timezone.utc)
        corporate_email_service.queue_corporate_refund_email(
            db,
            link_record_id=link_row.id,
            stage="initiated",
            refund_id=link_row.refund_id,
            cf_refund_id=link_row.cf_refund_id,
            refund_status=norm_status,
            refund_amount=eff_amt,
            refund_reason=link_row.refund_reason,
            bank_reference=refund_arn,
            actor_user_id=actor_id,
        )


def reconcile_corporate_link_locked(
    db: Session,
    link_row: CorporatePaymentLink,
    *,
    actor_user_id: Optional[uuid.UUID] = None,
) -> CorporatePaymentLink:
    """Pull authoritative payment link / refund truth from Cashfree and apply invoice credit if paid."""
    if not settings.cashfree_configured:
        return link_row

    now = datetime.now(timezone.utc)

    if link_row.status == "REFUND_PENDING":
        if not link_row.cashfree_order_id:
            _hydrate_link_order_payment_details(link_row)
        if not link_row.cashfree_order_id:
            return link_row
        try:
            refunds = cashfree_gateway.get_refunds(link_row.cashfree_order_id)
        except cashfree_gateway.CashfreeGatewayError:
            link_row.last_verified_at = now
            return link_row
        link_row.last_verified_at = now
        matched = next(
            (
                r for r in refunds
                if (link_row.refund_id and r.get("refund_id") == link_row.refund_id)
                or (link_row.cf_refund_id and str(r.get("cf_refund_id") or "") == str(link_row.cf_refund_id))
            ),
            refunds[0] if (refunds and not link_row.refund_id and not link_row.cf_refund_id) else None,
        )
        if matched:
            r_status = str(matched.get("refund_status") or "").upper()
            r_arn = str(matched.get("refund_arn") or matched.get("bank_reference") or "") or None
            apply_corporate_refund_status_locked(
                db,
                link_row,
                r_status=r_status,
                refund_id=matched.get("refund_id"),
                cf_refund_id=matched.get("cf_refund_id"),
                refund_amount=matched.get("refund_amount"),
                refund_arn=r_arn,
                actor_user_id=actor_user_id,
                source="gateway_reconcile",
            )
        return link_row

    if link_row.status not in ("ACTIVE", "PARTIALLY_PAID", "PAID"):
        return link_row

    if link_row.status == "PAID" and link_row.cf_payment_id and link_row.corporate_payment_id:
        return link_row

    try:
        gw_link = cashfree_gateway.get_payment_link(link_row.link_id)
    except cashfree_gateway.CashfreeGatewayError as exc:
        logger.warning("Corporate link reconcile deferred for %s: %s", link_row.link_id, exc.message)
        link_row.last_verified_at = now
        return link_row

    link_row.last_verified_at = now
    gw_status = str(gw_link.get("link_status") or "").upper()
    if gw_status:
        link_row.gateway_status = gw_status

    if gw_link.get("cf_link_id"):
        link_row.cf_link_id = str(gw_link.get("cf_link_id"))

    gw_amt_paid = _q2(gw_link.get("link_amount_paid") or 0)
    if gw_amt_paid > Decimal("0.00"):
        link_row.amount_paid = gw_amt_paid

    if gw_status == "PAID" or gw_amt_paid > Decimal("0.00"):
        _hydrate_link_order_payment_details(link_row)
        link_row.status = "PAID" if (gw_status == "PAID" or gw_amt_paid >= _q2(link_row.amount)) else "PARTIALLY_PAID"
        if not link_row.paid_at:
            link_row.paid_at = now
        _apply_corporate_link_payment_locked(db, link_row, actor_user_id=actor_user_id, source="gateway_reconcile")
    elif gw_status in ("EXPIRED", "CANCELLED", "TERMINATED"):
        link_row.status = "EXPIRED" if gw_status == "EXPIRED" else "CANCELLED"

    return link_row


def get_latest_active_link_for_invoice(
    db: Session,
    invoice_id: uuid.UUID,
    *,
    reconcile: bool = False,
    actor_user_id: Optional[uuid.UUID] = None,
) -> Optional[CorporatePaymentLink]:
    link_row = (
        db.query(CorporatePaymentLink)
        .filter(
            CorporatePaymentLink.invoice_id == invoice_id,
            CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")),
        )
        .order_by(CorporatePaymentLink.created_at.desc())
        .first()
    )
    if not link_row:
        return None
    if reconcile and settings.cashfree_configured:
        reconcile_corporate_link_locked(db, link_row, actor_user_id=actor_user_id)
        db.commit()
        from backend.app.services import corporate_email_service
        corporate_email_service.flush_all_corporate_emails(db)
        db.refresh(link_row)
        if link_row.status not in ("ACTIVE", "PARTIALLY_PAID"):
            return None
    now = datetime.now(timezone.utc)
    if link_row.expires_at and _as_utc(link_row.expires_at) <= now:
        return None
    return link_row


def create_or_reuse_corporate_payment_link(
    db: Session,
    invoice_id: uuid.UUID,
    *,
    amount: Optional[Decimal] = None,
    recipient_email: Optional[str] = None,
    current_user: User,
) -> CorporatePaymentLinkResponse:
    """
    Create or reuse an active Cashfree Payment Link locked to a specific Corporate Invoice payable amount.
    Prevents duplicate active links when amount and validity match.
    """
    if not settings.cashfree_configured:
        raise HTTPException(
            status_code=503,
            detail="Cashfree payment gateway is not configured in .env.",
        )

    invoice = (
        db.query(CorporateInvoice)
        .options(selectinload(CorporateInvoice.company), selectinload(CorporateInvoice.camp))
        .filter(CorporateInvoice.id == invoice_id)
        .with_for_update()
        .first()
    )
    if not invoice:
        raise HTTPException(status_code=404, detail="Corporate invoice not found")

    if invoice.status == InvoiceStatusEnum.draft.value:
        raise HTTPException(status_code=400, detail="Issue the draft invoice before generating a Cashfree payment link.")
    if invoice.status == InvoiceStatusEnum.cancelled.value:
        raise HTTPException(status_code=400, detail="Cannot create a payment link for a cancelled invoice.")

    # Check any active links first against Cashfree so recently-completed payments credit immediately
    existing_links = (
        db.query(CorporatePaymentLink)
        .filter(
            CorporatePaymentLink.invoice_id == invoice.id,
            CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")),
        )
        .order_by(CorporatePaymentLink.created_at.desc())
        .with_for_update()
        .all()
    )
    for ex in existing_links:
        reconcile_corporate_link_locked(db, ex, actor_user_id=current_user.id)

    db.flush()
    db.refresh(invoice)
    outstanding = _q2(invoice.outstanding_amount)
    if outstanding <= Decimal("0.00") or invoice.status == InvoiceStatusEnum.paid.value:
        db.commit()
        from backend.app.services import corporate_email_service
        corporate_email_service.flush_all_corporate_emails(db)
        raise HTTPException(status_code=409, detail="This corporate invoice has already been paid in full.")

    target_amt = _q2(amount) if amount is not None else outstanding
    if target_amt <= Decimal("0.00") or target_amt > outstanding:
        raise HTTPException(
            status_code=400,
            detail=f"Payment link amount must be between ₹0.01 and outstanding balance ₹{outstanding}.",
        )

    now = datetime.now(timezone.utc)
    reusable = next(
        (
            ex for ex in existing_links
            if ex.status == "ACTIVE"
            and _q2(ex.amount) == target_amt
            and (not ex.expires_at or _as_utc(ex.expires_at) > now + timedelta(minutes=10))
        ),
        None,
    )
    if reusable:
        if recipient_email and reusable.recipient_email != recipient_email:
            reusable.recipient_email = recipient_email
        db.commit()
        from backend.app.services import corporate_email_service
        corporate_email_service.flush_all_corporate_emails(db)
        db.refresh(reusable)
        return _to_link_response(
            reusable,
            invoice=invoice,
            company=invoice.company,
            reused=True,
            message="Reused active Cashfree payment link.",
        )

    # Rotate older active links ONLY if gateway confirms cancellation cleanly (prevents dual active links)
    for ex in existing_links:
        if ex.status == "ACTIVE":
            try:
                cashfree_gateway.cancel_payment_link(
                    ex.link_id,
                    idempotency_key=f"cbl-cancel-{ex.id}-{int((target_amt * 100).to_integral_value())}",
                )
            except cashfree_gateway.CashfreeGatewayError as exc:
                db.commit()
                raise HTTPException(
                    status_code=409,
                    detail=f"Unable to cancel existing active Cashfree link ({ex.link_id}): {exc.message}. Sync status before creating a new link.",
                ) from exc
            ex.status = "CANCELLED"
            ex.gateway_status = "CANCELLED"

    comp = invoice.company
    cust_email = (recipient_email or (comp.email if comp else None) or settings.MAIL_FROM or "accounts@akritidc.in").strip()
    cust_name = (comp.contact_person if comp and comp.contact_person else None) or (comp.company_name if comp else "Corporate Client")
    cust_phone = _extract_customer_phone(comp)

    link_id = f"CBL_{invoice.id.hex[:8].upper()}_{uuid.uuid4().hex[:14].upper()}"

    # Valid expiry up to due date (min 7 days, max 30 days)
    min_exp = now + timedelta(days=7)
    max_exp = now + timedelta(days=30)
    if invoice.due_date:
        due_dt_utc = datetime.combine(invoice.due_date, time(23, 59, 0), tzinfo=IST).astimezone(timezone.utc)
        exp_dt = max(min_exp, min(max_exp, due_dt_utc))
    else:
        exp_dt = min_exp
    expiry_iso = exp_dt.astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30")

    notify_url = (settings.CASHFREE_WEBHOOK_URL or "").strip() or None

    purpose = f"Invoice {invoice.invoice_number or 'Corporate Bill'} - {comp.company_name if comp else 'PATHLAB'}"
    try:
        gw_res = cashfree_gateway.create_payment_link(
            link_id=link_id,
            link_amount=float(target_amt),
            currency="INR",
            customer_name=cust_name,
            customer_email=cust_email,
            customer_phone=cust_phone,
            link_purpose=purpose,
            expiry_iso=expiry_iso,
            return_url=None,
            notify_url=notify_url,
            idempotency_key=f"cbl-create-{link_id}",
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=f"Cashfree Payment Link failed: {exc.message}")

    link_url = str(gw_res.get("link_url") or "").strip()
    if not link_url:
        db.rollback()
        raise HTTPException(status_code=502, detail="Cashfree did not return a payment link URL.")

    link_row = CorporatePaymentLink(
        invoice_id=invoice.id,
        company_id=invoice.company_id,
        created_by=current_user.id,
        provider="cashfree",
        link_id=link_id,
        cf_link_id=str(gw_res.get("cf_link_id") or "") or None,
        link_url=link_url,
        amount=target_amt,
        amount_paid=Decimal("0.00"),
        currency=str(gw_res.get("link_currency") or "INR"),
        status=str(gw_res.get("link_status") or "ACTIVE").upper(),
        gateway_status=str(gw_res.get("link_status") or "ACTIVE").upper(),
        recipient_email=cust_email,
        expires_at=exp_dt,
        last_verified_at=now,
    )
    db.add(link_row)
    db.flush()

    audit_service.log(
        db,
        "corporate_invoice.payment_link_created",
        actor_user_id=current_user.id,
        entity_type="corporate_payment_link",
        entity_id=link_row.id,
        after={
            "invoice_id": str(invoice.id),
            "invoice_number": invoice.invoice_number,
            "link_id": link_id,
            "amount": str(target_amt),
            "recipient_email": cust_email,
        },
    )
    db.commit()
    db.refresh(link_row)
    return _to_link_response(
        link_row,
        invoice=invoice,
        company=comp,
        reused=False,
        message="Live Cashfree payment link created.",
    )


def _lock_invoice_then_link(
    db: Session,
    *,
    link_record_id: Optional[uuid.UUID] = None,
    link_id: Optional[str] = None,
    cf_link_id: Optional[str] = None,
) -> Optional[CorporatePaymentLink]:
    """Acquire row locks in canonical Invoice -> Link order to prevent multi-tx deadlocks (40P01)."""
    peek_q = db.query(CorporatePaymentLink.id, CorporatePaymentLink.invoice_id)
    if link_record_id is not None:
        peek = peek_q.filter(CorporatePaymentLink.id == link_record_id).first()
    elif link_id:
        peek = peek_q.filter(CorporatePaymentLink.link_id == link_id).first()
    elif cf_link_id:
        peek = peek_q.filter(CorporatePaymentLink.cf_link_id == cf_link_id).first()
    else:
        return None
    if not peek:
        return None
    if peek.invoice_id is not None:
        db.query(CorporateInvoice).filter(CorporateInvoice.id == peek.invoice_id).with_for_update().first()
    return (
        db.query(CorporatePaymentLink)
        .options(selectinload(CorporatePaymentLink.invoice), selectinload(CorporatePaymentLink.company))
        .filter(CorporatePaymentLink.id == peek.id)
        .with_for_update()
        .first()
    )


def reconcile_corporate_link_by_id(
    db: Session,
    link_record_id: uuid.UUID,
    current_admin: User,
) -> CorporatePaymentLinkResponse:
    link_row = _lock_invoice_then_link(db, link_record_id=link_record_id)
    if not link_row:
        raise HTTPException(status_code=404, detail="Corporate payment link not found")
    reconcile_corporate_link_locked(db, link_row, actor_user_id=current_admin.id)
    db.commit()
    from backend.app.services import corporate_email_service
    corporate_email_service.flush_all_corporate_emails(db)
    db.refresh(link_row)
    return _to_link_response(link_row, reused=True)


def cancel_corporate_payment_link(
    db: Session,
    link_record_id: uuid.UUID,
    current_admin: User,
) -> CorporatePaymentLinkResponse:
    link_row = _lock_invoice_then_link(db, link_record_id=link_record_id)
    if not link_row:
        raise HTTPException(status_code=404, detail="Corporate payment link not found")

    if link_row.status == "PAID":
        raise HTTPException(status_code=409, detail="Cannot cancel a payment link that has already been paid.")

    if link_row.status in ("ACTIVE", "PARTIALLY_PAID"):
        if settings.cashfree_configured:
            reconcile_corporate_link_locked(db, link_row, actor_user_id=current_admin.id)
            if link_row.status == "PAID":
                db.commit()
                from backend.app.services import corporate_email_service
                corporate_email_service.flush_all_corporate_emails(db)
                db.refresh(link_row)
                return _to_link_response(link_row, reused=True, message="Payment was already completed on Cashfree.")
            try:
                cashfree_gateway.cancel_payment_link(
                    link_row.link_id,
                    idempotency_key=f"cbl-cancel-{link_row.id}-{uuid.uuid4().hex[:6]}",
                )
            except cashfree_gateway.CashfreeGatewayError as exc:
                db.commit()
                raise HTTPException(status_code=409, detail=f"Unable to cancel Cashfree payment link: {exc.message}")
        link_row.status = "CANCELLED"
        link_row.gateway_status = "CANCELLED"
        audit_service.log(
            db,
            "corporate_invoice.payment_link_cancelled",
            actor_user_id=current_admin.id,
            entity_type="corporate_payment_link",
            entity_id=link_row.id,
            after={"link_id": link_row.link_id},
        )
        db.commit()
    return _to_link_response(link_row, reused=True, message="Cashfree payment link cancelled.")


def process_corporate_link_webhook_event(
    db: Session,
    payload: Dict[str, Any],
    *,
    auto_commit: bool = True,
) -> Dict[str, Any]:
    """Process Cashfree PAYMENT_LINK_EVENT webhook idempotently and credit linked invoice."""
    data = payload.get("data") or {}
    link_id = str(data.get("link_id") or "").strip()
    cf_link_id = str(data.get("cf_link_id") or "").strip() or None
    link_status = str(data.get("link_status") or "").upper()
    order = data.get("order") or {}
    order_id = str(order.get("order_id") or "").strip() or None
    txn_id = str(order.get("transaction_id") or "").strip() or None

    if not link_id and not cf_link_id:
        return {"status": "ignored_missing_link_id"}

    link_row = _lock_invoice_then_link(db, link_id=link_id or None, cf_link_id=cf_link_id)

    if not link_row:
        return {"status": "unmatched", "link_id": link_id}

    # Currency verification
    wh_currency = str(data.get("link_currency") or order.get("order_currency") or "").strip().upper()
    expected_currency = str(link_row.currency or "INR").strip().upper()
    if wh_currency and wh_currency != expected_currency:
        logger.warning("Corporate link %s currency mismatch: expected %s got %s", link_row.link_id, expected_currency, wh_currency)
        return {"status": "rejected_currency_mismatch", "link_id": link_row.link_id, "link_status": link_row.status}

    # Never allow delayed PAYMENT_LINK_EVENT webhooks to overwrite refunded/refund-pending state back to PAID
    if link_row.status in ("REFUNDED", "REFUND_PENDING"):
        return {"status": "ignored_refund_state", "link_id": link_row.link_id, "link_status": link_row.status}

    now = datetime.now(timezone.utc)
    link_row.last_verified_at = now
    if cf_link_id:
        link_row.cf_link_id = cf_link_id
    if link_status:
        link_row.gateway_status = link_status
    if order_id:
        link_row.cashfree_order_id = order_id
    if txn_id and not link_row.cf_payment_id:
        link_row.cf_payment_id = txn_id

    amt_paid = _q2(data.get("link_amount_paid") or order.get("order_amount") or 0)
    if amt_paid > Decimal("0.00"):
        link_row.amount_paid = amt_paid

    if link_status in ("PAID", "PARTIALLY_PAID") or str(order.get("transaction_status") or "").upper() == "SUCCESS":
        if settings.cashfree_configured and (not link_row.bank_reference or not link_row.cf_payment_id):
            _hydrate_link_order_payment_details(link_row)
        link_row.status = "PAID" if (link_status == "PAID" or amt_paid >= _q2(link_row.amount)) else "PARTIALLY_PAID"
        if not link_row.paid_at:
            link_row.paid_at = now
        _apply_corporate_link_payment_locked(db, link_row, actor_user_id=link_row.created_by, source="webhook")
    elif link_status in ("EXPIRED", "CANCELLED", "TERMINATED") and link_row.status != "PAID":
        link_row.status = "EXPIRED" if link_status == "EXPIRED" else "CANCELLED"

    if auto_commit:
        db.commit()
        if not db.info.get("_defer_notifications"):
            from backend.app.services import corporate_email_service
            corporate_email_service.flush_all_corporate_emails(db)
        db.refresh(link_row)
    else:
        db.flush()
    return {"status": "processed", "link_id": link_row.link_id, "link_status": link_row.status}


def initiate_corporate_refund(
    db: Session,
    link_record_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    current_admin: User,
) -> CorporatePaymentLinkResponse:
    """Admin-only refund for a PAID Corporate Cashfree payment link."""
    link_row = _lock_invoice_then_link(db, link_record_id=link_record_id)
    if not link_row:
        raise HTTPException(status_code=404, detail="Corporate payment link record not found")

    if link_row.status in ("REFUND_PENDING", "REFUNDED"):
        raise HTTPException(status_code=409, detail=f"Refund already in state {link_row.status}")
    if link_row.status != "PAID":
        raise HTTPException(status_code=409, detail="Only PAID corporate payment links can be refunded")

    if not link_row.cashfree_order_id and settings.cashfree_configured:
        _hydrate_link_order_payment_details(link_row)

    if not link_row.cashfree_order_id:
        raise HTTPException(
            status_code=409,
            detail="Cashfree order_id not yet synced for this payment link. Click Sync first before refunding.",
        )

    base_amt = _q2(link_row.amount_paid if _q2(link_row.amount_paid) > Decimal("0.00") else link_row.amount)
    refund_amt = _q2(payload.refund_amount if payload.refund_amount is not None else base_amt)
    if refund_amt <= Decimal("0.00") or refund_amt > base_amt:
        raise HTTPException(status_code=400, detail="Refund amount must be > 0 and <= paid amount")

    refund_id = f"CREF_{link_row.link_id[-8:]}_{uuid.uuid4().hex[:10].upper()}"
    try:
        gw_ref = cashfree_gateway.create_refund(
            order_id=link_row.cashfree_order_id,
            refund_id=refund_id,
            refund_amount=float(refund_amt),
            refund_note=payload.refund_reason,
            idempotency_key=f"cref-{refund_id}",
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    link_row.refund_id = refund_id
    link_row.cf_refund_id = str(gw_ref.get("cf_refund_id") or "") or None
    link_row.refund_amount = refund_amt
    link_row.refund_reason = payload.refund_reason
    gw_ref_status = str(gw_ref.get("refund_status") or "PENDING").upper()
    gw_ref_arn = str(gw_ref.get("refund_arn") or gw_ref.get("bank_reference") or "") or None
    link_row.refund_status = gw_ref_status

    invoice = (
        db.query(CorporateInvoice)
        .filter(CorporateInvoice.id == link_row.invoice_id)
        .with_for_update()
        .first()
    )
    from backend.app.services import corporate_email_service

    if gw_ref_status in ("FAILED", "CANCELLED"):
        link_row.status = "PAID"
        audit_service.log(
            db,
            "corporate_invoice.cashfree_refund_failed",
            actor_user_id=current_admin.id,
            entity_type="corporate_payment_link",
            entity_id=link_row.id,
            after={
                "invoice_id": str(link_row.invoice_id),
                "link_id": link_row.link_id,
                "order_id": link_row.cashfree_order_id,
                "refund_id": refund_id,
                "refund_amount": str(refund_amt),
                "refund_status": gw_ref_status,
                "reason": payload.refund_reason,
                "balance_restored": False,
            },
        )
        corporate_email_service.queue_corporate_refund_email(
            db,
            link_record_id=link_row.id,
            stage="failed",
            refund_id=refund_id,
            cf_refund_id=link_row.cf_refund_id,
            refund_status=gw_ref_status,
            refund_amount=refund_amt,
            refund_reason=payload.refund_reason,
            bank_reference=gw_ref_arn,
            actor_user_id=current_admin.id,
        )
        db.commit()
        corporate_email_service.flush_all_corporate_emails(db)
        db.refresh(link_row)
        return _to_link_response(link_row, reused=True, message=f"Refund {gw_ref_status}.")

    link_row.status = "REFUNDED" if gw_ref_status == "SUCCESS" else "REFUND_PENDING"
    _rebalance_invoice_for_refund_locked(
        db,
        invoice,
        refund_amt,
        deduct=True,
        refund_reason=payload.refund_reason,
        actor_user_id=current_admin.id,
        r_status=gw_ref_status,
    )

    audit_service.log(
        db,
        "corporate_invoice.cashfree_refund_initiated",
        actor_user_id=current_admin.id,
        entity_type="corporate_payment_link",
        entity_id=link_row.id,
        after={
            "invoice_id": str(link_row.invoice_id),
            "link_id": link_row.link_id,
            "order_id": link_row.cashfree_order_id,
            "refund_id": refund_id,
            "cf_refund_id": link_row.cf_refund_id,
            "refund_amount": str(refund_amt),
            "refund_status": link_row.refund_status,
            "reason": payload.refund_reason,
        },
    )
    stage = "success" if gw_ref_status == "SUCCESS" else "initiated"
    corporate_email_service.queue_corporate_refund_email(
        db,
        link_record_id=link_row.id,
        stage=stage,
        refund_id=refund_id,
        cf_refund_id=link_row.cf_refund_id,
        refund_status=gw_ref_status,
        refund_amount=refund_amt,
        refund_reason=payload.refund_reason,
        bank_reference=gw_ref_arn,
        actor_user_id=current_admin.id,
    )
    _queue_corporate_refund_whatsapp(
        db, link_row, invoice,
        refund_status=gw_ref_status, refund_amount=refund_amt,
        refund_id=refund_id, bank_reference=gw_ref_arn, refund_reason=payload.refund_reason,
    )
    is_ref_pending = link_row.status == "REFUND_PENDING"
    db.commit()
    corporate_email_service.flush_all_corporate_emails(db)
    flush_corporate_refund_whatsapp(db)
    if is_ref_pending:
        try:
            from backend.app.services.payment_reconciler import wake_payment_reconciler
            wake_payment_reconciler()
        except Exception:
            pass
    db.refresh(link_row)
    return _to_link_response(link_row, reused=True, message=f"Refund {link_row.refund_status} initiated.")


_CORP_INV_LOCKS: Dict[str, threading.Lock] = {}
_CORP_INV_LOCKS_GUARD = threading.Lock()
_CORP_INV_ASYNC_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = weakref.WeakKeyDictionary()


def _get_corp_invoice_mutex(invoice_id: uuid.UUID) -> threading.Lock:
    key = str(invoice_id)
    with _CORP_INV_LOCKS_GUARD:
        lk = _CORP_INV_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _CORP_INV_LOCKS[key] = lk
        return lk


def _get_corp_invoice_async_lock(invoice_id: uuid.UUID) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    inv_key = str(invoice_id)
    with _CORP_INV_LOCKS_GUARD:
        loop_map = _CORP_INV_ASYNC_LOCKS.get(loop)
        if loop_map is None:
            loop_map = {}
            _CORP_INV_ASYNC_LOCKS[loop] = loop_map
        lk = loop_map.get(inv_key)
        if lk is None:
            lk = asyncio.Lock()
            loop_map[inv_key] = lk
        return lk


def _tx_corp_run(fn):
    with SessionLocal() as db:
        return fn(db)


async def acreate_or_reuse_corporate_payment_link(
    invoice_id: uuid.UUID,
    *,
    amount: Optional[Decimal] = None,
    recipient_email: Optional[str] = None,
    current_user: User,
) -> tuple[CorporatePaymentLinkResponse, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Async out-of-lock corporate link generator: serializes per-invoice rotation in memory,
    holds ZERO DB connections during Cashfree HTTP, and defers heavy PDF/email flush to BackgroundTasks.
    """
    if not settings.cashfree_configured:
        raise HTTPException(status_code=503, detail="Cashfree payment gateway is not configured in .env.")

    inv_lock = _get_corp_invoice_async_lock(invoice_id)
    async with inv_lock:
        return await _acreate_or_reuse_corporate_payment_link_inner(
            invoice_id,
            amount=amount,
            recipient_email=recipient_email,
            current_user=current_user,
        )


async def _acreate_or_reuse_corporate_payment_link_inner(
    invoice_id: uuid.UUID,
    *,
    amount: Optional[Decimal] = None,
    recipient_email: Optional[str] = None,
    current_user: User,
) -> tuple[CorporatePaymentLinkResponse, List[Dict[str, Any]], List[Dict[str, Any]]]:

    # Phase 1: check invoice + collect active links needing Cashfree reconciliation
    def _p1():
        with SessionLocal() as db:
            db.info["_defer_notifications"] = True
            inv = (
                db.query(CorporateInvoice)
                .options(selectinload(CorporateInvoice.company), selectinload(CorporateInvoice.camp))
                .filter(CorporateInvoice.id == invoice_id)
                .first()
            )
            if not inv:
                raise HTTPException(status_code=404, detail="Corporate invoice not found")
            if inv.status == InvoiceStatusEnum.draft.value:
                raise HTTPException(status_code=400, detail="Issue the draft invoice before generating a Cashfree payment link.")
            if inv.status == InvoiceStatusEnum.cancelled.value:
                raise HTTPException(status_code=400, detail="Cannot create a payment link for a cancelled invoice.")
            links = (
                db.query(CorporatePaymentLink)
                .filter(
                    CorporatePaymentLink.invoice_id == inv.id,
                    CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")),
                )
                .order_by(CorporatePaymentLink.created_at.desc())
                .all()
            )
            return [(l.id, l.link_id, l.status, l.cashfree_order_id) for l in links]

    active_list = await run_in_threadpool(_p1)
    all_rc: List[Dict[str, Any]] = []
    all_rf: List[Dict[str, Any]] = []
    # Reconcile active links OUTSIDE DB locks using async Cashfree client
    if active_list:
        for rec_id, lid, st, oid in active_list:
            try:
                gw_link = await cashfree_gateway.aget_payment_link(lid)
            except cashfree_gateway.CashfreeGatewayError:
                gw_link = None
            if gw_link:
                gw_status = str(gw_link.get("link_status") or "").upper()
                gw_amt = _q2(gw_link.get("link_amount_paid") or 0)
                orders_data = []
                payments_data = []
                if gw_status == "PAID" or gw_amt > Decimal("0.00"):
                    try:
                        orders_data = await cashfree_gateway.aget_payment_link_orders(lid)
                        paid_o = next((o for o in orders_data if str(o.get("order_status") or "").upper() == "PAID"), orders_data[0] if orders_data else None)
                        if paid_o and paid_o.get("order_id"):
                            payments_data = await cashfree_gateway.aget_order_payments(str(paid_o["order_id"]))
                    except Exception:
                        pass

                def _apply_rec(rid=rec_id, gl=gw_link, od=orders_data, pd=payments_data):
                    from backend.app.services import corporate_email_service
                    with SessionLocal() as db:
                        db.info["_defer_notifications"] = True
                        row = _lock_invoice_then_link(db, link_record_id=rid)
                        if not row or row.status not in ("ACTIVE", "PARTIALLY_PAID"):
                            return [], []
                        now_local = datetime.now(timezone.utc)
                        row.last_verified_at = now_local
                        gs = str(gl.get("link_status") or "").upper()
                        if gs:
                            row.gateway_status = gs
                        if gl.get("cf_link_id"):
                            row.cf_link_id = str(gl["cf_link_id"])
                        ga = _q2(gl.get("link_amount_paid") or 0)
                        if ga > Decimal("0.00"):
                            row.amount_paid = ga
                        if gs == "PAID" or ga > Decimal("0.00"):
                            if od:
                                po = next((o for o in od if str(o.get("order_status") or "").upper() == "PAID"), od[0])
                                if po.get("order_id"):
                                    row.cashfree_order_id = str(po["order_id"]).strip()
                            stx = next((p for p in (pd or []) if str(p.get("payment_status") or "").upper() == "SUCCESS"), None)
                            if stx:
                                row.cf_payment_id = str(stx.get("cf_payment_id") or row.cf_payment_id or "") or None
                                row.bank_reference = str(stx.get("bank_reference") or row.bank_reference or "") or None
                                row.payment_method = str(stx.get("payment_group") or row.payment_method or "cashfree")[:40]
                                if _q2(row.amount_paid) <= Decimal("0.00"):
                                    row.amount_paid = _q2(stx.get("payment_amount") or row.amount)
                            row.status = "PAID" if (gs == "PAID" or ga >= _q2(row.amount)) else "PARTIALLY_PAID"
                            if not row.paid_at:
                                row.paid_at = now_local
                            _apply_corporate_link_payment_locked(db, row, actor_user_id=current_user.id, source="gateway_reconcile")
                        elif gs in ("EXPIRED", "CANCELLED", "TERMINATED"):
                            row.status = "EXPIRED" if gs == "EXPIRED" else "CANCELLED"
                        db.commit()
                        return corporate_email_service.pop_pending_corporate_emails(db)

                rec_rc, rec_rf = await run_in_threadpool(_apply_rec)
                if rec_rc:
                    all_rc.extend(rec_rc)
                if rec_rf:
                    all_rf.extend(rec_rf)

    # Phase 2: evaluate reuse vs cancel+rotate
    def _p2():
        from backend.app.services import corporate_email_service
        with SessionLocal() as db:
            db.info["_defer_notifications"] = True
            inv = (
                db.query(CorporateInvoice)
                .options(selectinload(CorporateInvoice.company), selectinload(CorporateInvoice.camp))
                .filter(CorporateInvoice.id == invoice_id)
                .with_for_update()
                .first()
            )
            if not inv:
                raise HTTPException(status_code=404, detail="Corporate invoice not found")
            if inv.status in (
                InvoiceStatusEnum.draft.value,
                InvoiceStatusEnum.cancelled.value,
                InvoiceStatusEnum.paid.value,
            ) or _q2(inv.outstanding_amount) < p2["target_amt"]:
                raise HTTPException(
                    status_code=409,
                    detail="Invoice state or balance changed concurrently; sync and retry.",
                )
            if not inv:
                raise HTTPException(status_code=404, detail="Corporate invoice not found")
            outstanding = _q2(inv.outstanding_amount)
            if outstanding <= Decimal("0.00") or inv.status == InvoiceStatusEnum.paid.value:
                db.commit()
                rc, rf = corporate_email_service.pop_pending_corporate_emails(db)
                return {"action": "already_paid", "rc": rc, "rf": rf}

            target_amt = _q2(amount) if amount is not None else outstanding
            if target_amt <= Decimal("0.00") or target_amt > outstanding:
                raise HTTPException(
                    status_code=400,
                    detail=f"Payment link amount must be between ₹0.01 and outstanding balance ₹{outstanding}.",
                )

            links = (
                db.query(CorporatePaymentLink)
                .filter(
                    CorporatePaymentLink.invoice_id == inv.id,
                    CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")),
                )
                .order_by(CorporatePaymentLink.created_at.desc())
                .all()
            )
            now_local = datetime.now(timezone.utc)
            reusable = next(
                (
                    ex for ex in links
                    if ex.status == "ACTIVE"
                    and _q2(ex.amount) == target_amt
                    and (not ex.expires_at or _as_utc(ex.expires_at) > now_local + timedelta(minutes=10))
                ),
                None,
            )
            if reusable:
                if recipient_email and reusable.recipient_email != recipient_email:
                    reusable.recipient_email = recipient_email
                db.commit()
                rc, rf = corporate_email_service.pop_pending_corporate_emails(db)
                return {
                    "action": "return",
                    "resp": _to_link_response(reusable, invoice=inv, company=inv.company, reused=True, message="Reused active Cashfree payment link."),
                    "rc": rc,
                    "rf": rf,
                }

            to_cancel = [
                (ex.id, ex.link_id, f"cbl-cancel-{ex.id}-{int((target_amt * 100).to_integral_value())}")
                for ex in links if ex.status == "ACTIVE"
            ]
            comp = inv.company
            cust_email = (recipient_email or (comp.email if comp else None) or settings.MAIL_FROM or "accounts@akritidc.in").strip()
            cust_name = (comp.contact_person if comp and comp.contact_person else None) or (comp.company_name if comp else "Corporate Client")
            cust_phone = _extract_customer_phone(comp)
            link_id = f"CBL_{inv.id.hex[:8].upper()}_{uuid.uuid4().hex[:14].upper()}"

            min_exp = now_local + timedelta(days=7)
            max_exp = now_local + timedelta(days=30)
            if inv.due_date:
                due_dt_utc = datetime.combine(inv.due_date, time(23, 59, 0), tzinfo=IST).astimezone(timezone.utc)
                exp_dt = max(min_exp, min(max_exp, due_dt_utc))
            else:
                exp_dt = min_exp
            expiry_iso = exp_dt.astimezone(IST).strftime("%Y-%m-%dT%H:%M:%S+05:30")
            notify_url = (settings.CASHFREE_WEBHOOK_URL or "").strip() or None
            purpose = f"Invoice {inv.invoice_number or 'Corporate Bill'} - {comp.company_name if comp else 'PATHLAB'}"
            return {
                "action": "create",
                "to_cancel": to_cancel,
                "link_id": link_id,
                "target_amt": target_amt,
                "cust_name": cust_name,
                "cust_email": cust_email,
                "cust_phone": cust_phone,
                "purpose": purpose,
                "expiry_iso": expiry_iso,
                "exp_dt": exp_dt,
                "notify_url": notify_url,
            }

    p2 = await run_in_threadpool(_p2)
    if p2["action"] == "already_paid":
        raise HTTPException(status_code=409, detail="This corporate invoice has already been paid in full.")
    if p2["action"] == "return":
        return p2["resp"], all_rc + (p2["rc"] or []), all_rf + (p2["rf"] or [])

    # Cancel old active links OUTSIDE DB locks cleanly
    cancelled_ids: List[uuid.UUID] = []
    for cid, clid, cidem in p2["to_cancel"]:
        try:
            await cashfree_gateway.acancel_payment_link(clid, idempotency_key=cidem)
            cancelled_ids.append(cid)
        except cashfree_gateway.CashfreeGatewayError as exc:
            if cancelled_ids:
                await run_in_threadpool(lambda: _tx_corp_run(lambda db: _mark_links_cancelled(db, cancelled_ids)))
            raise HTTPException(
                status_code=409,
                detail=f"Unable to cancel existing active Cashfree link ({clid}): {exc.message}. Sync status before creating a new link.",
            ) from exc

    if cancelled_ids:
        await run_in_threadpool(lambda: _tx_corp_run(lambda db: _mark_links_cancelled(db, cancelled_ids)))

    # Create new payment link OUTSIDE DB locks cleanly
    try:
        gw_res = await cashfree_gateway.acreate_payment_link(
            link_id=p2["link_id"],
            link_amount=float(p2["target_amt"]),
            currency="INR",
            customer_name=p2["cust_name"],
            customer_email=p2["cust_email"],
            customer_phone=p2["cust_phone"],
            link_purpose=p2["purpose"],
            expiry_iso=p2["expiry_iso"],
            return_url=None,
            notify_url=p2["notify_url"],
            idempotency_key=f"cbl-create-{p2['link_id']}",
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        raise HTTPException(status_code=exc.status_code, detail=f"Cashfree Payment Link failed: {exc.message}")

    link_url = str(gw_res.get("link_url") or "").strip()
    if not link_url:
        raise HTTPException(status_code=502, detail="Cashfree did not return a payment link URL.")

    def _p3():
        with SessionLocal() as db:
            inv = (
                db.query(CorporateInvoice)
                .options(selectinload(CorporateInvoice.company), selectinload(CorporateInvoice.camp))
                .filter(CorporateInvoice.id == invoice_id)
                .with_for_update()
                .first()
            )
            if not inv:
                raise HTTPException(status_code=404, detail="Corporate invoice not found")
            if inv.status in (
                InvoiceStatusEnum.draft.value,
                InvoiceStatusEnum.cancelled.value,
                InvoiceStatusEnum.paid.value,
            ) or _q2(inv.outstanding_amount) < p2["target_amt"]:
                raise HTTPException(
                    status_code=409,
                    detail="Invoice state or balance changed concurrently; sync and retry.",
                )
            now_local = datetime.now(timezone.utc)
            link_row = CorporatePaymentLink(
                invoice_id=inv.id,
                company_id=inv.company_id,
                created_by=current_user.id,
                provider="cashfree",
                link_id=p2["link_id"],
                cf_link_id=str(gw_res.get("cf_link_id") or "") or None,
                link_url=link_url,
                amount=p2["target_amt"],
                amount_paid=Decimal("0.00"),
                currency=str(gw_res.get("link_currency") or "INR"),
                status=str(gw_res.get("link_status") or "ACTIVE").upper(),
                gateway_status=str(gw_res.get("link_status") or "ACTIVE").upper(),
                recipient_email=p2["cust_email"],
                expires_at=p2["exp_dt"],
                last_verified_at=now_local,
            )
            db.add(link_row)
            db.flush()
            audit_service.log(
                db,
                "corporate_invoice.payment_link_created",
                actor_user_id=current_user.id,
                entity_type="corporate_payment_link",
                entity_id=link_row.id,
                after={
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "link_id": p2["link_id"],
                    "amount": str(p2["target_amt"]),
                    "recipient_email": p2["cust_email"],
                },
            )
            db.commit()
            db.refresh(link_row)
            return _to_link_response(
                link_row, invoice=inv, company=inv.company, reused=False, message="Live Cashfree payment link created."
            )

    resp = await run_in_threadpool(_p3)
    return resp, all_rc, all_rf


def _mark_links_cancelled(db: Session, ids: List[uuid.UUID]) -> None:
    if not ids:
        return
    rows = db.query(CorporatePaymentLink).filter(CorporatePaymentLink.id.in_(ids)).with_for_update().all()
    for r in rows:
        if r.status != "PAID":
            r.status = "CANCELLED"
            r.gateway_status = "CANCELLED"
    db.commit()


async def ainitiate_corporate_refund(
    link_record_id: uuid.UUID,
    payload: CashfreeRefundRequest,
    current_admin: User,
) -> tuple[CorporatePaymentLinkResponse, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Async out-of-lock corporate refund initiation (releases DB before Cashfree HTTP, BackgroundTasks for email)."""
    def _p1():
        with SessionLocal() as db:
            link_row = _lock_invoice_then_link(db, link_record_id=link_record_id)
            if not link_row:
                raise HTTPException(status_code=404, detail="Corporate payment link record not found")
            if link_row.status in ("REFUND_PENDING", "REFUNDED"):
                raise HTTPException(status_code=409, detail=f"Refund already in state {link_row.status}")
            if link_row.status != "PAID":
                raise HTTPException(status_code=409, detail="Only PAID corporate payment links can be refunded")
            needs_hydrate = not link_row.cashfree_order_id and settings.cashfree_configured
            return link_row.link_id, link_row.cashfree_order_id, needs_hydrate

    lid, oid, needs_hydrate = await run_in_threadpool(_p1)
    if needs_hydrate:
        orders = await cashfree_gateway.aget_payment_link_orders(lid)
        if orders:
            po = next((o for o in orders if str(o.get("order_status") or "").upper() == "PAID"), orders[0])
            oid = str(po.get("order_id") or "").strip() or None

    def _claim():
        with SessionLocal() as db:
            link_row = _lock_invoice_then_link(db, link_record_id=link_record_id)
            if not link_row:
                raise HTTPException(status_code=404, detail="Corporate payment link record not found")
            if link_row.status in ("REFUND_PENDING", "REFUNDED"):
                raise HTTPException(status_code=409, detail=f"Refund already in state {link_row.status}")
            if link_row.status != "PAID":
                raise HTTPException(status_code=409, detail="Only PAID corporate payment links can be refunded")
            if oid and not link_row.cashfree_order_id:
                link_row.cashfree_order_id = oid
            if not link_row.cashfree_order_id:
                raise HTTPException(
                    status_code=409,
                    detail="Cashfree order_id not yet synced for this payment link. Click Sync first before refunding.",
                )
            base_amt = _q2(link_row.amount_paid if _q2(link_row.amount_paid) > Decimal("0.00") else link_row.amount)
            refund_amt = _q2(payload.refund_amount if payload.refund_amount is not None else base_amt)
            if refund_amt <= Decimal("0.00") or refund_amt > base_amt:
                raise HTTPException(status_code=400, detail="Refund amount must be > 0 and <= paid amount")
            refund_id = f"CREF_{link_row.link_id[-8:]}_{uuid.uuid4().hex[:10].upper()}"
            link_row.status = "REFUND_PENDING"
            link_row.refund_id = refund_id
            link_row.refund_amount = refund_amt
            link_row.refund_reason = payload.refund_reason
            link_row.refund_status = "INITIATING"
            db.commit()
            return link_row.cashfree_order_id, refund_id, refund_amt

    eff_oid, refund_id, refund_amt = await run_in_threadpool(_claim)
    try:
        gw_ref = await cashfree_gateway.acreate_refund(
            order_id=eff_oid,
            refund_id=refund_id,
            refund_amount=float(refund_amt),
            refund_note=payload.refund_reason,
            idempotency_key=f"cref-{refund_id}",
        )
    except cashfree_gateway.CashfreeGatewayError as exc:
        if not exc.retryable:
            def _undo():
                with SessionLocal() as db:
                    r = _lock_invoice_then_link(db, link_record_id=link_record_id)
                    if r and r.status == "REFUND_PENDING" and r.refund_status == "INITIATING":
                        r.status = "PAID"
                        r.refund_status = "FAILED"
                        db.commit()
            await run_in_threadpool(_undo)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    def _finish():
        from backend.app.services import corporate_email_service
        with SessionLocal() as db:
            db.info["_defer_notifications"] = True
            link_row = _lock_invoice_then_link(db, link_record_id=link_record_id)
            link_row.cf_refund_id = str(gw_ref.get("cf_refund_id") or "") or None
            gw_ref_status = str(gw_ref.get("refund_status") or "PENDING").upper() or "PENDING"
            if gw_ref_status == "INITIATING":
                gw_ref_status = "PENDING"
            gw_ref_arn = str(gw_ref.get("refund_arn") or gw_ref.get("bank_reference") or "") or None
            link_row.refund_status = gw_ref_status
            invoice = link_row.invoice
            if gw_ref_status in ("FAILED", "CANCELLED"):
                if link_row.status == "REFUNDED":
                    db.commit()
                    rc, rf = corporate_email_service.pop_pending_corporate_emails(db)
                    return _to_link_response(link_row, reused=True, message="Refund already settled by gateway."), rc, rf, [], False
                link_row.status = "PAID"
                audit_service.log(
                    db,
                    "corporate_invoice.cashfree_refund_failed",
                    actor_user_id=current_admin.id,
                    entity_type="corporate_payment_link",
                    entity_id=link_row.id,
                    after={"invoice_id": str(link_row.invoice_id), "link_id": link_row.link_id, "refund_id": refund_id, "refund_status": gw_ref_status},
                )
                corporate_email_service.queue_corporate_refund_email(
                    db, link_record_id=link_row.id, stage="failed", refund_id=refund_id,
                    cf_refund_id=link_row.cf_refund_id, refund_status=gw_ref_status, refund_amount=refund_amt,
                    refund_reason=payload.refund_reason, bank_reference=gw_ref_arn, actor_user_id=current_admin.id,
                )
                db.commit()
                rc, rf = corporate_email_service.pop_pending_corporate_emails(db)
                return _to_link_response(link_row, reused=True, message=f"Refund {gw_ref_status}."), rc, rf, [], False

            # Guard against webhook already having transitioned link_row to REFUNDED & deducted invoice
            already_refunded_by_webhook = link_row.status == "REFUNDED"
            if not already_refunded_by_webhook:
                link_row.status = "REFUNDED" if gw_ref_status == "SUCCESS" else "REFUND_PENDING"
                _rebalance_invoice_for_refund_locked(
                    db, invoice, refund_amt, deduct=True, refund_reason=payload.refund_reason,
                    actor_user_id=current_admin.id, r_status=gw_ref_status,
                )
            else:
                link_row.refund_status = "SUCCESS"
                db.commit()
                rc, rf = corporate_email_service.pop_pending_corporate_emails(db)
                return _to_link_response(link_row, reused=True, message="Refund already settled by gateway."), rc, rf, [], False
            audit_service.log(
                db,
                "corporate_invoice.cashfree_refund_initiated",
                actor_user_id=current_admin.id,
                entity_type="corporate_payment_link",
                entity_id=link_row.id,
                after={
                    "invoice_id": str(link_row.invoice_id), "link_id": link_row.link_id,
                    "order_id": link_row.cashfree_order_id, "refund_id": refund_id,
                    "cf_refund_id": link_row.cf_refund_id, "refund_amount": str(refund_amt),
                    "refund_status": link_row.refund_status, "reason": payload.refund_reason,
                },
            )
            stage = "success" if gw_ref_status == "SUCCESS" else "initiated"
            corporate_email_service.queue_corporate_refund_email(
                db, link_record_id=link_row.id, stage=stage, refund_id=refund_id,
                cf_refund_id=link_row.cf_refund_id, refund_status=gw_ref_status, refund_amount=refund_amt,
                refund_reason=payload.refund_reason, bank_reference=gw_ref_arn, actor_user_id=current_admin.id,
            )
            _queue_corporate_refund_whatsapp(
                db, link_row, invoice,
                refund_status=gw_ref_status, refund_amount=refund_amt,
                refund_id=refund_id, bank_reference=gw_ref_arn, refund_reason=payload.refund_reason,
            )
            wa_evts = pop_corporate_refund_whatsapp(db)
            is_ref_pending = link_row.status == "REFUND_PENDING"
            db.commit()
            rc, rf = corporate_email_service.pop_pending_corporate_emails(db)
            return _to_link_response(link_row, reused=True, message=f"Refund {link_row.refund_status} initiated."), rc, rf, wa_evts, is_ref_pending

    resp, rc, rf, wa_evts, is_ref_pending = await run_in_threadpool(_finish)
    if is_ref_pending:
        try:
            from backend.app.services.payment_reconciler import wake_payment_reconciler
            wake_payment_reconciler()
        except Exception:
            pass
    return resp, rc, rf, wa_evts


# ── Admin Track Payments: Corporate Section ───────────────────────────────────


def _to_admin_corp_item(
    link_row: CorporatePaymentLink,
    invoice: Optional[CorporateInvoice],
    company: Optional[CorporateCompany],
    camp: Optional[CorporateCamp],
    creator: Optional[User],
) -> AdminCorporatePaymentItem:
    return AdminCorporatePaymentItem(
        id=link_row.id,
        invoice_id=link_row.invoice_id,
        invoice_number=invoice.invoice_number if invoice else None,
        invoice_status=invoice.status if invoice else None,
        invoice_grand_total=_q2(invoice.grand_total) if invoice else Decimal("0.00"),
        invoice_outstanding_amount=_q2(invoice.outstanding_amount) if invoice else Decimal("0.00"),
        company_id=link_row.company_id,
        company_name=company.company_name if company else None,
        camp_name=camp.camp_name if camp else None,
        recipient_email=link_row.recipient_email,
        created_by_name=creator.name if creator else None,
        cashfree_env=_cashfree_env_label(),
        link_id=link_row.link_id,
        cf_link_id=link_row.cf_link_id,
        link_url=link_row.link_url,
        amount=_q2(link_row.amount),
        amount_paid=_q2(link_row.amount_paid),
        currency=link_row.currency or "INR",
        status=link_row.status,
        gateway_status=link_row.gateway_status,
        cashfree_order_id=link_row.cashfree_order_id,
        cf_payment_id=link_row.cf_payment_id,
        bank_reference=link_row.bank_reference,
        payment_method=link_row.payment_method,
        corporate_payment_id=link_row.corporate_payment_id,
        refund_id=link_row.refund_id,
        cf_refund_id=link_row.cf_refund_id,
        refund_status=link_row.refund_status,
        refund_amount=_q2(link_row.refund_amount) if link_row.refund_amount is not None else None,
        refund_reason=link_row.refund_reason,
        expires_at=link_row.expires_at,
        paid_at=link_row.paid_at,
        last_verified_at=link_row.last_verified_at,
        created_at=link_row.created_at,
    )


def _apply_admin_corp_filters(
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
            query = query.filter(CorporatePaymentLink.status.in_(("REFUND_PENDING", "REFUNDED")))
        elif status_norm == "FAILED_ALL":
            query = query.filter(CorporatePaymentLink.status.in_(("EXPIRED", "CANCELLED")))
        elif status_norm == "ACTIVE_ALL":
            query = query.filter(CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")))
        else:
            query = query.filter(CorporatePaymentLink.status == status_norm)

    ts_expr = func.coalesce(CorporatePaymentLink.paid_at, CorporatePaymentLink.created_at)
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
        escaped_search = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pat = f"%{escaped_search}%"
        query = query.filter(
            or_(
                CorporatePaymentLink.link_id.ilike(pat, escape="\\"),
                CorporatePaymentLink.cf_link_id.ilike(pat, escape="\\"),
                CorporatePaymentLink.cashfree_order_id.ilike(pat, escape="\\"),
                CorporatePaymentLink.cf_payment_id.ilike(pat, escape="\\"),
                CorporatePaymentLink.bank_reference.ilike(pat, escape="\\"),
                CorporatePaymentLink.recipient_email.ilike(pat, escape="\\"),
                CorporateInvoice.invoice_number.ilike(pat, escape="\\"),
                CorporateCompany.company_name.ilike(pat, escape="\\"),
            )
        )
    return query


def _compute_admin_corp_summary(db: Session) -> AdminCorporatePaymentSummary:
    now_ist = datetime.now(IST)
    today_start_utc = datetime.combine(now_ist.date(), time.min, tzinfo=IST).astimezone(timezone.utc)
    collected_statuses = ("PAID", "REFUND_PENDING", "REFUNDED")

    row = (
        db.query(
            func.count(CorporatePaymentLink.id).label("total_links"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            CorporatePaymentLink.status.in_(collected_statuses),
                            func.coalesce(CorporatePaymentLink.amount_paid, CorporatePaymentLink.amount),
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("total_collected"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (CorporatePaymentLink.status.in_(collected_statuses))
                            & (func.coalesce(CorporatePaymentLink.paid_at, CorporatePaymentLink.created_at) >= today_start_utc),
                            func.coalesce(CorporatePaymentLink.amount_paid, CorporatePaymentLink.amount),
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("today_collected"),
            func.coalesce(
                func.sum(
                    case(
                        (CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")), CorporatePaymentLink.amount),
                        else_=0,
                    )
                ),
                0,
            ).label("active_pending_amount"),
            func.coalesce(
                func.sum(
                    case(
                        (
                            CorporatePaymentLink.status.in_(("REFUND_PENDING", "REFUNDED")),
                            func.coalesce(CorporatePaymentLink.refund_amount, CorporatePaymentLink.amount),
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label("refunded_total"),
            func.coalesce(func.sum(case((CorporatePaymentLink.status == "PAID", 1), else_=0)), 0).label("paid_count"),
            func.coalesce(
                func.sum(case((CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")), 1), else_=0)), 0
            ).label("active_count"),
            func.coalesce(
                func.sum(case((CorporatePaymentLink.status.in_(("EXPIRED", "CANCELLED")), 1), else_=0)), 0
            ).label("expired_count"),
            func.coalesce(
                func.sum(case((CorporatePaymentLink.status.in_(("REFUND_PENDING", "REFUNDED")), 1), else_=0)), 0
            ).label("refunded_count"),
        )
        .one()
    )

    return AdminCorporatePaymentSummary(
        cashfree_configured=bool(settings.cashfree_configured),
        cashfree_env=_cashfree_env_label(),
        total_collected=_q2(row.total_collected),
        today_collected=_q2(row.today_collected),
        active_pending_amount=_q2(row.active_pending_amount),
        refunded_total=_q2(row.refunded_total),
        total_links=int(row.total_links or 0),
        paid_count=int(row.paid_count or 0),
        active_count=int(row.active_count or 0),
        expired_count=int(row.expired_count or 0),
        refunded_count=int(row.refunded_count or 0),
    )


def list_admin_corporate_payments(
    db: Session,
    *,
    page: int = 1,
    page_size: int = 20,
    q: Optional[str] = None,
    status: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> AdminCorporatePaymentListResponse:
    base_q = (
        db.query(CorporatePaymentLink, CorporateInvoice, CorporateCompany, CorporateCamp, User)
        .outerjoin(CorporateInvoice, CorporatePaymentLink.invoice_id == CorporateInvoice.id)
        .outerjoin(CorporateCompany, CorporatePaymentLink.company_id == CorporateCompany.id)
        .outerjoin(CorporateCamp, CorporateInvoice.camp_id == CorporateCamp.id)
        .outerjoin(User, CorporatePaymentLink.created_by == User.id)
    )
    filtered = _apply_admin_corp_filters(base_q, q=q, status=status, from_date=from_date, to_date=to_date)
    if (q or "").strip():
        total = filtered.count()
    else:
        # Fast scalar count without 4-table outer joins when no text search is active
        count_q = _apply_admin_corp_filters(
            db.query(func.count()).select_from(CorporatePaymentLink),
            q=None, status=status, from_date=from_date, to_date=to_date,
        )
        total = int(count_q.scalar() or 0)
    offset = max(0, (page - 1) * page_size)
    rows = (
        filtered.order_by(
            func.coalesce(CorporatePaymentLink.paid_at, CorporatePaymentLink.created_at).desc(),
            CorporatePaymentLink.created_at.desc(),
        )
        .offset(offset)
        .limit(page_size)
        .all()
    )
    items = [_to_admin_corp_item(l, inv, comp, camp, usr) for l, inv, comp, camp, usr in rows]
    summary = _compute_admin_corp_summary(db)
    return AdminCorporatePaymentListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        summary=summary,
    )


def sync_pending_corporate_payments(
    db: Session,
    current_admin: User,
    *,
    limit: int = 15,
) -> AdminPaymentBulkSyncResponse:
    if not settings.cashfree_configured:
        return AdminPaymentBulkSyncResponse(
            checked=0,
            updated=0,
            message="Cashfree gateway is not configured.",
        )

    pending_links = (
        db.query(CorporatePaymentLink)
        .filter(CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID", "REFUND_PENDING")))
        .order_by(CorporatePaymentLink.created_at.desc())
        .limit(max(1, min(limit, 30)))
        .with_for_update()
        .all()
    )
    updated = 0
    for lnk in pending_links:
        before = (lnk.status, lnk.refund_status, lnk.corporate_payment_id)
        reconcile_corporate_link_locked(db, lnk, actor_user_id=current_admin.id)
        after = (lnk.status, lnk.refund_status, lnk.corporate_payment_id)
        if after != before:
            updated += 1
    db.commit()
    from backend.app.services import corporate_email_service
    corporate_email_service.flush_all_corporate_emails(db)
    flush_corporate_refund_whatsapp(db)
    return AdminPaymentBulkSyncResponse(
        checked=len(pending_links),
        updated=updated,
        message=f"Synced {len(pending_links)} corporate payment link(s); {updated} updated.",
    )


def reconcile_stale_corporate_links_batch(limit: int = 25) -> tuple[int, bool]:
    """
    Out-of-transaction reconciler batch for corporate payment links & refunds.
    Polls REFUND_PENDING (high priority) and stale ACTIVE/PARTIALLY_PAID links outside DB locks,
    applies updates under short row locks (skip_locked=True), and dispatches Email + WhatsApp.
    """
    if not settings.cashfree_configured:
        return 0, False

    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(seconds=20)
    with SessionLocal() as db:
        initiating_cutoff = now - timedelta(seconds=30)
        refund_rows = (
            db.query(
                CorporatePaymentLink.id,
                CorporatePaymentLink.link_id,
                CorporatePaymentLink.cashfree_order_id,
                CorporatePaymentLink.refund_id,
                CorporatePaymentLink.cf_refund_id,
            )
            .filter(
                CorporatePaymentLink.status == "REFUND_PENDING",
                or_(
                    CorporatePaymentLink.refund_status != "INITIATING",
                    CorporatePaymentLink.refund_status.is_(None),
                    func.coalesce(CorporatePaymentLink.updated_at, CorporatePaymentLink.created_at) <= initiating_cutoff,
                ),
            )
            .order_by(func.coalesce(CorporatePaymentLink.last_verified_at, CorporatePaymentLink.created_at).asc())
            .limit(max(1, min(limit, 50)))
            .all()
        )
        active_rows = (
            db.query(CorporatePaymentLink.id, CorporatePaymentLink.link_id)
            .filter(
                CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID")),
                CorporatePaymentLink.created_at <= stale_cutoff,
                or_(
                    CorporatePaymentLink.last_verified_at.is_(None),
                    CorporatePaymentLink.last_verified_at <= stale_cutoff,
                ),
            )
            .order_by(CorporatePaymentLink.created_at.asc())
            .limit(15)
            .all()
        )

    if not refund_rows and not active_rows:
        return 0, False

    def _fetch_corp_refund(row_tuple):
        rid, lid, oid, ref_id, cf_ref_id = row_tuple
        eff_oid = oid
        if not eff_oid:
            try:
                orders = cashfree_gateway.get_payment_link_orders(lid)
                if orders:
                    po = next((o for o in orders if str(o.get("order_status") or "").upper() == "PAID"), orders[0])
                    eff_oid = str(po.get("order_id") or "").strip() or None
            except Exception:
                eff_oid = None
        if not eff_oid:
            return None
        try:
            refunds = cashfree_gateway.get_refunds(eff_oid)
            matched = next(
                (
                    r for r in refunds
                    if (ref_id and r.get("refund_id") == ref_id)
                    or (cf_ref_id and str(r.get("cf_refund_id") or "") == str(cf_ref_id))
                ),
                refunds[0] if (refunds and not ref_id and not cf_ref_id) else None,
            )
            return (rid, eff_oid, matched)
        except Exception:
            return None

    def _fetch_corp_active(row_tuple):
        rid, lid = row_tuple
        try:
            gl = cashfree_gateway.get_payment_link(lid)
            gs = str(gl.get("link_status") or "").upper()
            ga = _q2(gl.get("link_amount_paid") or 0)
            orders_data, payments_data = [], []
            if gs == "PAID" or ga > Decimal("0.00"):
                try:
                    orders_data = cashfree_gateway.get_payment_link_orders(lid)
                    po = next((o for o in orders_data if str(o.get("order_status") or "").upper() == "PAID"), orders_data[0] if orders_data else None)
                    if po and po.get("order_id"):
                        payments_data = cashfree_gateway.get_order_payments(str(po["order_id"]))
                except Exception:
                    pass
            return (rid, gl, orders_data, payments_data)
        except Exception:
            return None

    import concurrent.futures
    if len(refund_rows) + len(active_rows) <= 1:
        refund_snaps = [res for res in (_fetch_corp_refund(r) for r in refund_rows) if res]
        active_snaps = [res for res in (_fetch_corp_active(r) for r in active_rows) if res]
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, max(1, len(refund_rows) + len(active_rows)))) as pool:
            ref_futs = [pool.submit(_fetch_corp_refund, r) for r in refund_rows]
            act_futs = [pool.submit(_fetch_corp_active, r) for r in active_rows]
            refund_snaps = [r for r in (f.result() for f in ref_futs) if r]
            active_snaps = [r for r in (f.result() for f in act_futs) if r]

    updated = 0
    remaining_refund_pending = False
    from backend.app.services import corporate_email_service
    with SessionLocal() as db:
        db.info["_defer_notifications"] = True
        for rid, eff_oid, matched in refund_snaps:
            link_row = _lock_invoice_then_link(db, link_record_id=rid)
            if not link_row or link_row.status != "REFUND_PENDING":
                continue
            if eff_oid and not link_row.cashfree_order_id:
                link_row.cashfree_order_id = eff_oid
            link_row.last_verified_at = datetime.now(timezone.utc)
            before = (link_row.status, link_row.refund_status)
            if matched:
                r_status = str(matched.get("refund_status") or "").upper()
                r_arn = str(matched.get("refund_arn") or matched.get("bank_reference") or "").strip() or None
                apply_corporate_refund_status_locked(
                    db,
                    link_row,
                    r_status=r_status,
                    refund_id=matched.get("refund_id"),
                    cf_refund_id=matched.get("cf_refund_id"),
                    refund_amount=matched.get("refund_amount"),
                    refund_arn=r_arn,
                    actor_user_id=link_row.created_by,
                    source="gateway_reconcile",
                )
            if (link_row.status, link_row.refund_status) != before:
                updated += 1
            if link_row.status == "REFUND_PENDING":
                remaining_refund_pending = True

        for rid, gl, od, pd in active_snaps:
            link_row = _lock_invoice_then_link(db, link_record_id=rid)
            if not link_row or link_row.status not in ("ACTIVE", "PARTIALLY_PAID"):
                continue
            before = (link_row.status, link_row.corporate_payment_id)
            link_row.last_verified_at = datetime.now(timezone.utc)
            gs = str(gl.get("link_status") or "").upper()
            if gs:
                link_row.gateway_status = gs
            if gl.get("cf_link_id"):
                link_row.cf_link_id = str(gl["cf_link_id"])
            ga = _q2(gl.get("link_amount_paid") or 0)
            if ga > Decimal("0.00"):
                link_row.amount_paid = ga
            if gs == "PAID" or ga > Decimal("0.00"):
                if od:
                    po = next((o for o in od if str(o.get("order_status") or "").upper() == "PAID"), od[0])
                    if po.get("order_id"):
                        link_row.cashfree_order_id = str(po["order_id"]).strip()
                stx = next((p for p in (pd or []) if str(p.get("payment_status") or "").upper() == "SUCCESS"), None)
                if stx:
                    link_row.cf_payment_id = str(stx.get("cf_payment_id") or link_row.cf_payment_id or "") or None
                    link_row.bank_reference = str(stx.get("bank_reference") or link_row.bank_reference or "") or None
                    link_row.payment_method = str(stx.get("payment_group") or link_row.payment_method or "cashfree")[:40]
                    if _q2(link_row.amount_paid) <= Decimal("0.00"):
                        link_row.amount_paid = _q2(stx.get("payment_amount") or link_row.amount)
                link_row.status = "PAID" if (gs == "PAID" or ga >= _q2(link_row.amount)) else "PARTIALLY_PAID"
                if not link_row.paid_at:
                    link_row.paid_at = datetime.now(timezone.utc)
                _apply_corporate_link_payment_locked(db, link_row, actor_user_id=link_row.created_by, source="gateway_reconcile")
            elif gs in ("EXPIRED", "CANCELLED", "TERMINATED") and link_row.status != "PAID":
                link_row.status = "EXPIRED" if gs == "EXPIRED" else "CANCELLED"
            if (link_row.status, link_row.corporate_payment_id) != before:
                updated += 1

        db.commit()
        receipts, refunds = corporate_email_service.pop_pending_corporate_emails(db)
        wa_events = pop_corporate_refund_whatsapp(db)

    if receipts or refunds:
        corporate_email_service.dispatch_corporate_email_batch(receipts, refunds)
    if wa_events:
        from backend.app.services import payment_service
        payment_service._WHATSAPP_EXECUTOR.submit(payment_service._dispatch_whatsapp_events_list, wa_events)

    return updated, (remaining_refund_pending or bool(refund_rows))


def get_live_corporate_updates_by_ids(
    db: Session,
    link_ids: List[uuid.UUID],
) -> List[AdminCorporatePaymentItem]:
    """O(k) primary-key lookup for specific pending corporate link/refund IDs (never scans full table)."""
    if not link_ids:
        return []
    rows = (
        db.query(CorporatePaymentLink, CorporateInvoice, CorporateCompany, CorporateCamp, User)
        .outerjoin(CorporateInvoice, CorporatePaymentLink.invoice_id == CorporateInvoice.id)
        .outerjoin(CorporateCompany, CorporatePaymentLink.company_id == CorporateCompany.id)
        .outerjoin(CorporateCamp, CorporateInvoice.camp_id == CorporateCamp.id)
        .outerjoin(User, CorporatePaymentLink.created_by == User.id)
        .filter(CorporatePaymentLink.id.in_(link_ids[:25]))
        .all()
    )
    return [_to_admin_corp_item(lnk, inv, comp, camp, usr) for lnk, inv, comp, camp, usr in rows]


def export_admin_corporate_payments_csv(
    db: Session,
    *,
    q: Optional[str] = None,
    status: Optional[str] = None,
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
) -> str:
    base_q = (
        db.query(CorporatePaymentLink, CorporateInvoice, CorporateCompany, CorporateCamp, User)
        .outerjoin(CorporateInvoice, CorporatePaymentLink.invoice_id == CorporateInvoice.id)
        .outerjoin(CorporateCompany, CorporatePaymentLink.company_id == CorporateCompany.id)
        .outerjoin(CorporateCamp, CorporateInvoice.camp_id == CorporateCamp.id)
        .outerjoin(User, CorporatePaymentLink.created_by == User.id)
    )
    filtered = _apply_admin_corp_filters(base_q, q=q, status=status, from_date=from_date, to_date=to_date)
    rows = (
        filtered.order_by(
            func.coalesce(CorporatePaymentLink.paid_at, CorporatePaymentLink.created_at).desc(),
            CorporatePaymentLink.created_at.desc(),
        )
        .limit(2000)
        .all()
    )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Date (IST)",
        "Company",
        "Invoice Number",
        "Invoice Status",
        "Link Amount (INR)",
        "Paid Amount (INR)",
        "Link Status",
        "Cashfree Txn ID",
        "Order Ref",
        "Bank / UTR Ref",
        "Payment Link ID",
        "Recipient Email",
        "Created By",
    ])

    from backend.app.core.security import sanitize_csv_cell as _safe

    for lnk, inv, comp, camp, usr in rows:
        it = _to_admin_corp_item(lnk, inv, comp, camp, usr)
        ts = it.paid_at or it.created_at
        ts_str = ts.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S") if ts and ts.tzinfo else (ts.strftime("%Y-%m-%d %H:%M:%S") if ts else "")
        writer.writerow([
            _safe(ts_str),
            _safe(it.company_name or ""),
            _safe(it.invoice_number or ""),
            _safe(it.invoice_status or ""),
            f"{it.amount:.2f}",
            f"{it.amount_paid:.2f}",
            _safe(it.status),
            _safe(it.cf_payment_id or ""),
            _safe(it.cashfree_order_id or ""),
            _safe(it.bank_reference or ""),
            _safe(it.link_id),
            _safe(it.recipient_email or ""),
            _safe(it.created_by_name or ""),
        ])
    return buf.getvalue()
