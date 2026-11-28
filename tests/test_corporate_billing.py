"""
Comprehensive Test Suite for Corporate & Government Bulk Billing Module
Covers:
  1. Indian Currency Words (amount_to_words_inr)
  2. Calculation Engine (discounts, taxes, round-off, item math)
  3. Sequential & Concurrency-Safe Invoice Numbering
  4. Company & Camp Master Data Management
  5. Invoice Lifecycle (Draft -> Issue -> Partial Payment -> Full Payment)
  6. Overpayment & Boundary Protection
  7. Immutability & Cancellation Rules
  8. PDF Generation Integrity
  9. Email Dispatch & Logging
  10. RBAC & Staff Forbidden Verification (Admin-Only)
  11. AI Copilot Corporate Retrieval & Security Boundary
"""

import uuid
from decimal import Decimal
from datetime import date, datetime, timezone
import pytest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient
from fastapi import HTTPException
import sqlalchemy as sa
from sqlalchemy.orm import Session

from backend.app.main import app
from backend.app.core.db import SessionLocal, get_db
from backend.app.dependencies import get_current_user, require_admin
from backend.app.models.user import User, RoleEnum, ViewScopeEnum
from backend.app.models.corporate_billing import (
    CorporateCompany,
    CorporateCamp,
    CorporateInvoice,
    CorporateInvoiceItem,
    CorporatePayment,
    CorporateInvoiceEmailLog,
    CorporateInvoiceSequence,
    InvoiceStatusEnum,
    PaymentModeEnum,
    OrgTypeEnum,
    CampTypeEnum,
)
from backend.app.core.currency_words import amount_to_words_inr
from backend.app.services.corporate_billing_service import (
    calculate_line_item,
    calculate_invoice_financials,
    generate_concurrency_safe_invoice_number,
    create_company,
    create_camp,
    create_draft_invoice,
    issue_invoice,
    record_payment,
    cancel_invoice,
    get_corporate_dashboard_stats,
)
from backend.app.services.corporate_pdf_service import generate_corporate_invoice_pdf
from backend.app.services.corporate_email_service import send_corporate_invoice_email
from backend.app.services.copilot_retriever import retrieve_corporate_billing
from backend.app.schemas.corporate_billing import (
    CompanyCreateSchema,
    CampCreateSchema,
    InvoiceCreateDraftSchema,
    InvoiceItemInputSchema,
    PaymentCreateSchema,
    InvoiceCancelSchema,
)


# ─── FIXTURES & IDENTITIES ───────────────────────────────────────────────────

@pytest.fixture(scope="module")
def admin_user():
    db = SessionLocal()
    user = db.query(User).filter(User.role == RoleEnum.admin).first()
    db.close()
    if not user:
        raise RuntimeError("No admin user found in database for testing.")
    return user


@pytest.fixture(scope="module")
def staff_user():
    return User(
        id=uuid.UUID("22222222-2222-2222-2222-222222222222"),
        email="staff_corp_test@akritidc.in",
        name="Lab Staff",
        role=RoleEnum.staff,
        view_scope=ViewScopeEnum.own,
        is_active=True,
        must_reset_password=False,
    )


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    return TestClient(app)


# ─── 1. CURRENCY IN WORDS (INR) TESTS ─────────────────────────────────────────

def test_amount_to_words_zero_and_small():
    assert amount_to_words_inr(Decimal("0")) == "Rupees Zero Only"
    assert amount_to_words_inr(Decimal("0.50")) == "Fifty Paise Only"
    assert amount_to_words_inr(Decimal("1")) == "Rupees One Only"
    assert amount_to_words_inr(Decimal("1.05")) == "Rupees One and Five Paise Only"
    assert amount_to_words_inr(Decimal("45.75")) == "Rupees Forty Five and Seventy Five Paise Only"


def test_amount_to_words_thousands_and_lakhs():
    assert amount_to_words_inr(Decimal("1000")) == "Rupees One Thousand Only"
    assert amount_to_words_inr(Decimal("15200")) == "Rupees Fifteen Thousand Two Hundred Only"
    assert amount_to_words_inr(Decimal("100000")) == "Rupees One Lakh Only"
    assert amount_to_words_inr(Decimal("375420.50")) == "Rupees Three Lakh Seventy Five Thousand Four Hundred Twenty and Fifty Paise Only"


def test_amount_to_words_crores():
    val = Decimal("12345678.00")
    res = amount_to_words_inr(val)
    assert "One Crore" in res
    assert "Twenty Three Lakh" in res
    assert "Forty Five Thousand" in res
    assert "Six Hundred Seventy Eight" in res


# ─── 2. CALCULATION ENGINE TESTS ─────────────────────────────────────────────

def test_item_calculation_percentage_discount():
    # 100 qty @ 250 = 25000, 10% discount = 2500, taxable = 22500, tax 18% = 4050, total = 26550
    item = InvoiceItemInputSchema(
        service_name="Complete Blood Count (CBC)",
        category="Pathology",
        quantity=Decimal("100"),
        unit="test",
        rate=Decimal("250.00"),
        discount_type="percentage",
        discount_value=Decimal("10.00"),
        tax_rate=Decimal("18.00"),
    )
    res = calculate_line_item(item, tax_type="gst_split")
    assert res["discount_amount"] == Decimal("2500.00")
    assert res["taxable_amount"] == Decimal("22500.00")
    assert res["cgst_amount"] == Decimal("2025.00")
    assert res["sgst_amount"] == Decimal("2025.00")
    assert res["igst_amount"] == Decimal("0.00")
    assert res["total_amount"] == Decimal("26550.00")


def test_item_calculation_fixed_discount():
    # 50 qty @ 100 = 5000, fixed discount = 500, taxable = 4500, tax 0% = 0, total = 4500
    item = InvoiceItemInputSchema(
        service_name="Blood Glucose Fasting",
        quantity=Decimal("50"),
        rate=Decimal("100.00"),
        discount_type="fixed",
        discount_value=Decimal("500.00"),
        tax_rate=Decimal("0.00"),
    )
    res = calculate_line_item(item, tax_type="none")
    assert res["discount_amount"] == Decimal("500.00")
    assert res["taxable_amount"] == Decimal("4500.00")
    assert res["cgst_amount"] == Decimal("0.00")
    assert res["sgst_amount"] == Decimal("0.00")
    assert res["total_amount"] == Decimal("4500.00")


def test_invoice_totals_tax_regimes_cgst_sgst():
    # CGST + SGST (Intra-state)
    item = InvoiceItemInputSchema(
        service_name="Health Checkup Package",
        quantity=Decimal("10"),
        rate=Decimal("1000.00"),
        discount_type="percentage",
        discount_value=Decimal("10.00"),  # 10% off -> 1000 disc -> 9000 taxable
        tax_rate=Decimal("18.00"),        # 18% tax -> 1620 tax
    )
    fin = calculate_invoice_financials(
        items_data=[item],
        tax_type="gst_split",
        additional_charges=Decimal("500.00"),
    )
    assert fin["subtotal"] == Decimal("10000.00")
    assert fin["discount"] == Decimal("1000.00")
    assert fin["taxable_amount"] == Decimal("9000.00")
    assert fin["cgst"] == Decimal("810.00")
    assert fin["sgst"] == Decimal("810.00")
    assert fin["igst"] == Decimal("0.00")
    assert fin["additional_charges"] == Decimal("500.00")
    # net = 9000 + 1620 + 500 = 11120.00
    assert fin["grand_total"] == Decimal("11120.00")
    assert fin["round_off"] == Decimal("0.00")


def test_invoice_totals_tax_regime_igst_and_roundoff():
    # IGST with fractional amount that triggers rounding
    item = InvoiceItemInputSchema(
        service_name="Consultation & Panel",
        quantity=Decimal("1"),
        rate=Decimal("1000.25"),
        discount_type="none",
        discount_value=Decimal("0.00"),
        tax_rate=Decimal("18.00"),
    )
    fin = calculate_invoice_financials(
        items_data=[item],
        tax_type="igst",
        additional_charges=Decimal("0.00"),
    )
    assert fin["igst"] > Decimal("0")
    assert fin["cgst"] == Decimal("0.00")
    assert fin["sgst"] == Decimal("0.00")
    assert fin["grand_total"] == Decimal("1180.00")
    assert fin["round_off"] == Decimal("-0.30")


# ─── 3. SEQUENTIAL INVOICE NUMBERING TEST ───────────────────────────────────

def test_sequential_invoice_numbering(db: Session):
    num1 = generate_concurrency_safe_invoice_number(db)
    num2 = generate_concurrency_safe_invoice_number(db)
    assert num1.startswith("ADC/CB/")
    assert num2.startswith("ADC/CB/")
    # Format: ADC/CB/YYYY-YY/XXXX
    parts1 = num1.split("/")
    parts2 = num2.split("/")
    assert len(parts1) == 4
    seq1 = int(parts1[3])
    seq2 = int(parts2[3])
    assert seq2 == seq1 + 1


# ─── 4. SERVICE WORKFLOW & IMMUTABILITY ──────────────────────────────────────

def test_corporate_invoice_full_lifecycle(db: Session, admin_user: User):
    suffix = uuid.uuid4().hex[:6]
    # 1. Create Company
    company_in = CompanyCreateSchema(
        company_name=f"Acme Corp Testing {suffix}",
        organization_type="Private Company",
        contact_person="John Doe",
        email=f"acme_{suffix}@example.com",
        phone="9876543210",
        address_line1="123 Industrial Area",
        city="Patna",
        state="Bihar",
        pin="800001",
        gstin="10AAAAA0000A1Z5",
        pan="AAAAA0000A",
    )
    company = create_company(db, company_in, admin_user)
    assert company.id is not None
    assert company.company_name.startswith("Acme Corp Testing")

    # 2. Create Camp
    camp_in = CampCreateSchema(
        company_id=company.id,
        camp_name=f"Annual Health Camp {suffix}",
        camp_type="Corporate Health Checkup",
        location="Headquarters",
        start_date=date(2026, 6, 1),
        end_date=date(2026, 6, 3),
        participant_count=150,
    )
    camp = create_camp(db, camp_in, admin_user)
    assert camp.id is not None

    # 3. Create Draft Invoice
    inv_in = InvoiceCreateDraftSchema(
        company_id=company.id,
        camp_id=camp.id,
        invoice_date=date(2026, 6, 5),
        tax_type="gst_split",
        items=[
            InvoiceItemInputSchema(
                service_name="Complete Blood Count",
                category="Pathology",
                quantity=Decimal("100"),
                unit="test",
                rate=Decimal("200.00"),
                discount_type="percentage",
                discount_value=Decimal("10.00"),
                tax_rate=Decimal("18.00"),
            ),
            InvoiceItemInputSchema(
                service_name="Lipid Profile",
                category="Biochemistry",
                quantity=Decimal("50"),
                unit="test",
                rate=Decimal("400.00"),
                discount_type="none",
                discount_value=Decimal("0.00"),
                tax_rate=Decimal("18.00"),
            ),
        ]
    )
    invoice = create_draft_invoice(db, inv_in, admin_user)
    assert invoice.id is not None
    assert invoice.status == InvoiceStatusEnum.draft.value
    assert invoice.invoice_number is None  # Drafts do not have formal invoice number yet
    assert len(invoice.items) == 2

    # Verify calculation:
    # Item 1: 100 * 200 = 20000, 10% disc = 2000 -> 18000 taxable -> 3240 tax -> 21240 total
    # Item 2: 50 * 400 = 20000, 0% disc = 0 -> 20000 taxable -> 3600 tax -> 23600 total
    # Total = 21240 + 23600 = 44840.00
    assert invoice.grand_total == Decimal("44840.00")
    assert invoice.outstanding_amount == Decimal("44840.00")
    assert invoice.paid_amount == Decimal("0.00")

    # 4. Issue Invoice (Assigns official number, locks items)
    issued_inv = issue_invoice(db, invoice.id, admin_user)
    assert issued_inv.status == InvoiceStatusEnum.issued.value
    assert issued_inv.invoice_number is not None
    assert issued_inv.invoice_number.startswith("ADC/CB/")

    # 5. Partial Payment
    pay1_in = PaymentCreateSchema(
        amount=Decimal("20000.00"),
        payment_date=date(2026, 6, 10),
        payment_mode="bank_transfer",
        transaction_reference="NEFT998877",
        notes="First tranche received",
    )
    pay1 = record_payment(db, issued_inv.id, pay1_in, admin_user)
    db.refresh(issued_inv)
    assert pay1.amount == Decimal("20000.00")
    assert issued_inv.paid_amount == Decimal("20000.00")
    assert issued_inv.outstanding_amount == Decimal("24840.00")
    assert issued_inv.status == InvoiceStatusEnum.partially_paid.value

    # 6. Overpayment rejection test
    with pytest.raises(HTTPException) as exc_info:
        overpay_in = PaymentCreateSchema(
            amount=Decimal("30000.00"),  # > 24840.00 outstanding
            payment_date=date(2026, 6, 12),
            payment_mode="cheque",
        )
        record_payment(db, issued_inv.id, overpay_in, admin_user)
    assert exc_info.value.status_code == 400
    assert "exceeds outstanding" in str(exc_info.value.detail).lower()

    # 7. Final Payment
    pay2_in = PaymentCreateSchema(
        amount=Decimal("24840.00"),
        payment_date=date(2026, 6, 15),
        payment_mode="upi",
        transaction_reference="UPI11223344",
        notes="Final balance cleared",
    )
    pay2 = record_payment(db, issued_inv.id, pay2_in, admin_user)
    db.refresh(issued_inv)
    assert issued_inv.paid_amount == Decimal("44840.00")
    assert issued_inv.outstanding_amount == Decimal("0.00")
    assert issued_inv.status == InvoiceStatusEnum.paid.value


def test_cannot_cancel_paid_invoice(db: Session, admin_user: User):
    suffix = uuid.uuid4().hex[:6]
    company = create_company(db, CompanyCreateSchema(
        company_name=f"Cancel Test Co {suffix}",
        organization_type="Factory",
        contact_person="Manager",
        email=f"cancel_{suffix}@example.com",
        phone="9998887770",
        address_line1="Area 5",
        city="Patna",
        state="Bihar",
        pin="800001",
    ), admin_user)
    inv = create_draft_invoice(db, InvoiceCreateDraftSchema(
        company_id=company.id,
        invoice_date=date(2026, 6, 1),
        tax_type="none",
        items=[InvoiceItemInputSchema(service_name="Checkup", quantity=Decimal("1"), rate=Decimal("1000.00"))]
    ), admin_user)
    issue_invoice(db, inv.id, admin_user)
    record_payment(db, inv.id, PaymentCreateSchema(
        amount=Decimal("1000.00"),
        payment_date=date(2026, 6, 2),
        payment_mode="cash"
    ), admin_user)

    # Attempt cancel on paid invoice
    with pytest.raises(HTTPException) as exc_info:
        cancel_invoice(db, inv.id, InvoiceCancelSchema(cancellation_reason="Need to cancel"), admin_user)
    assert exc_info.value.status_code == 400
    assert "recorded payments" in str(exc_info.value.detail).lower()


def test_cancel_unpaid_issued_invoice(db: Session, admin_user: User):
    suffix = uuid.uuid4().hex[:6]
    company = create_company(db, CompanyCreateSchema(
        company_name=f"Unpaid Cancel Co {suffix}",
        organization_type="School",
        contact_person="Principal",
        email=f"school_{suffix}@example.com",
        phone="9991112223",
        address_line1="Campus A",
        city="Patna",
        state="Bihar",
        pin="800001",
    ), admin_user)
    inv = create_draft_invoice(db, InvoiceCreateDraftSchema(
        company_id=company.id,
        invoice_date=date(2026, 6, 1),
        tax_type="none",
        items=[InvoiceItemInputSchema(service_name="Student Screening", quantity=Decimal("50"), rate=Decimal("100.00"))]
    ), admin_user)
    issue_invoice(db, inv.id, admin_user)

    cancelled = cancel_invoice(db, inv.id, InvoiceCancelSchema(cancellation_reason="Event rescheduled to next year"), admin_user)
    assert cancelled.status == InvoiceStatusEnum.cancelled.value
    assert cancelled.cancellation_reason == "Event rescheduled to next year"
    assert cancelled.cancelled_at is not None


# ─── 5. PDF GENERATION VERIFICATION ──────────────────────────────────────────

def test_pdf_generation_bytes_and_formatting(db: Session, admin_user: User):
    suffix = uuid.uuid4().hex[:6]
    company = create_company(db, CompanyCreateSchema(
        company_name=f"PDF Test Corp {suffix}",
        organization_type="Private Company",
        contact_person="HR Head",
        email=f"pdf_{suffix}@example.com",
        phone="9876501234",
        address_line1="Plot 42, Tech Park",
        city="Patna",
        state="Bihar",
        pin="800001",
        gstin="10ABCDE1234F1Z5",
    ), admin_user)
    inv = create_draft_invoice(db, InvoiceCreateDraftSchema(
        company_id=company.id,
        invoice_date=date(2026, 6, 10),
        tax_type="gst_split",
        items=[
            InvoiceItemInputSchema(service_name=f"Service Test {i}", quantity=Decimal(f"{i*10}"), rate=Decimal("150.00"), tax_rate=Decimal("18.00"))
            for i in range(1, 15)  # 14 items to test multi-page table handling
        ]
    ), admin_user)
    issued_inv = issue_invoice(db, inv.id, admin_user)

    lab_settings = {
        "lab_name": "AKRITI DIAGNOSTICS CENTER",
        "lab_address": "Main Road, Kankarbagh, Patna, Bihar - 800020",
        "lab_phone": "+91 612 2345678",
        "lab_email": "billing@akritidc.in",
        "lab_gstin": "10ABCDE9999F1Z0",
    }
    pdf_bytes = generate_corporate_invoice_pdf(issued_inv, lab_settings)
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 2000
    assert pdf_bytes.startswith(b"%PDF-")  # Valid standard PDF header


# ─── 6. EMAIL DISPATCH & LOGGING TEST ────────────────────────────────────────

def test_corporate_email_service_mock_dispatch(db: Session, admin_user: User):
    suffix = uuid.uuid4().hex[:6]
    company = create_company(db, CompanyCreateSchema(
        company_name=f"Email Test Co {suffix}",
        organization_type="Institution",
        contact_person="Director",
        email=f"billing_{suffix}@example.com",
        phone="9123456789",
        address_line1="Admin Block",
        city="Patna",
        state="Bihar",
        pin="800001",
    ), admin_user)
    inv = create_draft_invoice(db, InvoiceCreateDraftSchema(
        company_id=company.id,
        invoice_date=date(2026, 6, 1),
        tax_type="gst_split",
        items=[InvoiceItemInputSchema(service_name="Package A", quantity=Decimal("10"), rate=Decimal("500.00"))]
    ), admin_user)
    issued_inv = issue_invoice(db, inv.id, admin_user)

    # Mock EmailProvider.send in corporate_email_service
    with patch("backend.app.services.corporate_email_service.EmailProvider.send", return_value=True) as mock_send:
        log = send_corporate_invoice_email(
            db=db,
            invoice_id=issued_inv.id,
            to_email=company.email,
            subject="Corporate Invoice - June Camp",
            message="Please find attached invoice for payment.",
            current_user=admin_user,
            cc_email="accounts@example.com",
            lab_settings={}
        )
        assert log.status == "sent"
        assert log.recipient == company.email
        assert log.subject == "Corporate Invoice - June Camp"
        assert len(issued_inv.email_logs) >= 1
        mock_send.assert_called_once()


# ─── 7. RBAC & STAFF ACCESS BLOCK (ADMIN-ONLY) ───────────────────────────────

def test_staff_user_blocked_from_corporate_billing_api(client: TestClient, staff_user: User):
    """
    Mandatory requirement: Staff role must be completely blocked (HTTP 403 Forbidden)
    from all corporate billing endpoints.
    """
    app.dependency_overrides[get_current_user] = lambda: staff_user
    app.dependency_overrides.pop(require_admin, None)

    endpoints_to_test = [
        ("GET", "/api/v1/corporate-billing/dashboard"),
        ("GET", "/api/v1/corporate-billing/invoices"),
        ("POST", "/api/v1/corporate-billing/companies"),
        ("GET", "/api/v1/corporate-billing/companies"),
        ("POST", "/api/v1/corporate-billing/invoices/draft"),
    ]

    for method, url in endpoints_to_test:
        if method == "GET":
            resp = client.get(url)
        else:
            resp = client.post(url, json={})
        assert resp.status_code == 403, f"Expected 403 Forbidden for Staff on {method} {url}, got {resp.status_code}"

    app.dependency_overrides.clear()


def test_admin_user_permitted_on_corporate_billing_api(client: TestClient, admin_user: User):
    """Admin role must successfully access corporate billing endpoints."""
    app.dependency_overrides[get_current_user] = lambda: admin_user
    app.dependency_overrides[require_admin] = lambda: admin_user

    resp = client.get("/api/v1/corporate-billing/dashboard")
    assert resp.status_code == 200
    data = resp.json()
    assert "total_invoices" in data
    assert "total_billed" in data
    assert "total_outstanding" in data

    resp_inv = client.get("/api/v1/corporate-billing/invoices?page=1&page_size=10")
    assert resp_inv.status_code == 200
    assert "items" in resp_inv.json()
    assert "total" in resp_inv.json()

    app.dependency_overrides.clear()


# ─── 8. AI COPILOT CORPORATE RETRIEVAL & SECURITY BOUNDARY ────────────────────

@pytest.mark.asyncio
async def test_copilot_retrieval_staff_forbidden(db: Session, staff_user: User):
    """Staff querying Copilot for corporate data must be forbidden."""
    res = await retrieve_corporate_billing(db, "corporate invoice total", staff_user)
    assert res.status.value in ("forbidden", "permission_denied")
    assert "permission" in res.message.lower() or "forbidden" in res.message.lower()


@pytest.mark.asyncio
async def test_copilot_retrieval_mutation_blocked(db: Session, admin_user: User):
    """Mutation commands in Copilot query must be rejected before DB execution."""
    mutation_queries = [
        "delete invoice ADC/CB/2026-27/0001",
        "drop table corporate_invoices",
        "update invoice amount to 5000",
        "record payment of 5000",
    ]
    for q in mutation_queries:
        res = await retrieve_corporate_billing(db, q, admin_user)
        assert res.status.value in ("forbidden", "invalid_query")
        assert "read-only" in res.message.lower()


@pytest.mark.asyncio
async def test_copilot_retrieval_admin_success(db: Session, admin_user: User):
    """Admin querying Copilot for corporate data receives structured summary."""
    res = await retrieve_corporate_billing(db, "Show corporate billing summary and outstanding", admin_user)
    assert res.status.value == "success"
    assert "total_corporate_billed" in res.data or "total_billed" in res.data
    assert "total_corporate_outstanding" in res.data or "total_outstanding" in res.data
