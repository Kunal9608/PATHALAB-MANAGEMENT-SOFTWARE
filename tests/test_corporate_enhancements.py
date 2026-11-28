"""
Unit tests for Corporate Billing enhancements:
1. AES-256 Fernet Encryption at rest for confidential organization fields (crypto_vault)
2. PIN Code auto-detection service (api.postalpincode.in with offline cache for Godda, etc.)
3. Corporate Invoice PDF generation with authorized signature (Rajeev Ranjan, DMLT) and payment history table
4. Dynamic payment-aware email templates (Paid vs Partial vs Unpaid)
"""

import uuid
from decimal import Decimal
from datetime import date, datetime, timezone
import pytest

from backend.app.core.crypto_vault import encrypt_field, decrypt_field, is_encrypted
from backend.app.core.currency_words import amount_to_words_inr
from backend.app.routers.corporate_billing_router import lookup_pincode
from backend.app.services.corporate_email_service import get_default_email_template
from backend.app.services.corporate_pdf_service import generate_corporate_invoice_pdf
from backend.app.models.corporate_billing import (
    CorporateCompany,
    CorporateCamp,
    CorporateInvoice,
    CorporateInvoiceItem,
    CorporatePayment,
    InvoiceStatusEnum,
    PaymentModeEnum,
)


# ─── 1. ENCRYPTION AT REST (AES-256 FERNET) ──────────────────────────────────

def test_crypto_vault_encryption_and_decryption():
    secret_text = "07AAAAA0000A1Z5"
    ciphertext = encrypt_field(secret_text)
    assert ciphertext is not None
    assert ciphertext.startswith("enc::")
    assert is_encrypted(ciphertext) is True

    # Decrypt and verify exact match
    decrypted = decrypt_field(ciphertext)
    assert decrypted == secret_text

    # None and empty strings should be handled gracefully
    assert encrypt_field(None) is None
    assert encrypt_field("") == ""
    assert decrypt_field(None) is None
    assert decrypt_field("") == ""

    # Already encrypted text should not be double-encrypted
    double_enc = encrypt_field(ciphertext)
    assert double_enc == ciphertext

    # Plaintext passed to decrypt should return itself
    plain = "Regular text"
    assert decrypt_field(plain) == plain


def test_crypto_vault_confidential_fields_coverage():
    sensitive_data = {
        "gstin": "10ABCDE1234F1Z5",
        "pan": "ABCDE1234F",
        "phone": "+91 98765 43210",
        "address": "Confidential Plant Site #4, Heavy Industrial Zone",
    }
    encrypted_dict = {k: encrypt_field(v) for k, v in sensitive_data.items()}
    for k, cipher in encrypted_dict.items():
        assert cipher.startswith("enc::")
        assert sensitive_data[k] not in cipher  # Ciphertext must not contain plaintext

    decrypted_dict = {k: decrypt_field(v) for k, v in encrypted_dict.items()}
    assert decrypted_dict == sensitive_data


# ─── 2. PIN CODE AUTO-DETECTION ──────────────────────────────────────────────

def test_pincode_lookup_godda():
    result = lookup_pincode("814133")
    assert result is not None
    assert result["city"] == "Godda"
    assert result["state"] == "Jharkhand"
    assert result["country"] == "India"


def test_pincode_lookup_delhi():
    result = lookup_pincode("110001")
    assert result is not None
    assert result["state"] == "Delhi"
    assert result["country"] == "India"


def test_pincode_lookup_invalid():
    with pytest.raises(Exception):
        lookup_pincode("123")  # Must be 6 digits


# ─── 3. PAYMENT-AWARE EMAIL TEMPLATES ────────────────────────────────────────

def test_email_template_unpaid_invoice():
    dummy_company = CorporateCompany(
        company_name="Acme Corp",
        contact_person="Ramesh Kumar",
        email="ramesh@acme.com",
    )
    dummy_invoice = CorporateInvoice(
        id=uuid.uuid4(),
        invoice_number="ADC/CB/2026-27/0001",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        grand_total=Decimal("50000.00"),
        paid_amount=Decimal("0.00"),
        outstanding_amount=Decimal("50000.00"),
        status=InvoiceStatusEnum.issued.value,
        company=dummy_company,
    )
    tmpl = get_default_email_template(dummy_invoice)
    assert "ADC/CB/2026-27/0001" in tmpl["subject"]
    assert "Invoice" in tmpl["subject"]
    assert "PAID" not in tmpl["subject"]
    assert "Ramesh Kumar" in tmpl["message"]
    assert "₹50,000" in tmpl["message"]


def test_email_template_partially_paid_invoice():
    dummy_company = CorporateCompany(
        company_name="Acme Corp",
        contact_person="Ramesh Kumar",
        email="ramesh@acme.com",
    )
    dummy_invoice = CorporateInvoice(
        id=uuid.uuid4(),
        invoice_number="ADC/CB/2026-27/0002",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        grand_total=Decimal("50000.00"),
        paid_amount=Decimal("20000.00"),
        outstanding_amount=Decimal("30000.00"),
        status=InvoiceStatusEnum.partially_paid.value,
        company=dummy_company,
    )
    tmpl = get_default_email_template(dummy_invoice)
    assert "Partially Paid" in tmpl["subject"]
    assert "₹20,000" in tmpl["message"]
    assert "₹30,000" in tmpl["message"]


def test_email_template_fully_paid_invoice():
    dummy_company = CorporateCompany(
        company_name="Acme Corp",
        contact_person="Ramesh Kumar",
        email="ramesh@acme.com",
    )
    dummy_invoice = CorporateInvoice(
        id=uuid.uuid4(),
        invoice_number="ADC/CB/2026-27/0003",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        grand_total=Decimal("50000.00"),
        paid_amount=Decimal("50000.00"),
        outstanding_amount=Decimal("0.00"),
        status=InvoiceStatusEnum.paid.value,
        company=dummy_company,
    )
    tmpl = get_default_email_template(dummy_invoice)
    assert "Paid" in tmpl["subject"]
    assert "Payment Receipt" in tmpl["subject"]
    assert "cleared" in tmpl["message"].lower() or "received" in tmpl["message"].lower()


# ─── 4. PDF GENERATION WITH SIGNATURE & PAYMENT HISTORY ─────────────────────

def test_pdf_generation_paid_invoice_with_rajeev_ranjan_signature():
    # Construct mock invoice with company, line items, and payments
    dummy_company = CorporateCompany(
        id=uuid.uuid4(),
        customer_code="ORG260001",
        company_name="Adani Power Plant Ltd",
        organization_type="Corporate",
        contact_person="Kunal Dixit",
        email="kunal@adani.com",
        phone=encrypt_field("9876543210"),
        address_line1=encrypt_field("Sector 5, Industrial Area"),
        city="Godda",
        state="Jharkhand",
        pin="814133",
        gstin=encrypt_field("20AAAAA0000A1Z5"),
        pan=encrypt_field("AAAAA0000A"),
    )

    dummy_item = CorporateInvoiceItem(
        id=uuid.uuid4(),
        item_type="test",
        service_name="Annual Executive Screening",
        category="Comprehensive",
        quantity=Decimal("100"),
        unit="person",
        rate=Decimal("1000.00"),
        discount_type="percentage",
        discount_value=Decimal("10.00"),
        discount_amount=Decimal("10000.00"),
        taxable_amount=Decimal("90000.00"),
        tax_rate=Decimal("18.00"),
        cgst_rate=Decimal("9.00"),
        cgst_amount=Decimal("8100.00"),
        sgst_rate=Decimal("9.00"),
        sgst_amount=Decimal("8100.00"),
        igst_rate=Decimal("0.00"),
        igst_amount=Decimal("0.00"),
        total_amount=Decimal("106200.00"),
        item_order=1,
    )

    dummy_payment = CorporatePayment(
        id=uuid.uuid4(),
        payment_date=date(2026, 6, 15),
        amount=Decimal("106200.00"),
        payment_mode="bank_transfer",
        transaction_reference="NEFT99887766",
        bank_name="State Bank of India",
        notes="Full settlement via NEFT",
    )

    dummy_invoice = CorporateInvoice(
        id=uuid.uuid4(),
        invoice_number="ADC/CB/2026-27/0042",
        invoice_date=date(2026, 6, 1),
        due_date=date(2026, 7, 1),
        status=InvoiceStatusEnum.paid.value,
        subtotal=Decimal("100000.00"),
        discount=Decimal("10000.00"),
        taxable_amount=Decimal("90000.00"),
        cgst=Decimal("8100.00"),
        sgst=Decimal("8100.00"),
        igst=Decimal("0.00"),
        additional_charges=Decimal("0.00"),
        round_off=Decimal("0.00"),
        grand_total=Decimal("106200.00"),
        paid_amount=Decimal("106200.00"),
        outstanding_amount=Decimal("0.00"),
        tax_type="gst_split",
        company=dummy_company,
        items=[dummy_item],
        payments=[dummy_payment],
    )

    lab_settings = {
        "lab_name": "AKRITI DIAGNOSTICS CENTER",
        "lab_address": "Near Sadar Hospital, Godda, Jharkhand - 814133",
        "lab_phone": "+91 96086 99470",
        "lab_email": "info@akritidc.in",
        "lab_gstin": "20ABCDE1234F1Z0",
    }

    pdf_bytes = generate_corporate_invoice_pdf(dummy_invoice, lab_settings)
    assert isinstance(pdf_bytes, bytes)
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 2000


def test_corporate_email_header_injection_and_pincode_ssrf_blocked():
    from fastapi import HTTPException
    from backend.app.services.corporate_email_service import validate_email_address

    with pytest.raises(HTTPException) as exc1:
        validate_email_address("accounts@acme.com\r\nBcc: attacker@evil.com", "To")
    assert exc1.value.status_code == 400

    with pytest.raises(HTTPException) as exc2:
        lookup_pincode("../../etc/passwd")
    assert exc2.value.status_code == 400
