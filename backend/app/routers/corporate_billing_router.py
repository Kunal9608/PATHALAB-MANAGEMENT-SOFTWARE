"""
FastAPI Router for Corporate & Government Bulk Billing Module.
Strict Admin RBAC, input validation, audit logging, BOLA/IDOR protection.
"""
import uuid
import io
from typing import Optional, List
from datetime import date
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.app.config import settings
from backend.app.core.db import SessionLocal, get_db
from backend.app.core.limiter import get_payment_rate_limit_key, limiter
from backend.app.dependencies import get_idempotency_key, require_admin, require_admin_stateless
from backend.app.models.user import User
from backend.app.schemas.corporate_billing import (
    CompanyCreateSchema, CompanyUpdateSchema, CompanyResponseSchema,
    CampCreateSchema, CampUpdateSchema, CampResponseSchema,
    InvoiceCreateDraftSchema, InvoiceUpdateDraftSchema,
    InvoiceResponseSchema, InvoiceListResponse,
    PaymentCreateSchema, PaymentResponseSchema,
    SendInvoiceEmailSchema, EmailLogResponseSchema,
    InvoiceCancelSchema, CorporateDashboardStats,
    CorporatePaymentLinkGenerateRequest, CorporatePaymentLinkResponse,
)
from backend.app.services import corporate_billing_service as cb_service
from backend.app.services import corporate_pdf_service as pdf_service
from backend.app.services import corporate_email_service as email_service
from backend.app.services import corporate_payment_link_service as corp_link_service
from backend.app.services import idempotency_service

def _get_lab_settings():
    from backend.app.main import _get_effective_lab_settings
    return _get_effective_lab_settings()

router = APIRouter(prefix="/corporate-billing", tags=["Corporate & Bulk Billing"])


# ── Dashboard Statistics ──────────────────────────────────────────────────────

@router.get("/dashboard", response_model=CorporateDashboardStats)
def get_dashboard_summary(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Live PostgreSQL KPIs for corporate billing."""
    return cb_service.get_corporate_dashboard_stats(db)


PINCODE_CACHE = {
    "814133": {"pincode": "814133", "city": "Godda", "district": "Godda", "state": "Jharkhand", "country": "India"},
    "110001": {"pincode": "110001", "city": "New Delhi", "district": "Central Delhi", "state": "Delhi", "country": "India"},
    "834001": {"pincode": "834001", "city": "Ranchi", "district": "Ranchi", "state": "Jharkhand", "country": "India"},
    "800001": {"pincode": "800001", "city": "Patna", "district": "Patna", "state": "Bihar", "country": "India"},
    "700001": {"pincode": "700001", "city": "Kolkata", "district": "Kolkata", "state": "West Bengal", "country": "India"},
    "400001": {"pincode": "400001", "city": "Mumbai", "district": "Mumbai", "state": "Maharashtra", "country": "India"},
}

@router.get("/pincode/{pincode}")
def lookup_pincode(
    pincode: str,
    current_user: User = Depends(require_admin)
):
    """Admin only: Auto-detect City, District, State from Indian 6-digit PIN Code."""
    import re, urllib.request, json
    clean_pin = re.sub(r"\D", "", pincode)
    if len(clean_pin) != 6:
        raise HTTPException(status_code=400, detail="Invalid PIN Code: must be exactly 6 digits")

    if clean_pin in PINCODE_CACHE:
        return PINCODE_CACHE[clean_pin]

    try:
        url = f"https://api.postalpincode.in/pincode/{clean_pin}"
        req = urllib.request.Request(url, headers={"User-Agent": "AkritiLabOS/1.0"})
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data and isinstance(data, list) and data[0].get("Status") == "Success":
                po_list = data[0].get("PostOffice", [])
                if po_list:
                    po = po_list[0]
                    result = {
                        "pincode": clean_pin,
                        "city": po.get("District") or po.get("Name") or "",
                        "district": po.get("District") or "",
                        "state": po.get("State") or "",
                        "country": "India"
                    }
                    if len(PINCODE_CACHE) < 2000:
                        PINCODE_CACHE[clean_pin] = result
                    return result
    except Exception:
        pass

    return {
        "pincode": clean_pin,
        "city": "",
        "district": "",
        "state": "",
        "country": "India"
    }


# ── Company Profiles Master ───────────────────────────────────────────────────

@router.get("/companies", response_model=List[CompanyResponseSchema])
def list_companies(
    search: Optional[str] = Query(None, max_length=120, description="Search company name, contact, GSTIN, code"),
    org_type: Optional[str] = Query(None, description="Filter by organization type"),
    active_only: bool = Query(True),
    limit: int = Query(200, ge=1, le=500),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: List and search corporate organization profiles."""
    return cb_service.get_companies_with_financial_summary(
        db, search=search, org_type=org_type, active_only=active_only, limit=limit
    )


@router.post("/companies", response_model=CompanyResponseSchema, status_code=201)
def create_company_profile(
    payload: CompanyCreateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Create reusable corporate/government client profile."""
    company = cb_service.create_company(db, payload, current_user)
    return cb_service.get_company_with_financial_history(db, company.id)


@router.get("/companies/{company_id}", response_model=CompanyResponseSchema)
def get_company_profile(
    company_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: View company profile with full historical financial metrics."""
    return cb_service.get_company_with_financial_history(db, company_id)


@router.put("/companies/{company_id}", response_model=CompanyResponseSchema)
def update_company_profile(
    company_id: uuid.UUID,
    payload: CompanyUpdateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Update company profile information."""
    company = cb_service.update_company(db, company_id, payload, current_user)
    return cb_service.get_company_with_financial_history(db, company.id)


@router.get("/companies/{company_id}/camps", response_model=List[CampResponseSchema])
def list_company_camps(
    company_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: List all camps registered under a specific company."""
    return cb_service.get_camps_by_company(db, company_id)


# ── Camp Master ───────────────────────────────────────────────────────────────

@router.post("/camps", response_model=CampResponseSchema, status_code=201)
def create_camp_event(
    payload: CampCreateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Create new camp/event linked to an organization."""
    return cb_service.create_camp(db, payload, current_user)


@router.get("/camps/{camp_id}", response_model=CampResponseSchema)
def get_camp_details(
    camp_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: View camp details."""
    return cb_service.get_camp_by_id(db, camp_id)


@router.put("/camps/{camp_id}", response_model=CampResponseSchema)
def update_camp_details(
    camp_id: uuid.UUID,
    payload: CampUpdateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Update camp information."""
    return cb_service.update_camp(db, camp_id, payload, current_user)


# ── Invoice Operations ────────────────────────────────────────────────────────

@router.get("/invoices", response_model=InvoiceListResponse)
def list_invoices(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None, max_length=120, description="Search invoice #, company, camp, PO"),
    status: Optional[str] = Query(None, description="All, Draft, Issued, Unpaid, Partially Paid, Paid, Overdue, Cancelled"),
    company_id: Optional[uuid.UUID] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Paginated search and filtering for corporate invoices."""
    items, total, total_pages = cb_service.get_invoices_paginated(
        db, page=page, page_size=page_size, search=search, status=status,
        company_id=company_id, date_from=date_from, date_to=date_to
    )
    return InvoiceListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )


@router.post("/invoices/draft", response_model=InvoiceResponseSchema, status_code=201)
def create_draft(
    payload: InvoiceCreateDraftSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Save a new draft corporate bill with item breakdown."""
    inv = cb_service.create_draft_invoice(db, payload, current_user)
    return _build_invoice_response(inv)


@router.get("/invoices/{invoice_id}", response_model=InvoiceResponseSchema)
def get_invoice_details(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Get complete invoice breakdown, items, payments, and email logs."""
    inv = cb_service.get_invoice_by_id(db, invoice_id)
    return _build_invoice_response(inv)


@router.put("/invoices/{invoice_id}/draft", response_model=InvoiceResponseSchema)
def update_draft(
    invoice_id: uuid.UUID,
    payload: InvoiceUpdateDraftSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Update items and metadata on an unissued draft invoice."""
    inv = cb_service.update_draft_invoice(db, invoice_id, payload, current_user)
    return _build_invoice_response(inv)


@router.post("/invoices/{invoice_id}/issue", response_model=InvoiceResponseSchema)
def issue_official_invoice(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Formally issue invoice. Assigns sequential gapless invoice number."""
    inv = cb_service.issue_invoice(db, invoice_id, current_user)
    return _build_invoice_response(inv)


@router.post("/invoices/{invoice_id}/cancel", response_model=InvoiceResponseSchema)
def cancel_existing_invoice(
    invoice_id: uuid.UUID,
    payload: InvoiceCancelSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Cancel an invoice with mandatory cancellation reason."""
    inv = cb_service.cancel_invoice(db, invoice_id, payload, current_user)
    return _build_invoice_response(inv)


@router.post("/invoices/{invoice_id}/duplicate", response_model=InvoiceResponseSchema, status_code=201)
def duplicate_invoice(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Duplicate existing invoice items and configuration into a new draft."""
    inv = cb_service.duplicate_invoice_as_draft(db, invoice_id, current_user)
    return _build_invoice_response(inv)


# ── PDF Generation & Download ─────────────────────────────────────────────────

@router.get("/invoices/{invoice_id}/pdf")
def download_invoice_pdf(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """
    Admin only: Generate and download official Akriti Diagnostics Center PDF.
    Secure authenticated access only.
    """
    invoice = cb_service.get_invoice_by_id(db, invoice_id)
    lab_settings = _get_lab_settings()
    pdf_bytes = pdf_service.generate_corporate_invoice_pdf(invoice, lab_settings)

    inv_num_clean = (invoice.invoice_number or "DRAFT").replace("/", "_").replace(" ", "_")
    filename = f"PathLab_Invoice_{inv_num_clean}.pdf"

    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0"
        }
    )


# ── Payments ──────────────────────────────────────────────────────────────────

@router.post("/invoices/{invoice_id}/payments", response_model=PaymentResponseSchema, status_code=201)
def record_invoice_payment(
    invoice_id: uuid.UUID,
    payload: PaymentCreateSchema,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """Admin only: Record payment against an issued invoice with strict overpayment protection."""
    def _do():
        payment = cb_service.record_payment(db, invoice_id, payload, current_user)
        return PaymentResponseSchema(
            id=payment.id,
            invoice_id=payment.invoice_id,
            amount=payment.amount,
            payment_date=payment.payment_date,
            payment_mode=payment.payment_mode,
            transaction_reference=payment.transaction_reference,
            bank_name=payment.bank_name,
            cheque_number=payment.cheque_number,
            notes=payment.notes,
            recorded_by=payment.recorded_by,
            recorded_by_name=current_user.name,
            created_at=payment.created_at
        )

    if idempotency_key:
        op = f"POST:/corporate-billing/invoices/{invoice_id}/payments"
        req_hash = idempotency_service.compute_request_hash(payload.model_dump(mode="json"), endpoint=op)
        return idempotency_service.with_idempotency(
            idempotency_key,
            str(current_user.id),
            _do,
            db=db,
            operation=op,
            request_hash=req_hash,
        )
    return _do()


@router.get("/invoices/{invoice_id}/payments", response_model=List[PaymentResponseSchema])
def list_invoice_payments(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: View full payment history for an invoice."""
    invoice = cb_service.get_invoice_by_id(db, invoice_id)
    res = []
    for p in invoice.payments:
        res.append(PaymentResponseSchema(
            id=p.id,
            invoice_id=p.invoice_id,
            amount=p.amount,
            payment_date=p.payment_date,
            payment_mode=p.payment_mode,
            transaction_reference=p.transaction_reference,
            bank_name=p.bank_name,
            cheque_number=p.cheque_number,
            notes=p.notes,
            recorded_by=p.recorded_by,
            recorded_by_name=p.recorder.name if p.recorder else "Admin",
            created_at=p.created_at
        ))
    return res


# ── Email Operations ──────────────────────────────────────────────────────────

@router.get("/invoices/{invoice_id}/email-preview")
def get_email_preview(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Returns default email template, recipient, subject, and Cashfree link state."""
    invoice = cb_service.get_invoice_by_id(db, invoice_id)
    active_link = corp_link_service.get_latest_active_link_for_invoice(
        db, invoice_id, reconcile=True, actor_user_id=current_user.id
    )
    # Refresh invoice after possible auto-reconciliation
    invoice = cb_service.get_invoice_by_id(db, invoice_id)
    return email_service.get_default_email_template(invoice, active_link=active_link)


@router.post("/invoices/{invoice_id}/payment-link", response_model=CorporatePaymentLinkResponse)
@limiter.limit(lambda: settings.CORP_LINK_RATE_LIMIT, key_func=get_payment_rate_limit_key)
async def generate_invoice_payment_link(
    invoice_id: uuid.UUID,
    request: Request,
    background_tasks: BackgroundTasks,
    payload: CorporatePaymentLinkGenerateRequest | None = None,
    current_user: User = Depends(require_admin_stateless),
    idempotency_key: str | None = Depends(get_idempotency_key),
):
    """Admin only: Generate or reuse a live Cashfree payment link without holding DB connections during HTTP."""
    req = payload or CorporatePaymentLinkGenerateRequest()
    op = f"POST:/corporate-billing/invoices/{invoice_id}/payment-link"

    async def _run():
        resp, rc, rf = await corp_link_service.acreate_or_reuse_corporate_payment_link(
            invoice_id,
            amount=req.amount,
            recipient_email=req.recipient_email,
            current_user=current_user,
        )
        if rc or rf:
            background_tasks.add_task(email_service.dispatch_corporate_email_batch, rc, rf)
        return resp

    if idempotency_key:
        req_hash = idempotency_service.compute_request_hash(req.model_dump(mode="json"), endpoint=op)
        return await idempotency_service.awith_idempotency(
            idempotency_key,
            str(current_user.id),
            _run,
            operation=op,
            request_hash=req_hash,
        )
    return await _run()


@router.post("/invoices/{invoice_id}/send-email", response_model=EmailLogResponseSchema)
@limiter.limit("60/minute")
def send_invoice_email(
    invoice_id: uuid.UUID,
    payload: SendInvoiceEmailSchema,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Dispatches invoice PDF + optional Cashfree Payment Link via email."""
    lab_settings = _get_lab_settings()
    log_row = email_service.send_corporate_invoice_email(
        db=db,
        invoice_id=invoice_id,
        to_email=payload.to_email,
        subject=payload.subject,
        message=payload.message,
        current_user=current_user,
        cc_email=payload.cc_email,
        bcc_email=payload.bcc_email,
        lab_settings=lab_settings,
        include_payment_link=payload.include_payment_link,
        payment_link_amount=payload.payment_link_amount,
    )
    return _build_email_log_response(log_row, current_user.name)


@router.post("/email-logs/{log_id}/retry", response_model=EmailLogResponseSchema)
@limiter.limit("30/minute")
def retry_failed_email(
    log_id: uuid.UUID,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Retry a failed invoice email delivery attempt."""
    lab_settings = _get_lab_settings()
    log_row = email_service.retry_email_send(db, log_id, current_user, lab_settings)
    return _build_email_log_response(log_row, current_user.name)


@router.get("/invoices/{invoice_id}/email-history", response_model=List[EmailLogResponseSchema])
def get_invoice_email_history(
    invoice_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
):
    """Admin only: Full audit trail of email attempts for this invoice."""
    invoice = cb_service.get_invoice_by_id(db, invoice_id)
    return [_build_email_log_response(l, l.sender.name if l.sender else "Admin") for l in invoice.email_logs]


# ── Response Helpers ──────────────────────────────────────────────────────────

def _build_email_log_response(l, sender_name: Optional[str] = None) -> EmailLogResponseSchema:
    return EmailLogResponseSchema(
        id=l.id,
        invoice_id=l.invoice_id,
        recipient=l.recipient,
        cc=l.cc,
        bcc=l.bcc,
        subject=l.subject,
        body_preview=l.body_preview,
        attachment_name=l.attachment_name,
        status=l.status,
        failure_reason=l.failure_reason,
        retry_count=l.retry_count,
        sent_by=l.sent_by,
        sent_by_name=sender_name or (l.sender.name if getattr(l, "sender", None) else "Admin"),
        sent_at=l.sent_at
    )


def _build_invoice_response(inv) -> InvoiceResponseSchema:
    payments_resp = []
    for p in inv.payments or []:
        payments_resp.append(PaymentResponseSchema(
            id=p.id,
            invoice_id=p.invoice_id,
            amount=p.amount,
            payment_date=p.payment_date,
            payment_mode=p.payment_mode,
            transaction_reference=p.transaction_reference,
            bank_name=p.bank_name,
            cheque_number=p.cheque_number,
            notes=p.notes,
            recorded_by=p.recorded_by,
            recorded_by_name=p.recorder.name if getattr(p, "recorder", None) else None,
            created_at=p.created_at
        ))

    email_logs_resp = [
        _build_email_log_response(l, l.sender.name if getattr(l, "sender", None) else None)
        for l in (inv.email_logs or [])
    ]
    ref_info = cb_service.summarize_invoice_refund(
        getattr(inv, "payment_links", None),
        grand_total=inv.grand_total,
        paid_amount=inv.paid_amount,
        inv_status=inv.status,
    )

    return InvoiceResponseSchema(
        id=inv.id,
        invoice_number=inv.invoice_number,
        company_id=inv.company_id,
        company_name=inv.company.company_name if inv.company else None,
        camp_id=inv.camp_id,
        camp_name=inv.camp.camp_name if inv.camp else None,
        invoice_date=inv.invoice_date,
        due_date=inv.due_date,
        payment_terms=inv.payment_terms,
        po_number=inv.po_number,
        government_order_number=inv.government_order_number,
        reference_number=inv.reference_number,
        billing_period=inv.billing_period,
        subtotal=inv.subtotal,
        discount=inv.discount,
        discount_type=inv.discount_type,
        discount_rate=inv.discount_rate,
        taxable_amount=inv.taxable_amount,
        tax_type=inv.tax_type,
        cgst=inv.cgst,
        sgst=inv.sgst,
        igst=inv.igst,
        additional_charges=inv.additional_charges,
        additional_charges_description=inv.additional_charges_description,
        round_off=inv.round_off,
        grand_total=inv.grand_total,
        paid_amount=inv.paid_amount,
        outstanding_amount=inv.outstanding_amount,
        amount_in_words=inv.amount_in_words,
        status=inv.status,
        notes=inv.notes,
        terms_and_conditions=inv.terms_and_conditions,
        created_by=inv.created_by,
        created_by_name=inv.creator.name if getattr(inv, "creator", None) else None,
        issued_by=inv.issued_by,
        issued_by_name=inv.issuer.name if getattr(inv, "issuer", None) else None,
        issued_at=inv.issued_at,
        cancelled_by=inv.cancelled_by,
        cancelled_by_name=inv.canceller.name if getattr(inv, "canceller", None) else None,
        cancelled_at=inv.cancelled_at,
        cancellation_reason=inv.cancellation_reason,
        refund_type=ref_info["refund_type"],
        refund_status=ref_info["refund_status"],
        refund_amount=ref_info["refund_amount"],
        refund_reason=ref_info["refund_reason"],
        created_at=inv.created_at,
        updated_at=inv.updated_at,
        company=inv.company,
        camp=inv.camp,
        items=inv.items or [],
        payments=payments_resp,
        email_logs=email_logs_resp
    )
