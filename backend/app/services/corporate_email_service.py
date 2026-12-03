"""
Corporate Invoice Email Service.
Integrates with existing EmailProvider (Brevo), enforces header injection protection,
generates verified PDF attachment, prevents accidental double-send, and maintains audit trail.
"""
import logging
import re
import uuid
from decimal import Decimal
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session
from fastapi import HTTPException

from backend.app.models.user import User
from backend.app.models.audit_log import AuditLog
from backend.app.models.corporate_billing import (
    CorporateInvoice, CorporateInvoiceEmailLog, CorporatePayment, CorporatePaymentLink, InvoiceStatusEnum
)
from backend.app.services.corporate_billing_service import get_invoice_by_id
from backend.app.services.corporate_pdf_service import generate_corporate_invoice_pdf
from backend.app.services.notification_service import EmailProvider
from backend.app.services import audit_service
from backend.app.config import settings

logger = logging.getLogger(__name__)
IST = timezone(timedelta(hours=5, minutes=30))

EMAIL_REGEX = re.compile(r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$')


def validate_email_address(email_str: str, field_name: str = "recipient") -> str:
    """Strictly validates email format and prevents newline/CRLF header injection."""
    if not email_str:
        raise HTTPException(status_code=400, detail=f"{field_name} email is required")
    cleaned = email_str.strip()
    if "\r" in cleaned or "\n" in cleaned:
        raise HTTPException(status_code=400, detail=f"Header injection attempt detected in {field_name}")
    if not EMAIL_REGEX.match(cleaned) or len(cleaned) > 254:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name} email address: '{cleaned}'")
    return cleaned


def get_default_email_template(invoice: CorporateInvoice, active_link: Optional[Any] = None) -> Dict[str, Any]:
    """Generates default subject, body, and Cashfree payment link state for the composer."""
    try:
        from backend.app.core.lab_settings import get_effective_lab_settings
        lab_name = get_effective_lab_settings().get("lab_name") or "Akriti Diagnostics Center"
    except Exception:
        lab_name = "Akriti Diagnostics Center"

    inv_num = invoice.invoice_number or "DRAFT"
    comp_name = invoice.company.company_name if invoice.company else "Valued Organization"
    camp_name = invoice.camp.camp_name if invoice.camp else "Corporate Diagnostic Services"
    inv_date = invoice.invoice_date.strftime("%d-%b-%Y") if invoice.invoice_date else ""
    due_date = invoice.due_date.strftime("%d-%b-%Y") if invoice.due_date else ""
    grand_tot = f"{invoice.grand_total:,.2f}"
    paid_amt = f"{invoice.paid_amount:,.2f}"
    outstanding_amt = f"{invoice.outstanding_amount:,.2f}"

    is_paid = (invoice.status == "paid") or (invoice.grand_total > 0 and invoice.outstanding_amount == Decimal("0.00") and invoice.status != "draft")
    is_part_paid = (invoice.status == "partially_paid") or (invoice.paid_amount and invoice.paid_amount > Decimal("0.00") and not is_paid)

    if is_paid:
        subject = f"Official Paid Tax Invoice & Payment Receipt {inv_num} – {lab_name} | PathLab"
        status_note = "Payment Status: FULLY PAID (Zero Balance Outstanding)"
        intro_line = f"Full payment has been received and cleared. Please find attached the official Paid Tax Invoice and payment receipt for diagnostic services provided during {camp_name}."
    elif is_part_paid:
        subject = f"Updated Tax Invoice (Partially Paid) {inv_num} – {lab_name} | PathLab"
        status_note = f"Payment Status: PARTIALLY PAID (Remaining Due: ₹{outstanding_amt})"
        intro_line = f"Please find attached the updated Tax Invoice reflecting recent payments for diagnostic services provided during {camp_name}."
    else:
        subject = f"Invoice {inv_num} – {lab_name} | PathLab"
        status_note = f"Payment Status: PENDING (Due Date: {due_date})"
        intro_line = f"Please find attached the commercial tax invoice for diagnostic services provided during {camp_name}."

    contact_name = invoice.company.contact_person if (invoice.company and getattr(invoice.company, "contact_person", None)) else ""
    greeting = f"Dear {contact_name} ({comp_name})," if contact_name else f"Dear {comp_name},"

    message = f"""{greeting}

Greetings from {lab_name}.

{intro_line}

Invoice Details:
• Invoice Number: {inv_num}
• Invoice Date: {inv_date}
• Total Invoice Amount: ₹{grand_tot}
• Amount Paid: ₹{paid_amt}
• Outstanding Balance: ₹{outstanding_amt}
• {status_note}

Kindly review the attached updated invoice and keep it for your financial and tax records.

For any clarification or assistance, please contact our accounts department.

Note: This is a computer-generated bill. No physical signature or stamp is required.

Thank you for choosing {lab_name}.

Accounts Department — {lab_name}"""

    return {
        "subject": subject,
        "message": message,
        "to_email": invoice.company.email if invoice.company else "",
        "attachment_name": f"PathLab_Invoice_{inv_num.replace('/', '_')}.pdf",
        "invoice_status": invoice.status,
        "grand_total": float(invoice.grand_total or 0),
        "outstanding_amount": float(invoice.outstanding_amount or 0),
        "cashfree_configured": bool(settings.cashfree_configured),
        "payment_link_url": active_link.link_url if active_link else None,
        "payment_link_id": active_link.link_id if active_link else None,
        "payment_link_amount": float(active_link.amount) if active_link else float(invoice.outstanding_amount or 0),
    }


def send_corporate_invoice_email(
    db: Session,
    invoice_id: uuid.UUID,
    to_email: str,
    subject: str,
    message: str,
    current_user: User,
    cc_email: Optional[str] = None,
    bcc_email: Optional[str] = None,
    lab_settings: Optional[dict] = None,
    include_payment_link: bool = True,
    payment_link_amount: Optional[Decimal] = None,
) -> CorporateInvoiceEmailLog:
    """
    Sends invoice PDF attachment to company official email.
    Verifies authorization, state, generates PDF, prevents duplicate sends,
    and logs immutable history.
    """
    invoice = get_invoice_by_id(db, invoice_id)

    if invoice.status == InvoiceStatusEnum.draft.value:
        raise HTTPException(
            status_code=400,
            detail="Cannot send an unissued draft invoice. Please issue the invoice first."
        )

    # Validate emails and check for newline injection
    clean_to = validate_email_address(to_email, "To")
    clean_cc = None
    if cc_email:
        clean_cc = ",".join([validate_email_address(e, "CC") for e in cc_email.split(",") if e.strip()])
    clean_bcc = None
    if bcc_email:
        clean_bcc = ",".join([validate_email_address(e, "BCC") for e in bcc_email.split(",") if e.strip()])

    if "\r" in subject or "\n" in subject:
        raise HTTPException(status_code=400, detail="Newline characters are not allowed in subject line")

    # Double-send protection (within 10 seconds to same recipient)
    recent_cutoff = datetime.now(timezone.utc) - timedelta(seconds=10)
    recent_send = db.query(CorporateInvoiceEmailLog).filter(
        CorporateInvoiceEmailLog.invoice_id == invoice.id,
        CorporateInvoiceEmailLog.recipient == clean_to,
        CorporateInvoiceEmailLog.sent_at >= recent_cutoff,
        CorporateInvoiceEmailLog.status == "sent"
    ).first()
    if recent_send:
        raise HTTPException(
            status_code=429,
            detail="An invoice email was just sent to this recipient. Please wait a few seconds before retrying."
        )

    # Generate verified official PDF
    try:
        pdf_bytes = generate_corporate_invoice_pdf(invoice, lab_settings)
        if not pdf_bytes or not pdf_bytes.startswith(b"%PDF-"):
            raise ValueError("Corrupted or empty PDF generated")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate invoice PDF attachment: {str(e)}")

    inv_num_clean = (invoice.invoice_number or "INVOICE").replace("/", "_").replace(" ", "_")
    attachment_name = f"PathLab_Invoice_{inv_num_clean}.pdf"

    # Generate or reuse live Cashfree payment link when requested and balance > 0
    payment_link_url = None
    payment_link_amt_str = None
    payment_link_id = None
    if (
        include_payment_link
        and settings.cashfree_configured
        and invoice.status != InvoiceStatusEnum.cancelled.value
        and invoice.outstanding_amount > Decimal("0.00")
    ):
        from backend.app.services import corporate_payment_link_service
        link_resp = corporate_payment_link_service.create_or_reuse_corporate_payment_link(
            db,
            invoice.id,
            amount=payment_link_amount,
            recipient_email=clean_to,
            current_user=current_user,
        )
        payment_link_url = link_resp.link_url
        payment_link_id = link_resp.link_id
        payment_link_amt_str = f"{link_resp.amount:,.2f}"
        if payment_link_url and payment_link_url not in message:
            message = (
                f"{message.rstrip()}\n\n"
                f"Pay Online Securely (Cashfree Payment Gateway):\n"
                f"• Payable Amount: ₹{payment_link_amt_str}\n"
                f"• Payment Link: {payment_link_url}\n"
                f"• Link Reference: {payment_link_id}"
            )

    # Context for EmailProvider
    email_provider = EmailProvider()
    context = {
        "invoice_number": invoice.invoice_number,
        "company_name": invoice.company.company_name if invoice.company else "Valued Organization",
        "camp_name": invoice.camp.camp_name if invoice.camp else "Diagnostic Camp",
        "invoice_date": invoice.invoice_date.strftime("%d-%b-%Y") if invoice.invoice_date else "",
        "due_date": invoice.due_date.strftime("%d-%b-%Y") if invoice.due_date else "",
        "grand_total": f"{invoice.grand_total:,.2f}",
        "paid_amount": f"{invoice.paid_amount:,.2f}",
        "outstanding_amount": f"{invoice.outstanding_amount:,.2f}",
        "payment_link_url": payment_link_url,
        "payment_link_amount": payment_link_amt_str,
        "payment_link_id": payment_link_id,
        "subject": subject,
        "text_content": message,
        "attachment_bytes": pdf_bytes,
        "attachment_name": attachment_name,
        "cc": clean_cc,
        "bcc": clean_bcc,
    }

    send_ok = False
    failure_err = None
    try:
        send_ok = email_provider.send("corporate_invoice", clean_to, context)
        if not send_ok:
            failure_err = "Email provider rejected delivery or Brevo API is unconfigured."
    except Exception as e:
        failure_err = str(e)
        send_ok = False

    email_log = CorporateInvoiceEmailLog(
        invoice_id=invoice.id,
        recipient=clean_to,
        cc=clean_cc,
        bcc=clean_bcc,
        subject=subject,
        body_preview=message[:500],
        attachment_name=attachment_name,
        status="sent" if send_ok else "failed",
        failure_reason=failure_err,
        retry_count=0,
        sent_by=current_user.id,
        sent_at=datetime.now(timezone.utc)
    )
    db.add(email_log)
    db.flush()

    audit_service.log(
        db, "corporate_invoice.email_dispatched" if send_ok else "corporate_invoice.email_failed",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice_email_log",
        entity_id=email_log.id,
        after={
            "invoice_id": str(invoice.id),
            "recipient": clean_to,
            "status": email_log.status
        }
    )
    db.commit()
    db.refresh(email_log)

    if not send_ok:
        raise HTTPException(
            status_code=502,
            detail=f"Email could not be delivered: {failure_err or 'Provider error'}. The failure has been recorded in email history."
        )

    return email_log


def retry_email_send(
    db: Session, log_id: uuid.UUID, current_user: User, lab_settings: Optional[dict] = None
) -> CorporateInvoiceEmailLog:
    """Retries a previously failed corporate invoice or refund email send."""
    old_log = db.query(CorporateInvoiceEmailLog).filter(CorporateInvoiceEmailLog.id == log_id).first()
    if not old_log:
        raise HTTPException(status_code=404, detail="Email record not found")

    # Detect if this failed email belongs to a corporate refund notification via AuditLog
    refund_audit = None
    recent_refund_audits = (
        db.query(AuditLog)
        .filter(
            AuditLog.entity_type == "corporate_payment_link",
            AuditLog.action.like("corporate_invoice.refund_%"),
        )
        .order_by(AuditLog.occurred_at.desc())
        .limit(100)
        .all()
    )
    for row in recent_refund_audits:
        if str((row.after_value or {}).get("email_log_id") or "") == str(old_log.id):
            refund_audit = row
            break

    email_provider = EmailProvider()
    if refund_audit and (refund_audit.after_value or {}).get("refund_event_type"):
        after_data = refund_audit.after_value or {}
        event_type = str(after_data["refund_event_type"])
        context = dict(after_data.get("email_context") or {})
        context["subject"] = old_log.subject
        context["text_content"] = old_log.body_preview or context.get("text_content")
        context["cc"] = old_log.cc
        context["bcc"] = old_log.bcc
    else:
        invoice = get_invoice_by_id(db, old_log.invoice_id)
        pdf_bytes = generate_corporate_invoice_pdf(invoice, lab_settings)
        inv_num_clean = (invoice.invoice_number or "INVOICE").replace("/", "_").replace(" ", "_")
        attachment_name = f"PathLab_Invoice_{inv_num_clean}.pdf"
        event_type = "corporate_invoice"
        context = {
            "invoice_number": invoice.invoice_number,
            "company_name": invoice.company.company_name if invoice.company else "Valued Organization",
            "subject": old_log.subject,
            "text_content": old_log.body_preview,
            "attachment_bytes": pdf_bytes,
            "attachment_name": attachment_name,
            "cc": old_log.cc,
            "bcc": old_log.bcc,
        }

    send_ok = False
    failure_err = None
    try:
        send_ok = email_provider.send(event_type, old_log.recipient, context)
        if not send_ok:
            failure_err = "Email provider rejected delivery."
    except Exception as e:
        failure_err = str(e)
        send_ok = False

    old_log.retry_count += 1
    old_log.status = "sent" if send_ok else "failed"
    old_log.failure_reason = failure_err
    old_log.sent_at = datetime.now(timezone.utc)
    old_log.sent_by = current_user.id
    db.flush()

    audit_service.log(
        db, "corporate_invoice.email_retried",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice_email_log",
        entity_id=old_log.id,
        after={"status": old_log.status, "retry_count": old_log.retry_count, "event_type": event_type}
    )
    if send_ok and refund_audit and refund_audit.entity_id:
        after_data = dict(refund_audit.after_value or {})
        stage = str(after_data.get("stage") or "")
        sent_action = {
            "initiated": "corporate_invoice.refund_initiated_emailed",
            "success": "corporate_invoice.refund_success_emailed",
            "failed": "corporate_invoice.refund_failed_emailed",
        }.get(stage)
        if sent_action:
            audit_service.log(
                db,
                sent_action,
                actor_user_id=current_user.id,
                entity_type="corporate_payment_link",
                entity_id=refund_audit.entity_id,
                after={
                    "invoice_id": str(old_log.invoice_id),
                    "refund_key": after_data.get("refund_key"),
                    "email_log_id": str(old_log.id),
                    "retried": True,
                },
                sync=True,
            )
    db.commit()
    db.refresh(old_log)

    if not send_ok:
        raise HTTPException(status_code=502, detail=f"Retry email delivery failed: {failure_err}")

    return old_log


# ── Automated Corporate Payment Success Receipt Emailing ───────────────────────


def _is_valid_email(val: Optional[str]) -> Optional[str]:
    if not val:
        return None
    cleaned = str(val).strip()
    if "\r" in cleaned or "\n" in cleaned or len(cleaned) > 254:
        return None
    if not EMAIL_REGEX.match(cleaned):
        return None
    return cleaned


def _format_corp_mode_label(payment: CorporatePayment, bank_or_method: Optional[str] = None) -> str:
    raw = str(payment.payment_mode or "").strip().lower()
    mapping = {
        "upi": "Online UPI / Cashfree Gateway" if "cashfree" in (bank_or_method or "").lower() or "cashfree" in (payment.notes or "").lower() else "UPI",
        "neft": "NEFT",
        "rtgs": "RTGS",
        "bank_transfer": "Bank Transfer",
        "cheque": "Cheque",
        "dd": "Demand Draft",
        "cash": "Cash",
        "card": "Card",
    }
    label = mapping.get(raw, raw.upper() if raw else "Payment")
    if payment.bank_name and payment.bank_name.lower() not in label.lower():
        return f"{label} ({payment.bank_name})"
    return label


def queue_corporate_payment_receipt_email(
    db: Session,
    *,
    invoice_id: uuid.UUID,
    payment_id: uuid.UUID,
    recipient_override: Optional[str] = None,
    link_id: Optional[str] = None,
    cashfree_order_id: Optional[str] = None,
    cf_payment_id: Optional[str] = None,
    bank_reference: Optional[str] = None,
    payment_method: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
) -> None:
    """Buffer a corporate payment receipt email to send cleanly after DB commit."""
    pending: List[Dict[str, Any]] = db.info.setdefault("_corp_payment_receipt_events", [])
    if any(str(ev.get("payment_id")) == str(payment_id) for ev in pending):
        return
    pending.append({
        "invoice_id": invoice_id,
        "payment_id": payment_id,
        "recipient_override": recipient_override,
        "link_id": link_id,
        "cashfree_order_id": cashfree_order_id,
        "cf_payment_id": cf_payment_id,
        "bank_reference": bank_reference,
        "payment_method": payment_method,
        "actor_user_id": actor_user_id,
    })


def send_corporate_payment_receipt_email(
    db: Session,
    *,
    invoice_id: uuid.UUID,
    payment_id: uuid.UUID,
    recipient_override: Optional[str] = None,
    link_id: Optional[str] = None,
    cashfree_order_id: Optional[str] = None,
    cf_payment_id: Optional[str] = None,
    bank_reference: Optional[str] = None,
    payment_method: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
) -> Optional[CorporateInvoiceEmailLog]:
    """
    Idempotently email the updated Paid/Partially-Paid Tax Invoice PDF and payment confirmation
    to the company's official email (plus link recipient CC if different).
    Never raises on provider failures so payment settlement commits safely.
    """
    already_sent = (
        db.query(AuditLog.id)
        .filter(
            AuditLog.entity_type == "corporate_payment",
            AuditLog.entity_id == payment_id,
            AuditLog.action == "corporate_invoice.payment_receipt_emailed",
        )
        .first()
    )
    if already_sent:
        return None

    invoice = get_invoice_by_id(db, invoice_id)
    payment = db.query(CorporatePayment).filter(CorporatePayment.id == payment_id).first()
    if not payment:
        return None

    comp_email = _is_valid_email(invoice.company.email if invoice.company else None)
    override_email = _is_valid_email(recipient_override)
    to_email = comp_email or override_email
    if not to_email:
        logger.warning(
            "Skipping corporate payment receipt email for invoice %s: no valid company/recipient email.",
            invoice.invoice_number,
        )
        return None

    cc_email = (
        override_email
        if (comp_email and override_email and override_email.lower() != comp_email.lower())
        else None
    )

    lab_settings: Optional[dict] = None
    try:
        from backend.app.core.lab_settings import get_effective_lab_settings
        lab_settings = get_effective_lab_settings()
    except Exception:
        lab_settings = None
    lab_name = (lab_settings or {}).get("lab_name") or "Akriti Diagnostics Center"

    inv_num = invoice.invoice_number or "INVOICE"
    inv_num_clean = inv_num.replace("/", "_").replace(" ", "_")
    attachment_name = f"PathLab_Invoice_{inv_num_clean}.pdf"
    pdf_bytes: Optional[bytes] = None
    try:
        generated = generate_corporate_invoice_pdf(invoice, lab_settings)
        if generated and generated.startswith(b"%PDF-"):
            pdf_bytes = generated
    except Exception as pdf_exc:
        logger.warning("Could not generate PDF for automated corporate receipt %s: %s", inv_num, pdf_exc)

    outstanding_dec = Decimal(str(invoice.outstanding_amount or 0)).quantize(Decimal("0.01"))
    is_fully_paid = (invoice.status == InvoiceStatusEnum.paid.value) or (
        Decimal(str(invoice.grand_total or 0)) > 0 and outstanding_dec == Decimal("0.00")
    )
    amt_now_str = f"{Decimal(str(payment.amount or 0)):,.2f}"
    subject = (
        f"Payment Confirmed · Paid Tax Invoice & Receipt {inv_num} – {lab_name}"
        if is_fully_paid
        else f"Payment Received (₹{amt_now_str}) · Updated Invoice {inv_num} – {lab_name}"
    )

    if payment.payment_date:
        pay_date_display = payment.payment_date.strftime("%d-%b-%Y")
    else:
        pay_date_display = datetime.now(IST).strftime("%d-%b-%Y")

    tx_ref = cf_payment_id or payment.transaction_reference or ""
    order_or_link_ref = " / ".join([x for x in (cashfree_order_id, link_id) if x])
    mode_label = _format_corp_mode_label(payment, payment_method)
    comp_name = invoice.company.company_name if invoice.company else "Valued Organization"
    camp_name = invoice.camp.camp_name if invoice.camp else "Corporate Diagnostic Services"
    contact_name = (
        invoice.company.contact_person
        if (invoice.company and getattr(invoice.company, "contact_person", None))
        else ""
    )
    greeting = f"Dear {contact_name} ({comp_name})," if contact_name else f"Dear {comp_name},"

    text_content = (
        f"{greeting}\n\n"
        f"Payment Confirmed — {lab_name}\n"
        f"• Invoice Number: {inv_num}\n"
        f"• Amount Received: ₹{amt_now_str}\n"
        f"• Payment Mode: {mode_label}\n"
        f"• Payment Date: {pay_date_display}\n"
        + (f"• Bank / UTR Reference: {bank_reference}\n" if bank_reference else "")
        + f"• Total Invoice Amount: ₹{Decimal(str(invoice.grand_total or 0)):,.2f}\n"
        + f"• Total Paid to Date: ₹{Decimal(str(invoice.paid_amount or 0)):,.2f}\n"
        + f"• Remaining Balance: ₹{outstanding_dec:,.2f}\n\n"
        + (
            "Your invoice has been marked PAID IN FULL. The updated official PDF is attached for your tax and accounting records.\n"
            if is_fully_paid
            else "The payment has been credited to your invoice ledger. The updated official PDF is attached.\n"
        )
        + f"\nAccounts Department — {lab_name}"
    )

    context = {
        "invoice_number": inv_num,
        "company_name": comp_name,
        "camp_name": camp_name,
        "payment_amount": amt_now_str,
        "payment_mode_label": mode_label,
        "payment_date_display": pay_date_display,
        "cf_payment_id": tx_ref,
        "bank_reference": bank_reference or "",
        "order_or_link_ref": order_or_link_ref,
        "grand_total": f"{Decimal(str(invoice.grand_total or 0)):,.2f}",
        "paid_amount": f"{Decimal(str(invoice.paid_amount or 0)):,.2f}",
        "outstanding_amount": f"{outstanding_dec:,.2f}",
        "is_fully_paid": is_fully_paid,
        "subject": subject,
        "text_content": text_content,
        "cc": cc_email,
    }
    if pdf_bytes:
        context["attachment_bytes"] = pdf_bytes
        context["attachment_name"] = attachment_name

    email_provider = EmailProvider()
    send_ok = False
    failure_err = None
    try:
        send_ok = email_provider.send("corporate_payment_success", to_email, context)
        if not send_ok:
            failure_err = "Email provider rejected delivery or Brevo API is unconfigured."
    except Exception as exc:
        failure_err = str(exc)
        send_ok = False

    sender_id = actor_user_id or payment.recorded_by or invoice.created_by
    email_log = CorporateInvoiceEmailLog(
        invoice_id=invoice.id,
        recipient=to_email,
        cc=cc_email,
        bcc=None,
        subject=subject,
        body_preview=text_content[:500],
        attachment_name=attachment_name if pdf_bytes else "Payment_Receipt.txt",
        status="sent" if send_ok else "failed",
        failure_reason=failure_err,
        retry_count=0,
        sent_by=sender_id,
        sent_at=datetime.now(timezone.utc),
    )
    db.add(email_log)
    db.flush()

    audit_service.log(
        db,
        "corporate_invoice.payment_receipt_emailed" if send_ok else "corporate_invoice.payment_receipt_email_failed",
        actor_user_id=sender_id,
        entity_type="corporate_payment",
        entity_id=payment.id,
        after={
            "invoice_id": str(invoice.id),
            "invoice_number": inv_num,
            "recipient": to_email,
            "cc": cc_email,
            "amount": amt_now_str,
            "status": email_log.status,
            "email_log_id": str(email_log.id),
        },
        sync=True,
    )
    db.commit()
    db.refresh(email_log)
    return email_log


def flush_corporate_payment_receipt_emails(db: Session) -> None:
    """Send all queued corporate payment receipt emails after DB transaction commit."""
    pending = db.info.pop("_corp_payment_receipt_events", None)
    if not pending:
        return
    for ev in pending:
        try:
            send_corporate_payment_receipt_email(
                db,
                invoice_id=ev["invoice_id"],
                payment_id=ev["payment_id"],
                recipient_override=ev.get("recipient_override"),
                link_id=ev.get("link_id"),
                cashfree_order_id=ev.get("cashfree_order_id"),
                cf_payment_id=ev.get("cf_payment_id"),
                bank_reference=ev.get("bank_reference"),
                payment_method=ev.get("payment_method"),
                actor_user_id=ev.get("actor_user_id"),
            )
        except Exception:
            logger.exception("Failed sending corporate payment receipt email for payment %s", ev.get("payment_id"))
            try:
                db.rollback()
            except Exception:
                pass


# ── Automated Corporate Refund Emails (Initiated / Success / Failed) ───────────


_REFUND_STAGE_META = {
    "initiated": (
        "corporate_refund_initiated",
        "corporate_invoice.refund_initiated_emailed",
        "corporate_invoice.refund_initiated_email_failed",
    ),
    "success": (
        "corporate_refund_success",
        "corporate_invoice.refund_success_emailed",
        "corporate_invoice.refund_success_email_failed",
    ),
    "failed": (
        "corporate_refund_failed",
        "corporate_invoice.refund_failed_emailed",
        "corporate_invoice.refund_failed_email_failed",
    ),
}


def queue_corporate_refund_email(
    db: Session,
    *,
    link_record_id: uuid.UUID,
    stage: str,
    refund_id: Optional[str] = None,
    cf_refund_id: Optional[str] = None,
    refund_status: Optional[str] = None,
    refund_amount: Optional[Decimal] = None,
    refund_reason: Optional[str] = None,
    bank_reference: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    occurred_at: Optional[datetime] = None,
) -> None:
    """Buffer a corporate refund email notification to dispatch after DB transaction commit."""
    if stage not in _REFUND_STAGE_META:
        return
    pending: List[Dict[str, Any]] = db.info.setdefault("_corp_refund_email_events", [])
    dedup_key = f"{link_record_id}:{stage}:{refund_id or cf_refund_id or ''}"
    if any(ev.get("_dedup_key") == dedup_key for ev in pending):
        return
    pending.append({
        "_dedup_key": dedup_key,
        "link_record_id": link_record_id,
        "stage": stage,
        "refund_id": refund_id,
        "cf_refund_id": cf_refund_id,
        "refund_status": refund_status,
        "refund_amount": str(refund_amount) if refund_amount is not None else None,
        "refund_reason": refund_reason,
        "bank_reference": bank_reference,
        "actor_user_id": actor_user_id,
        "occurred_at": occurred_at or datetime.now(timezone.utc),
    })


def send_corporate_refund_email(
    db: Session,
    *,
    link_record_id: uuid.UUID,
    stage: str,
    refund_id: Optional[str] = None,
    cf_refund_id: Optional[str] = None,
    refund_status: Optional[str] = None,
    refund_amount: Optional[Any] = None,
    refund_reason: Optional[str] = None,
    bank_reference: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
    occurred_at: Optional[datetime] = None,
) -> Optional[CorporateInvoiceEmailLog]:
    """
    Idempotently send a corporate refund notification email (initiated, success, or failed)
    to the company's billing email (with link recipient CC if distinct).
    """
    meta = _REFUND_STAGE_META.get(stage)
    if not meta:
        return None
    event_type, sent_action, failed_action = meta

    link_row = (
        db.query(CorporatePaymentLink)
        .filter(CorporatePaymentLink.id == link_record_id)
        .first()
    )
    if not link_row:
        return None

    refund_ref = (refund_id or link_row.refund_id or cf_refund_id or link_row.cf_refund_id or "").strip()
    refund_key = f"{stage}:{refund_ref or link_row.link_id}"

    existing_sent = (
        db.query(AuditLog)
        .filter(
            AuditLog.entity_type == "corporate_payment_link",
            AuditLog.entity_id == link_row.id,
            AuditLog.action == sent_action,
        )
        .all()
    )
    if any((row.after_value or {}).get("refund_key") == refund_key for row in existing_sent):
        return None

    invoice = get_invoice_by_id(db, link_row.invoice_id)
    comp_email = _is_valid_email(invoice.company.email if invoice.company else None)
    override_email = _is_valid_email(link_row.recipient_email)
    to_email = comp_email or override_email
    if not to_email:
        logger.warning(
            "Skipping corporate refund (%s) email for invoice %s: no valid company/recipient email.",
            stage,
            invoice.invoice_number,
        )
        return None

    cc_email = (
        override_email
        if (comp_email and override_email and override_email.lower() != comp_email.lower())
        else None
    )

    inv_num = invoice.invoice_number or "INVOICE"
    comp_name = invoice.company.company_name if invoice.company else "Valued Organization"
    contact_name = (
        invoice.company.contact_person
        if (invoice.company and getattr(invoice.company, "contact_person", None))
        else ""
    )
    greeting = f"Dear {contact_name} ({comp_name})," if contact_name else f"Dear {comp_name},"

    ref_amt_dec = Decimal(str(refund_amount if refund_amount is not None else (link_row.refund_amount or link_row.amount_paid or link_row.amount or 0))).quantize(Decimal("0.01"))
    orig_amt_dec = Decimal(str(link_row.amount_paid or link_row.amount or 0)).quantize(Decimal("0.01"))
    outstanding_dec = Decimal(str(invoice.outstanding_amount or 0)).quantize(Decimal("0.01"))
    inv_status_label = str(invoice.status or "issued").replace("_", " ").upper()

    ref_amt_str = f"{ref_amt_dec:,.2f}"
    orig_amt_str = f"{orig_amt_dec:,.2f}"
    balance_str = f"{outstanding_dec:,.2f}"
    inv_date_display = invoice.invoice_date.strftime("%d-%b-%Y") if invoice.invoice_date else "-"

    dt = occurred_at or datetime.now(timezone.utc)
    dt_ist = dt.astimezone(IST) if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone(IST)
    timestamp_display = dt_ist.strftime("%d-%b-%Y %I:%M %p IST")

    pay_ref = " / ".join([x for x in (link_row.cf_payment_id, link_row.cashfree_order_id) if x]) or link_row.link_id
    refund_ref_display = " / ".join(dict.fromkeys([x for x in (refund_id or link_row.refund_id, cf_refund_id or link_row.cf_refund_id) if x])) or "N/A"
    reason_val = (refund_reason or link_row.refund_reason or "Corporate billing adjustment").strip()
    r_status_val = str(refund_status or link_row.refund_status or stage).upper()
    utr_val = str(bank_reference or "").strip()

    try:
        from backend.app.core.lab_settings import get_effective_lab_settings
        lab_name = get_effective_lab_settings().get("lab_name") or "Akriti Diagnostics Center"
    except Exception:
        lab_name = "Akriti Diagnostics Center"

    if stage == "initiated":
        subject = f"Corporate Refund Initiated — Invoice {inv_num} | {lab_name.upper()}"
        text_content = (
            f"{greeting}\n\n"
            f"Corporate Refund Initiated — {lab_name}\n"
            f"• Organization: {comp_name}\n"
            f"• Invoice Number: {inv_num} (Date: {inv_date_display})\n"
            f"• Refund Amount: ₹{ref_amt_str}\n"
            f"• Original Payment Amount: ₹{orig_amt_str}\n"
            f"• Cashfree Payment / Order Ref: {pay_ref}\n"
            f"• Cashfree Refund Reference: {refund_ref_display}\n"
            f"• Refund Reason: {reason_val}\n"
            f"• Initiated At: {timestamp_display}\n"
            f"• Expected Timeline: 5–7 business days to original payment source\n"
            f"• Updated Invoice Balance: ₹{balance_str} ({inv_status_label})\n\n"
            f"You will receive a confirmation email once the refund settles.\n\n"
            f"Accounts Department — {lab_name}"
        )
    elif stage == "success":
        subject = f"Corporate Refund Successful — Invoice {inv_num} | {lab_name.upper()}"
        text_content = (
            f"{greeting}\n\n"
            f"Corporate Refund Successful — {lab_name}\n"
            f"• Organization: {comp_name}\n"
            f"• Invoice Number: {inv_num}\n"
            f"• Refund Amount: ₹{ref_amt_str}\n"
            f"• Cashfree Refund Reference: {refund_ref_display}\n"
            f"• Cashfree Payment / Order Ref: {pay_ref}\n"
            + (f"• Bank / ARN / UTR Reference: {utr_val}\n" if utr_val else "")
            + f"• Completed At: {timestamp_display}\n"
            f"• Refund Status: {r_status_val}\n"
            f"• Updated Invoice Balance: ₹{balance_str} ({inv_status_label})\n\n"
            f"Accounts Department — {lab_name}"
        )
    else:
        subject = f"Corporate Refund Update — Invoice {inv_num} | {lab_name.upper()}"
        text_content = (
            f"{greeting}\n\n"
            f"Corporate Refund Update — {lab_name}\n"
            f"• Organization: {comp_name}\n"
            f"• Invoice Number: {inv_num}\n"
            f"• Attempted Refund Amount: ₹{ref_amt_str}\n"
            f"• Cashfree Refund Reference: {refund_ref_display}\n"
            f"• Cashfree Payment / Order Ref: {pay_ref}\n"
            f"• Gateway Status: {r_status_val}\n"
            f"• Updated At: {timestamp_display}\n"
            f"• Restored Invoice Balance: ₹{balance_str} ({inv_status_label})\n\n"
            f"The refund could not be completed, so the invoice ledger remains settled/unchanged. "
            f"Please contact {lab_name} Accounts Support for assistance.\n\n"
            f"Accounts Department — {lab_name}"
        )

    safe_context = {
        "invoice_number": inv_num,
        "company_name": comp_name,
        "refund_amount": ref_amt_str,
        "original_amount": orig_amt_str,
        "refund_reference": refund_ref_display,
        "payment_reference": pay_ref,
        "bank_reference": utr_val,
        "refund_reason": reason_val,
        "timestamp_display": timestamp_display,
        "invoice_date_display": inv_date_display,
        "outstanding_amount": balance_str,
        "invoice_status": inv_status_label,
        "refund_status": r_status_val,
    }
    send_ctx = {
        **safe_context,
        "subject": subject,
        "text_content": text_content,
        "cc": cc_email,
    }

    email_provider = EmailProvider()
    send_ok = False
    failure_err = None
    try:
        send_ok = email_provider.send(event_type, to_email, send_ctx)
        if not send_ok:
            failure_err = "Email provider rejected delivery or Brevo API is unconfigured."
    except Exception as exc:
        failure_err = str(exc)
        send_ok = False

    sender_id = actor_user_id or link_row.created_by or invoice.created_by
    email_log = CorporateInvoiceEmailLog(
        invoice_id=invoice.id,
        recipient=to_email,
        cc=cc_email,
        bcc=None,
        subject=subject[:255],
        body_preview=text_content[:500],
        attachment_name=None,
        status="sent" if send_ok else "failed",
        failure_reason=failure_err,
        retry_count=0,
        sent_by=sender_id,
        sent_at=datetime.now(timezone.utc),
    )
    db.add(email_log)
    db.flush()

    audit_service.log(
        db,
        sent_action if send_ok else failed_action,
        actor_user_id=sender_id,
        entity_type="corporate_payment_link",
        entity_id=link_row.id,
        after={
            "invoice_id": str(invoice.id),
            "invoice_number": inv_num,
            "stage": stage,
            "refund_key": refund_key,
            "refund_event_type": event_type,
            "recipient": to_email,
            "cc": cc_email,
            "status": email_log.status,
            "email_log_id": str(email_log.id),
            "email_context": safe_context,
        },
        sync=True,
    )
    db.commit()
    db.refresh(email_log)
    return email_log


def flush_corporate_refund_emails(db: Session) -> None:
    """Send all queued corporate refund notification emails after DB commit."""
    pending = db.info.pop("_corp_refund_email_events", None)
    if not pending:
        return
    for ev in pending:
        try:
            send_corporate_refund_email(
                db,
                link_record_id=ev["link_record_id"],
                stage=ev["stage"],
                refund_id=ev.get("refund_id"),
                cf_refund_id=ev.get("cf_refund_id"),
                refund_status=ev.get("refund_status"),
                refund_amount=ev.get("refund_amount"),
                refund_reason=ev.get("refund_reason"),
                bank_reference=ev.get("bank_reference"),
                actor_user_id=ev.get("actor_user_id"),
                occurred_at=ev.get("occurred_at"),
            )
        except Exception:
            logger.exception("Failed sending corporate refund (%s) email for link %s", ev.get("stage"), ev.get("link_record_id"))
            try:
                db.rollback()
            except Exception:
                pass


def pop_pending_corporate_emails(db: Session) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Drain queued receipt & refund email payloads from session without executing I/O yet."""
    receipts = list(db.info.pop("_corp_payment_receipt_events", None) or [])
    refunds = list(db.info.pop("_corp_refund_email_events", None) or [])
    return receipts, refunds


def dispatch_corporate_email_batch(
    receipts: List[Dict[str, Any]],
    refunds: List[Dict[str, Any]],
) -> None:
    """
    BackgroundTasks / worker entrypoint: opens its own short-lived DB session after HTTP response
    so webhook/API latency & primary DB pools are never held by PDF rendering or SMTP/Brevo I/O.
    """
    if not receipts and not refunds:
        return
    from backend.app.core.db import SessionLocal
    with SessionLocal() as db:
        if receipts:
            db.info["_corp_payment_receipt_events"] = receipts
            flush_corporate_payment_receipt_emails(db)
        if refunds:
            db.info["_corp_refund_email_events"] = refunds
            flush_corporate_refund_emails(db)


def flush_all_corporate_emails(db: Session) -> None:
    """Flush both queued corporate payment receipt and refund notification emails."""
    flush_corporate_payment_receipt_emails(db)
    flush_corporate_refund_emails(db)
