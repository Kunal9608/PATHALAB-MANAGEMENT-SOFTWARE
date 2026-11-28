"""
Corporate Invoice Email Service.
Integrates with existing EmailProvider (Brevo), enforces header injection protection,
generates verified PDF attachment, prevents accidental double-send, and maintains audit trail.
"""
import re
import uuid
from decimal import Decimal
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any
from sqlalchemy.orm import Session
from fastapi import HTTPException

from backend.app.models.user import User
from backend.app.models.corporate_billing import CorporateInvoice, CorporateInvoiceEmailLog, InvoiceStatusEnum
from backend.app.services.corporate_billing_service import get_invoice_by_id
from backend.app.services.corporate_pdf_service import generate_corporate_invoice_pdf
from backend.app.services.notification_service import EmailProvider
from backend.app.services import audit_service
from backend.app.config import settings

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


def get_default_email_template(invoice: CorporateInvoice) -> Dict[str, str]:
    """Generates default subject and body with safe variable substitution reflecting payment status."""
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
        subject = f"Official Paid Tax Invoice & Payment Receipt {inv_num} – Akriti Diagnostics Center | PathLab"
        status_note = "Payment Status: FULLY PAID (Zero Balance Outstanding)"
        intro_line = f"Full payment has been received and cleared. Please find attached the official Paid Tax Invoice and payment receipt for diagnostic services provided during {camp_name}."
    elif is_part_paid:
        subject = f"Updated Tax Invoice (Partially Paid) {inv_num} – Akriti Diagnostics Center | PathLab"
        status_note = f"Payment Status: PARTIALLY PAID (Remaining Due: ₹{outstanding_amt})"
        intro_line = f"Please find attached the updated Tax Invoice reflecting recent payments for diagnostic services provided during {camp_name}."
    else:
        subject = f"Invoice {inv_num} – Akriti Diagnostics Center | PathLab"
        status_note = f"Payment Status: PENDING (Due Date: {due_date})"
        intro_line = f"Please find attached the commercial tax invoice for diagnostic services provided during {camp_name}."

    contact_name = invoice.company.contact_person if (invoice.company and getattr(invoice.company, "contact_person", None)) else ""
    greeting = f"Dear {contact_name} ({comp_name})," if contact_name else f"Dear {comp_name},"

    message = f"""{greeting}

Greetings from Akriti Diagnostics Center.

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

Thank you for choosing Akriti Diagnostics Center.

Accounts Department — Akriti Diagnostics Center"""

    return {
        "subject": subject,
        "message": message,
        "to_email": invoice.company.email if invoice.company else "",
        "attachment_name": f"PathLab_Invoice_{inv_num.replace('/', '_')}.pdf"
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
    lab_settings: Optional[dict] = None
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
    """Retries a previously failed corporate invoice email send."""
    old_log = db.query(CorporateInvoiceEmailLog).filter(CorporateInvoiceEmailLog.id == log_id).first()
    if not old_log:
        raise HTTPException(status_code=404, detail="Email record not found")

    invoice = get_invoice_by_id(db, old_log.invoice_id)
    pdf_bytes = generate_corporate_invoice_pdf(invoice, lab_settings)
    inv_num_clean = (invoice.invoice_number or "INVOICE").replace("/", "_").replace(" ", "_")
    attachment_name = f"PathLab_Invoice_{inv_num_clean}.pdf"

    email_provider = EmailProvider()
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
        send_ok = email_provider.send("corporate_invoice", old_log.recipient, context)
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
        after={"status": old_log.status, "retry_count": old_log.retry_count}
    )
    db.commit()
    db.refresh(old_log)

    if not send_ok:
        raise HTTPException(status_code=502, detail=f"Retry email delivery failed: {failure_err}")

    return old_log
