"""
Corporate & Government Bulk Billing Service.
Handles calculation engine, concurrency-safe numbering, payment reconciliation,
draft lifecycle, immutable issuance, cancellation, and audit logging.
"""
import uuid
from datetime import datetime, date, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, List, Dict, Any, Tuple
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy import func, or_, and_, desc, text
from fastapi import HTTPException

from backend.app.models.user import User
from backend.app.models.test import Test
from backend.app.models.corporate_billing import (
    CorporateCompany, CorporateCamp, CorporateInvoice,
    CorporateInvoiceItem, CorporatePayment, CorporateInvoiceEmailLog,
    CorporateInvoiceSequence, CorporatePaymentLink, InvoiceStatusEnum, PaymentModeEnum
)
from backend.app.schemas.corporate_billing import (
    CompanyCreateSchema, CompanyUpdateSchema,
    CampCreateSchema, CampUpdateSchema,
    InvoiceCreateDraftSchema, InvoiceUpdateDraftSchema,
    PaymentCreateSchema, InvoiceCancelSchema
)
from backend.app.core.currency_words import amount_to_words_inr
from backend.app.core.crypto_vault import encrypt_vault_text, decrypt_vault_text
from backend.app.services import audit_service


# ── Concurrency-Safe Organization Code Generation ─────────────────────────────

def summarize_invoice_refund(
    links: Optional[List[CorporatePaymentLink]],
    *,
    grand_total: Any = 0,
    paid_amount: Any = 0,
    inv_status: str = "",
) -> Dict[str, Any]:
    """Compute canonical corporate invoice refund summary from linked Cashfree links."""
    ref_links = [
        l for l in (links or [])
        if str(getattr(l, "status", "") or "").upper() in ("REFUND_PENDING", "REFUNDED")
        or str(getattr(l, "refund_status", "") or "").upper() in ("PENDING", "ONHOLD", "SUCCESS")
    ]
    if not ref_links:
        return {
            "refund_type": None,
            "refund_status": None,
            "refund_amount": None,
            "refund_reason": None,
        }
    ref_links.sort(
        key=lambda l: (getattr(l, "updated_at", None) or getattr(l, "created_at", None) or datetime.min.replace(tzinfo=timezone.utc)),
        reverse=True,
    )
    latest = ref_links[0]
    total_refunded = sum(
        (_to_decimal(l.refund_amount if l.refund_amount is not None else (l.amount_paid or l.amount)) for l in ref_links),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"))
    gt = _to_decimal(grand_total)
    pa = _to_decimal(paid_amount)
    is_full = (inv_status == InvoiceStatusEnum.cancelled.value) or (
        pa <= Decimal("0.00") and gt > Decimal("0.00") and total_refunded >= gt
    )
    return {
        "refund_type": "full" if is_full else "partial",
        "refund_status": str(latest.refund_status or latest.status or "").upper() or None,
        "refund_amount": total_refunded,
        "refund_reason": latest.refund_reason,
    }


def _build_invoice_list_refund_map(db: Session, invoice_ids: List[uuid.UUID]) -> Dict[uuid.UUID, List[CorporatePaymentLink]]:
    if not invoice_ids:
        return {}
    rows = (
        db.query(CorporatePaymentLink)
        .filter(
            CorporatePaymentLink.invoice_id.in_(invoice_ids),
            CorporatePaymentLink.status.in_(("REFUND_PENDING", "REFUNDED")),
        )
        .all()
    )
    grouped: Dict[uuid.UUID, List[CorporatePaymentLink]] = {}
    for row in rows:
        grouped.setdefault(row.invoice_id, []).append(row)
    return grouped


def generate_organization_code(db: Session, year: Optional[int] = None) -> str:
    """
    Generate sequential, collision-safe Organization ID.
    Format: ORG{year_short}{padded} e.g. ORG260001
    Uses PostgreSQL transaction advisory lock to prevent race conditions across concurrent admins.
    """
    y = year or date.today().year
    year_short = str(y)[-2:]
    lock_id = (y * 20011) % 2147483647

    try:
        db.execute(text(f"SELECT pg_advisory_xact_lock({lock_id})"))
        res = db.execute(text(f"""
            SELECT COALESCE(MAX(CAST(NULLIF(SUBSTRING(customer_code FROM 6), '') AS INTEGER)), 0)
            FROM corporate_companies
            WHERE customer_code LIKE 'ORG{year_short}%'
        """)).scalar()
        seq_val = (res or 0) + 1
    except Exception:
        max_code = db.query(func.max(CorporateCompany.customer_code)).filter(
            CorporateCompany.customer_code.like(f"ORG{year_short}%")
        ).scalar()
        if max_code and len(max_code) >= 6:
            try:
                seq_val = int(max_code[5:]) + 1
            except ValueError:
                seq_val = 1
        else:
            seq_val = 1

    padded = str(seq_val).zfill(4)
    return f"ORG{year_short}{padded}"


def backfill_organization_codes(db: Session) -> int:
    """Ensures all existing corporate companies have unique sequential organization codes."""
    companies_without_code = db.query(CorporateCompany).filter(
        CorporateCompany.customer_code.is_(None)
    ).order_by(CorporateCompany.created_at.asc()).all()
    count = 0
    for comp in companies_without_code:
        yr = comp.created_at.year if comp.created_at else date.today().year
        comp.customer_code = generate_organization_code(db, year=yr)
        count += 1
    if count > 0:
        db.commit()
    return count


def _decrypt_company_instance(company: CorporateCompany) -> CorporateCompany:
    """Decrypts confidential company fields at rest for in-memory / response usage."""
    if not company:
        return company
    company.gstin = decrypt_vault_text(company.gstin)
    company.pan = decrypt_vault_text(company.pan)
    company.phone = decrypt_vault_text(company.phone)
    company.alternate_phone = decrypt_vault_text(company.alternate_phone)
    company.address_line1 = decrypt_vault_text(company.address_line1)
    company.address_line2 = decrypt_vault_text(company.address_line2)
    company.registration_number = decrypt_vault_text(company.registration_number)
    company.notes = decrypt_vault_text(company.notes)
    return company


# ── Concurrency-Safe Invoice Numbering ─────────────────────────────────────────

def get_current_financial_year(target_date: Optional[date] = None) -> str:
    """Returns Indian Financial Year format, e.g. '2026-27' for 2026-11-24."""
    d = target_date or date.today()
    if d.month >= 4:
        start_year = d.year
        end_year = (d.year + 1) % 100
    else:
        start_year = d.year - 1
        end_year = d.year % 100
    return f"{start_year}-{end_year:02d}"


def generate_concurrency_safe_invoice_number(db: Session, target_date: Optional[date] = None) -> str:
    """
    Generates gapless, unique sequential corporate invoice numbers.
    Uses PostgreSQL row locking (SELECT ... FOR UPDATE) on the sequence record
    to guarantee absolute concurrency safety across simultaneous requests.
    Example: ADC/CB/2026-27/0001
    """
    fy = get_current_financial_year(target_date)

    try:
        from sqlalchemy import text
        next_num = db.execute(
            text(
                "INSERT INTO corporate_invoice_sequences (financial_year, current_number, updated_at) "
                "VALUES (:fy, 1, now()) "
                "ON CONFLICT (financial_year) DO UPDATE "
                "SET current_number = corporate_invoice_sequences.current_number + 1, updated_at = now() "
                "RETURNING current_number"
            ),
            {"fy": fy},
        ).scalar()
    except Exception:
        # Dialect fallback for SQLite unit tests
        seq_row = db.query(CorporateInvoiceSequence).filter(
            CorporateInvoiceSequence.financial_year == fy
        ).with_for_update().first()

        if not seq_row:
            seq_row = CorporateInvoiceSequence(
                financial_year=fy,
                current_number=1,
                updated_at=datetime.now(timezone.utc)
            )
            db.add(seq_row)
            db.flush()
            next_num = 1
        else:
            seq_row.current_number += 1
            seq_row.updated_at = datetime.now(timezone.utc)
            db.flush()
            next_num = seq_row.current_number

    return f"ADC/CB/{fy}/{next_num:04d}"


# ── Calculation Engine ────────────────────────────────────────────────────────

def _to_decimal(val: Any) -> Decimal:
    if val is None:
        return Decimal("0.00")
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


def calculate_line_item(item_data: Any, tax_type: str = "gst_split") -> Dict[str, Any]:
    """
    Computes financials for a single line item using exact Decimal arithmetic.
    Handles both Pydantic schema instances and plain dictionaries.
    """
    if isinstance(item_data, dict):
        qty = _to_decimal(item_data.get("quantity", 1))
        rate = _to_decimal(item_data.get("rate", 0))
        disc_type = item_data.get("discount_type", "percentage")
        disc_val = _to_decimal(item_data.get("discount_value", 0))
        tax_rate = _to_decimal(item_data.get("tax_rate", 0))
    else:
        qty = _to_decimal(getattr(item_data, "quantity", 1))
        rate = _to_decimal(getattr(item_data, "rate", 0))
        disc_type = getattr(item_data, "discount_type", "percentage")
        disc_val = _to_decimal(getattr(item_data, "discount_value", 0))
        tax_rate = _to_decimal(getattr(item_data, "tax_rate", 0))

    if qty <= 0:
        raise ValueError("Line item quantity must be greater than zero")
    if rate < 0:
        raise ValueError("Line item rate cannot be negative")

    gross = (qty * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if disc_type == "percentage":
        if disc_val < 0 or disc_val > 100:
            raise ValueError("Discount percentage must be between 0 and 100")
        disc_amount = (gross * (disc_val / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif disc_type == "fixed":
        if disc_val < 0:
            raise ValueError("Fixed discount cannot be negative")
        disc_amount = min(disc_val, gross).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        raise ValueError(f"Unsupported discount_type: {disc_type!r}. Expected 'percentage' or 'fixed'.")

    taxable = max(Decimal("0.00"), gross - disc_amount)
    if tax_rate < 0 or tax_rate > 100:
        raise ValueError("Tax rate must be between 0 and 100")

    cgst_rate = Decimal("0.00")
    cgst_amount = Decimal("0.00")
    sgst_rate = Decimal("0.00")
    sgst_amount = Decimal("0.00")
    igst_rate = Decimal("0.00")
    igst_amount = Decimal("0.00")

    if tax_type == "gst_split" and tax_rate > 0:
        cgst_rate = (tax_rate / Decimal("2.00")).quantize(Decimal("0.01"))
        sgst_rate = (tax_rate / Decimal("2.00")).quantize(Decimal("0.01"))
        cgst_amount = (taxable * (cgst_rate / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        sgst_amount = (taxable * (sgst_rate / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    elif tax_type == "igst" and tax_rate > 0:
        igst_rate = tax_rate.quantize(Decimal("0.01"))
        igst_amount = (taxable * (igst_rate / Decimal("100.00"))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    total = (taxable + cgst_amount + sgst_amount + igst_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {
        "quantity": qty,
        "rate": rate,
        "discount_type": disc_type,
        "discount_value": disc_val,
        "discount_amount": disc_amount,
        "taxable_amount": taxable,
        "tax_rate": tax_rate,
        "cgst_rate": cgst_rate,
        "cgst_amount": cgst_amount,
        "sgst_rate": sgst_rate,
        "sgst_amount": sgst_amount,
        "igst_rate": igst_rate,
        "igst_amount": igst_amount,
        "total_amount": total,
    }


def calculate_invoice_financials(
    items_data: List[Any],
    tax_type: str = "gst_split",
    additional_charges: Decimal = Decimal("0.00"),
    custom_round_off: Optional[Decimal] = None
) -> Dict[str, Any]:
    """
    Computes overall financial summary from list of item inputs.
    Never trusts frontend arithmetic.
    """
    subtotal = Decimal("0.00")
    total_discount = Decimal("0.00")
    taxable_amount = Decimal("0.00")
    cgst = Decimal("0.00")
    sgst = Decimal("0.00")
    igst = Decimal("0.00")

    processed_items = []
    for idx, raw_item in enumerate(items_data):
        calc = calculate_line_item(raw_item, tax_type=tax_type)
        gross = (calc["quantity"] * calc["rate"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        subtotal += gross
        total_discount += calc["discount_amount"]
        taxable_amount += calc["taxable_amount"]
        cgst += calc["cgst_amount"]
        sgst += calc["sgst_amount"]
        igst += calc["igst_amount"]
        processed_items.append(calc)

    add_charges = _to_decimal(additional_charges).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if add_charges < 0:
        raise ValueError("Additional charges cannot be negative")

    raw_total = taxable_amount + cgst + sgst + igst + add_charges

    if custom_round_off is not None:
        round_off = _to_decimal(custom_round_off).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        grand_total = (raw_total + round_off).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        # Standard nearest-rupee round-off
        rounded = raw_total.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(Decimal("0.01"))
        round_off = (rounded - raw_total).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        grand_total = rounded

    if grand_total < 0:
        raise ValueError("Grand total cannot be negative")

    amount_in_words = amount_to_words_inr(grand_total)

    return {
        "subtotal": subtotal,
        "discount": total_discount,
        "taxable_amount": taxable_amount,
        "tax_type": tax_type,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "additional_charges": add_charges,
        "round_off": round_off,
        "grand_total": grand_total,
        "amount_in_words": amount_in_words,
        "processed_items": processed_items,
    }


# ── Dashboard Statistics ──────────────────────────────────────────────────────

def get_corporate_dashboard_stats(db: Session) -> Dict[str, Any]:
    """Returns real-time PostgreSQL aggregate statistics for corporate invoices using Decimal precision."""
    from sqlalchemy import case
    today = date.today()

    is_overdue = and_(
        CorporateInvoice.status.in_([InvoiceStatusEnum.issued.value, InvoiceStatusEnum.partially_paid.value]),
        CorporateInvoice.due_date < today,
        CorporateInvoice.outstanding_amount > 0,
    )
    active_filter = CorporateInvoice.status.notin_([InvoiceStatusEnum.draft.value, InvoiceStatusEnum.cancelled.value])

    row = db.query(
        func.count(CorporateInvoice.id),
        func.coalesce(func.sum(case((active_filter, CorporateInvoice.grand_total), else_=Decimal("0.00"))), Decimal("0.00")),
        func.coalesce(func.sum(case((active_filter, CorporateInvoice.paid_amount), else_=Decimal("0.00"))), Decimal("0.00")),
        func.coalesce(func.sum(case((active_filter, CorporateInvoice.outstanding_amount), else_=Decimal("0.00"))), Decimal("0.00")),
        func.coalesce(func.sum(case((is_overdue, CorporateInvoice.outstanding_amount), else_=Decimal("0.00"))), Decimal("0.00")),
        func.coalesce(func.sum(case((CorporateInvoice.status == InvoiceStatusEnum.draft.value, 1), else_=0)), 0),
        func.coalesce(func.sum(case((and_(CorporateInvoice.status == InvoiceStatusEnum.issued.value, ~is_overdue), 1), else_=0)), 0),
        func.coalesce(func.sum(case((and_(CorporateInvoice.status == InvoiceStatusEnum.partially_paid.value, ~is_overdue), 1), else_=0)), 0),
        func.coalesce(func.sum(case((CorporateInvoice.status == InvoiceStatusEnum.paid.value, 1), else_=0)), 0),
        func.coalesce(func.sum(case((CorporateInvoice.status == InvoiceStatusEnum.cancelled.value, 1), else_=0)), 0),
        func.coalesce(func.sum(case((and_(is_overdue, CorporateInvoice.paid_amount > 0), 1), else_=0)), 0),
        func.coalesce(func.sum(case((and_(is_overdue, CorporateInvoice.paid_amount <= 0), 1), else_=0)), 0),
    ).one()

    return {
        "total_invoices": int(row[0] or 0),
        "total_billed": _to_decimal(row[1]),
        "total_paid": _to_decimal(row[2]),
        "total_outstanding": _to_decimal(row[3]),
        "total_overdue": _to_decimal(row[4]),
        "draft_count": int(row[5] or 0),
        "issued_count": int(row[6] or 0) + int(row[11] or 0),
        "partially_paid_count": int(row[7] or 0) + int(row[10] or 0),
        "paid_count": int(row[8] or 0),
        "cancelled_count": int(row[9] or 0),
    }


# ── Company CRUD ──────────────────────────────────────────────────────────────

def create_company(db: Session, payload: CompanyCreateSchema, current_user: User) -> CorporateCompany:
    # Check for possible duplicate by company name
    existing = db.query(CorporateCompany).filter(
        func.lower(CorporateCompany.company_name) == payload.company_name.strip().lower(),
        CorporateCompany.deleted_at.is_(None)
    ).first()
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"Company with name '{payload.company_name}' already exists (ID: {existing.id})"
        )

    data = payload.model_dump()
    # Concurrency-safe sequential code assignment if not specified
    if not data.get("customer_code"):
        data["customer_code"] = generate_organization_code(db)

    # End-to-end encryption at rest for confidential fields
    confidential_fields = [
        "gstin", "pan", "phone", "alternate_phone",
        "address_line1", "address_line2", "registration_number", "notes"
    ]
    for f in confidential_fields:
        if data.get(f) is not None:
            data[f] = encrypt_vault_text(data[f])

    company = CorporateCompany(
        **data,
        created_by=current_user.id
    )
    db.add(company)
    db.flush()

    audit_service.log(
        db, "corporate_company.created",
        actor_user_id=current_user.id,
        entity_type="corporate_company",
        entity_id=company.id,
        after={"company_name": company.company_name, "customer_code": company.customer_code}
    )
    db.commit()
    db.refresh(company)
    return _decrypt_company_instance(company)


def get_companies_list(
    db: Session,
    search: Optional[str] = None,
    org_type: Optional[str] = None,
    active_only: bool = True,
    limit: int = 200,
) -> List[CorporateCompany]:
    if db.query(CorporateCompany.id).filter(CorporateCompany.customer_code.is_(None)).first():
        backfill_organization_codes(db)
    query = db.query(CorporateCompany).filter(CorporateCompany.deleted_at.is_(None))
    if active_only:
        query = query.filter(CorporateCompany.is_active.is_(True))
    if org_type:
        query = query.filter(CorporateCompany.organization_type == org_type)
    if search:
        esc = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        s = f"%{esc}%"
        query = query.filter(
            or_(
                CorporateCompany.company_name.ilike(s, escape="\\"),
                CorporateCompany.contact_person.ilike(s, escape="\\"),
                CorporateCompany.email.ilike(s, escape="\\"),
                CorporateCompany.city.ilike(s, escape="\\"),
                CorporateCompany.state.ilike(s, escape="\\"),
                CorporateCompany.customer_code.ilike(s, escape="\\")
            )
        )
    bounded_limit = min(max(1, limit), 500)
    companies = query.order_by(CorporateCompany.company_name.asc()).limit(bounded_limit).all()
    for c in companies:
        _decrypt_company_instance(c)
    return companies


def get_companies_with_financial_summary(
    db: Session,
    search: Optional[str] = None,
    org_type: Optional[str] = None,
    active_only: bool = True,
    limit: int = 200,
) -> List[Dict[str, Any]]:
    """Single-aggregate query preventing N+1 per-company invoice queries."""
    from sqlalchemy import case
    companies = get_companies_list(db, search=search, org_type=org_type, active_only=active_only, limit=limit)
    if not companies:
        return []

    company_ids = [c.id for c in companies]
    today = date.today()
    agg_rows = db.query(
        CorporateInvoice.company_id.label("company_id"),
        func.count(CorporateInvoice.id).label("total_invoices"),
        func.coalesce(func.sum(CorporateInvoice.grand_total), Decimal("0.00")).label("total_billed"),
        func.coalesce(func.sum(CorporateInvoice.paid_amount), Decimal("0.00")).label("total_paid"),
        func.coalesce(func.sum(CorporateInvoice.outstanding_amount), Decimal("0.00")).label("total_outstanding"),
        func.coalesce(
            func.sum(
                case(
                    (and_(CorporateInvoice.due_date < today, CorporateInvoice.outstanding_amount > 0), CorporateInvoice.outstanding_amount),
                    else_=Decimal("0.00"),
                )
            ),
            Decimal("0.00"),
        ).label("overdue_amount"),
    ).filter(
        CorporateInvoice.company_id.in_(company_ids),
        CorporateInvoice.status != InvoiceStatusEnum.draft.value,
        CorporateInvoice.status != InvoiceStatusEnum.cancelled.value,
    ).group_by(CorporateInvoice.company_id).all()

    stats_by_company = {row.company_id: row for row in agg_rows}
    results: List[Dict[str, Any]] = []
    for company in companies:
        agg = stats_by_company.get(company.id)
        res = company.__dict__.copy()
        res.update({
            "total_invoices": int(agg.total_invoices) if agg else 0,
            "total_billed": agg.total_billed if agg else Decimal("0.00"),
            "total_paid": agg.total_paid if agg else Decimal("0.00"),
            "total_outstanding": agg.total_outstanding if agg else Decimal("0.00"),
            "overdue_amount": agg.overdue_amount if agg else Decimal("0.00"),
        })
        results.append(res)
    return results


def get_company_by_id(db: Session, company_id: uuid.UUID) -> CorporateCompany:
    company = db.query(CorporateCompany).filter(
        CorporateCompany.id == company_id,
        CorporateCompany.deleted_at.is_(None)
    ).first()
    if not company:
        raise HTTPException(status_code=404, detail="Company profile not found")
    return _decrypt_company_instance(company)


def get_company_with_financial_history(db: Session, company_id: uuid.UUID) -> Dict[str, Any]:
    company = get_company_by_id(db, company_id)
    invoices = db.query(CorporateInvoice).filter(
        CorporateInvoice.company_id == company_id,
        CorporateInvoice.status != InvoiceStatusEnum.draft.value,
        CorporateInvoice.status != InvoiceStatusEnum.cancelled.value
    ).all()

    total_invoices = len(invoices)
    total_billed = sum((i.grand_total for i in invoices), Decimal("0.00"))
    total_paid = sum((i.paid_amount for i in invoices), Decimal("0.00"))
    total_outstanding = sum((i.outstanding_amount for i in invoices), Decimal("0.00"))
    today = date.today()
    overdue_amount = sum((i.outstanding_amount for i in invoices if i.due_date < today and i.outstanding_amount > 0), Decimal("0.00"))

    res = company.__dict__.copy()
    res.update({
        "total_invoices": total_invoices,
        "total_billed": total_billed,
        "total_paid": total_paid,
        "total_outstanding": total_outstanding,
        "overdue_amount": overdue_amount,
    })
    return res


def update_company(
    db: Session, company_id: uuid.UUID, payload: CompanyUpdateSchema, current_user: User
) -> CorporateCompany:
    company = get_company_by_id(db, company_id)
    update_data = payload.model_dump(exclude_unset=True)

    if "company_name" in update_data and update_data["company_name"]:
        existing = db.query(CorporateCompany).filter(
            func.lower(CorporateCompany.company_name) == update_data["company_name"].strip().lower(),
            CorporateCompany.id != company_id,
            CorporateCompany.deleted_at.is_(None)
        ).first()
        if existing:
            raise HTTPException(status_code=400, detail="Another company with this name already exists")

    confidential_fields = [
        "gstin", "pan", "phone", "alternate_phone",
        "address_line1", "address_line2", "registration_number", "notes"
    ]
    before = {
        "company_name": company.company_name,
        "email": company.email,
        "customer_code": company.customer_code
    }
    for k, v in update_data.items():
        if k in confidential_fields and v is not None:
            setattr(company, k, encrypt_vault_text(v))
        else:
            setattr(company, k, v)
    company.updated_at = datetime.now(timezone.utc)

    db.flush()
    audit_service.log(
        db, "corporate_company.updated",
        actor_user_id=current_user.id,
        entity_type="corporate_company",
        entity_id=company.id,
        before=before,
        after={"company_name": company.company_name, "updated_fields": list(update_data.keys())}
    )
    db.commit()
    db.refresh(company)
    return _decrypt_company_instance(company)


# ── Camp CRUD ─────────────────────────────────────────────────────────────────

def create_camp(db: Session, payload: CampCreateSchema, current_user: User) -> CorporateCamp:
    get_company_by_id(db, payload.company_id)
    camp = CorporateCamp(
        **payload.model_dump(),
        created_by=current_user.id
    )
    db.add(camp)
    db.flush()

    audit_service.log(
        db, "corporate_camp.created",
        actor_user_id=current_user.id,
        entity_type="corporate_camp",
        entity_id=camp.id,
        after={"camp_name": camp.camp_name, "company_id": str(camp.company_id)}
    )
    db.commit()
    db.refresh(camp)
    return camp


def get_camps_by_company(db: Session, company_id: uuid.UUID) -> List[CorporateCamp]:
    return db.query(CorporateCamp).filter(
        CorporateCamp.company_id == company_id
    ).order_by(CorporateCamp.start_date.desc()).all()


def get_camp_by_id(db: Session, camp_id: uuid.UUID) -> CorporateCamp:
    camp = db.query(CorporateCamp).filter(CorporateCamp.id == camp_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Camp details not found")
    return camp


def update_camp(
    db: Session, camp_id: uuid.UUID, payload: CampUpdateSchema, current_user: User
) -> CorporateCamp:
    camp = get_camp_by_id(db, camp_id)
    update_data = payload.model_dump(exclude_unset=True)
    for k, v in update_data.items():
        setattr(camp, k, v)
    camp.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(camp)
    return camp


# ── Invoice Lifecycle: Draft, Update, Issue, Cancel ───────────────────────────

def create_draft_invoice(
    db: Session, payload: InvoiceCreateDraftSchema, current_user: User
) -> CorporateInvoice:
    company = get_company_by_id(db, payload.company_id)

    # Resolve camp & verify ownership
    camp_id = payload.camp_id
    if camp_id is not None:
        camp = get_camp_by_id(db, camp_id)
        if camp.company_id != company.id:
            raise HTTPException(status_code=400, detail="Selected camp does not belong to the specified corporate company")
    elif payload.camp_details:
        inline_camp = CorporateCamp(
            **payload.camp_details.model_dump(),
            company_id=company.id,
            created_by=current_user.id
        )
        db.add(inline_camp)
        db.flush()
        camp_id = inline_camp.id

    due_date = payload.due_date
    if not due_date:
        days = company.default_due_days if company.default_due_days is not None else 30
        due_date = payload.invoice_date + timedelta(days=days)

    fin = calculate_invoice_financials(
        payload.items,
        tax_type=payload.tax_type,
        additional_charges=payload.additional_charges,
        custom_round_off=payload.round_off
    )

    invoice = CorporateInvoice(
        company_id=company.id,
        camp_id=camp_id,
        invoice_date=payload.invoice_date,
        due_date=due_date,
        payment_terms=payload.payment_terms or company.default_payment_terms,
        po_number=payload.po_number,
        government_order_number=payload.government_order_number,
        reference_number=payload.reference_number,
        billing_period=payload.billing_period,
        subtotal=fin["subtotal"],
        discount=fin["discount"],
        taxable_amount=fin["taxable_amount"],
        tax_type=fin["tax_type"],
        cgst=fin["cgst"],
        sgst=fin["sgst"],
        igst=fin["igst"],
        additional_charges=fin["additional_charges"],
        additional_charges_description=payload.additional_charges_description,
        round_off=fin["round_off"],
        grand_total=fin["grand_total"],
        paid_amount=Decimal("0.00"),
        outstanding_amount=fin["grand_total"],
        amount_in_words=fin["amount_in_words"],
        status=InvoiceStatusEnum.draft.value,
        notes=payload.notes,
        terms_and_conditions=payload.terms_and_conditions,
        created_by=current_user.id
    )
    db.add(invoice)
    db.flush()

    for idx, (raw_item, calc_item) in enumerate(zip(payload.items, fin["processed_items"])):
        item = CorporateInvoiceItem(
            invoice_id=invoice.id,
            item_order=idx + 1,
            service_id=raw_item.service_id,
            item_type=raw_item.item_type,
            service_name=raw_item.service_name,
            category=raw_item.category,
            description=raw_item.description,
            quantity=calc_item["quantity"],
            unit=raw_item.unit,
            rate=calc_item["rate"],
            discount_type=calc_item["discount_type"],
            discount_value=calc_item["discount_value"],
            discount_amount=calc_item["discount_amount"],
            taxable_amount=calc_item["taxable_amount"],
            tax_rate=calc_item["tax_rate"],
            cgst_rate=calc_item["cgst_rate"],
            cgst_amount=calc_item["cgst_amount"],
            sgst_rate=calc_item["sgst_rate"],
            sgst_amount=calc_item["sgst_amount"],
            igst_rate=calc_item["igst_rate"],
            igst_amount=calc_item["igst_amount"],
            total_amount=calc_item["total_amount"],
        )
        db.add(item)

    db.flush()
    audit_service.log(
        db, "corporate_invoice.draft_created",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice",
        entity_id=invoice.id,
        after={"company_id": str(company.id), "grand_total": float(invoice.grand_total)}
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def update_draft_invoice(
    db: Session, invoice_id: uuid.UUID, payload: InvoiceUpdateDraftSchema, current_user: User
) -> CorporateInvoice:
    locked = db.query(CorporateInvoice.id).filter(CorporateInvoice.id == invoice_id).with_for_update().first()
    if not locked:
        raise HTTPException(status_code=404, detail="Corporate invoice not found")
    invoice = get_invoice_by_id(db, invoice_id, check_overdue=False)
    if invoice.status != InvoiceStatusEnum.draft.value:
        raise HTTPException(
            status_code=400,
            detail="Only draft invoices can be edited. Issued invoices are immutable."
        )

    if payload.company_id:
        get_company_by_id(db, payload.company_id)
        invoice.company_id = payload.company_id

    if payload.camp_id is not None:
        camp = get_camp_by_id(db, payload.camp_id)
        if camp.company_id != invoice.company_id:
            raise HTTPException(status_code=400, detail="Selected camp does not belong to this invoice's corporate company")
        invoice.camp_id = payload.camp_id

    if payload.invoice_date:
        invoice.invoice_date = payload.invoice_date
    if payload.due_date:
        invoice.due_date = payload.due_date
    if payload.payment_terms is not None:
        invoice.payment_terms = payload.payment_terms
    if payload.po_number is not None:
        invoice.po_number = payload.po_number
    if payload.government_order_number is not None:
        invoice.government_order_number = payload.government_order_number
    if payload.reference_number is not None:
        invoice.reference_number = payload.reference_number
    if payload.billing_period is not None:
        invoice.billing_period = payload.billing_period
    if payload.additional_charges_description is not None:
        invoice.additional_charges_description = payload.additional_charges_description
    if payload.notes is not None:
        invoice.notes = payload.notes
    if payload.terms_and_conditions is not None:
        invoice.terms_and_conditions = payload.terms_and_conditions

    tax_type = payload.tax_type or invoice.tax_type
    add_charges = payload.additional_charges if payload.additional_charges is not None else invoice.additional_charges

    # If items provided, replace items
    if payload.items is not None:
        if len(payload.items) == 0:
            raise HTTPException(status_code=400, detail="Invoice must contain at least one line item")
        
        # Delete old items
        db.query(CorporateInvoiceItem).filter(CorporateInvoiceItem.invoice_id == invoice.id).delete()
        db.flush()

        fin = calculate_invoice_financials(
            payload.items,
            tax_type=tax_type,
            additional_charges=add_charges,
            custom_round_off=payload.round_off
        )

        invoice.subtotal = fin["subtotal"]
        invoice.discount = fin["discount"]
        invoice.taxable_amount = fin["taxable_amount"]
        invoice.tax_type = fin["tax_type"]
        invoice.cgst = fin["cgst"]
        invoice.sgst = fin["sgst"]
        invoice.igst = fin["igst"]
        invoice.additional_charges = fin["additional_charges"]
        invoice.round_off = fin["round_off"]
        invoice.grand_total = fin["grand_total"]
        invoice.outstanding_amount = fin["grand_total"]
        invoice.amount_in_words = fin["amount_in_words"]

        for idx, (raw_item, calc_item) in enumerate(zip(payload.items, fin["processed_items"])):
            item = CorporateInvoiceItem(
                invoice_id=invoice.id,
                item_order=idx + 1,
                service_id=raw_item.service_id,
                item_type=raw_item.item_type,
                service_name=raw_item.service_name,
                category=raw_item.category,
                description=raw_item.description,
                quantity=calc_item["quantity"],
                unit=raw_item.unit,
                rate=calc_item["rate"],
                discount_type=calc_item["discount_type"],
                discount_value=calc_item["discount_value"],
                discount_amount=calc_item["discount_amount"],
                taxable_amount=calc_item["taxable_amount"],
                tax_rate=calc_item["tax_rate"],
                cgst_rate=calc_item["cgst_rate"],
                cgst_amount=calc_item["cgst_amount"],
                sgst_rate=calc_item["sgst_rate"],
                sgst_amount=calc_item["sgst_amount"],
                igst_rate=calc_item["igst_rate"],
                igst_amount=calc_item["igst_amount"],
                total_amount=calc_item["total_amount"],
            )
            db.add(item)
    elif payload.tax_type is not None or payload.additional_charges is not None or payload.round_off is not None:
        if not invoice.items:
            raise HTTPException(status_code=400, detail="Invoice must contain at least one line item")
        fin = calculate_invoice_financials(
            invoice.items,
            tax_type=tax_type,
            additional_charges=add_charges,
            custom_round_off=payload.round_off if payload.round_off is not None else invoice.round_off,
        )
        invoice.subtotal = fin["subtotal"]
        invoice.discount = fin["discount"]
        invoice.taxable_amount = fin["taxable_amount"]
        invoice.tax_type = fin["tax_type"]
        invoice.cgst = fin["cgst"]
        invoice.sgst = fin["sgst"]
        invoice.igst = fin["igst"]
        invoice.additional_charges = fin["additional_charges"]
        invoice.round_off = fin["round_off"]
        invoice.grand_total = fin["grand_total"]
        invoice.outstanding_amount = max(Decimal("0.00"), fin["grand_total"] - (invoice.paid_amount or Decimal("0.00")))
        invoice.amount_in_words = fin["amount_in_words"]
        for existing_item, calc_item in zip(invoice.items, fin["processed_items"]):
            existing_item.cgst_rate = calc_item["cgst_rate"]
            existing_item.cgst_amount = calc_item["cgst_amount"]
            existing_item.sgst_rate = calc_item["sgst_rate"]
            existing_item.sgst_amount = calc_item["sgst_amount"]
            existing_item.igst_rate = calc_item["igst_rate"]
            existing_item.igst_amount = calc_item["igst_amount"]
            existing_item.total_amount = calc_item["total_amount"]

    invoice.updated_at = datetime.now(timezone.utc)
    db.flush()

    audit_service.log(
        db, "corporate_invoice.draft_updated",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice",
        entity_id=invoice.id,
        after={"grand_total": float(invoice.grand_total)}
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def issue_invoice(db: Session, invoice_id: uuid.UUID, current_user: User) -> CorporateInvoice:
    """
    Formally issues a corporate invoice.
    Atomically generates unique sequential invoice number and marks status ISSUED.
    Guarantees immutability.
    """
    locked = db.query(CorporateInvoice.id).filter(CorporateInvoice.id == invoice_id).with_for_update().first()
    if not locked:
        raise HTTPException(status_code=404, detail="Corporate invoice not found")
    invoice = get_invoice_by_id(db, invoice_id, check_overdue=False)
    if invoice.status != InvoiceStatusEnum.draft.value:
        raise HTTPException(
            status_code=400,
            detail=f"Only draft invoices can be issued. Current status: {invoice.status}"
        )

    if not invoice.items or len(invoice.items) == 0:
        raise HTTPException(status_code=400, detail="Cannot issue an invoice with zero items")

    # Generate sequential concurrency-safe number
    inv_num = generate_concurrency_safe_invoice_number(db, invoice.invoice_date)
    
    invoice.invoice_number = inv_num
    invoice.status = InvoiceStatusEnum.issued.value
    invoice.issued_by = current_user.id
    invoice.issued_at = datetime.now(timezone.utc)
    invoice.updated_at = datetime.now(timezone.utc)
    invoice.outstanding_amount = invoice.grand_total - invoice.paid_amount

    db.flush()

    # Synchronous audit log participation in hash chain
    audit_service.log_synchronous(
        db, "corporate_invoice.issued",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice",
        entity_id=invoice.id,
        after={
            "invoice_number": inv_num,
            "company_id": str(invoice.company_id),
            "grand_total": float(invoice.grand_total)
        }
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def cancel_invoice(
    db: Session, invoice_id: uuid.UUID, payload: InvoiceCancelSchema, current_user: User
) -> CorporateInvoice:
    locked = db.query(CorporateInvoice.id).filter(CorporateInvoice.id == invoice_id).with_for_update().first()
    if not locked:
        raise HTTPException(status_code=404, detail="Corporate invoice not found")
    invoice = get_invoice_by_id(db, invoice_id, check_overdue=False)

    if invoice.status == InvoiceStatusEnum.cancelled.value:
        raise HTTPException(status_code=400, detail="Invoice is already cancelled")
    
    if invoice.paid_amount > 0:
        raise HTTPException(
            status_code=400,
            detail="Cannot cancel an invoice with recorded payments. Please reverse payments first."
        )

    from backend.app.models.corporate_payment_link import CorporatePaymentLink
    open_links = (
        db.query(CorporatePaymentLink)
        .filter(
            CorporatePaymentLink.invoice_id == invoice.id,
            CorporatePaymentLink.status.in_(("ACTIVE", "PARTIALLY_PAID", "REFUND_PENDING")),
        )
        .with_for_update()
        .all()
    )
    for lnk in open_links:
        if lnk.status in ("PARTIALLY_PAID", "REFUND_PENDING"):
            raise HTTPException(
                status_code=409,
                detail=f"Cannot cancel invoice while Cashfree payment link {lnk.link_id} is in state {lnk.status}.",
            )
        lnk.status = "CANCELLED"
        lnk.gateway_status = "CANCELLED"
        lnk.updated_at = datetime.now(timezone.utc)

    invoice.status = InvoiceStatusEnum.cancelled.value
    invoice.cancelled_by = current_user.id
    invoice.cancelled_at = datetime.now(timezone.utc)
    invoice.cancellation_reason = payload.cancellation_reason.strip()
    invoice.updated_at = datetime.now(timezone.utc)

    db.flush()
    audit_service.log_synchronous(
        db, "corporate_invoice.cancelled",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice",
        entity_id=invoice.id,
        after={
            "invoice_number": invoice.invoice_number,
            "reason": invoice.cancellation_reason
        }
    )
    db.commit()
    db.refresh(invoice)
    return invoice


def duplicate_invoice_as_draft(
    db: Session, invoice_id: uuid.UUID, current_user: User
) -> CorporateInvoice:
    """
    Duplicates an existing invoice structure into a new DRAFT invoice.
    Does NOT copy invoice number, issued status, payments, or history.
    """
    source = get_invoice_by_id(db, invoice_id)

    new_invoice = CorporateInvoice(
        company_id=source.company_id,
        camp_id=source.camp_id,
        invoice_date=date.today(),
        due_date=date.today() + timedelta(days=30),
        payment_terms=source.payment_terms,
        po_number=source.po_number,
        government_order_number=source.government_order_number,
        reference_number=source.reference_number,
        billing_period=source.billing_period,
        subtotal=source.subtotal,
        discount=source.discount,
        taxable_amount=source.taxable_amount,
        tax_type=source.tax_type,
        cgst=source.cgst,
        sgst=source.sgst,
        igst=source.igst,
        additional_charges=source.additional_charges,
        additional_charges_description=source.additional_charges_description,
        round_off=source.round_off,
        grand_total=source.grand_total,
        paid_amount=Decimal("0.00"),
        outstanding_amount=source.grand_total,
        amount_in_words=source.amount_in_words,
        status=InvoiceStatusEnum.draft.value,
        notes=source.notes,
        terms_and_conditions=source.terms_and_conditions,
        created_by=current_user.id
    )
    db.add(new_invoice)
    db.flush()

    for item in source.items:
        new_item = CorporateInvoiceItem(
            invoice_id=new_invoice.id,
            item_order=item.item_order,
            service_id=item.service_id,
            item_type=item.item_type,
            service_name=item.service_name,
            category=item.category,
            description=item.description,
            quantity=item.quantity,
            unit=item.unit,
            rate=item.rate,
            discount_type=item.discount_type,
            discount_value=item.discount_value,
            discount_amount=item.discount_amount,
            taxable_amount=item.taxable_amount,
            tax_rate=item.tax_rate,
            cgst_rate=item.cgst_rate,
            cgst_amount=item.cgst_amount,
            sgst_rate=item.sgst_rate,
            sgst_amount=item.sgst_amount,
            igst_rate=item.igst_rate,
            igst_amount=item.igst_amount,
            total_amount=item.total_amount,
        )
        db.add(new_item)

    db.flush()
    audit_service.log(
        db, "corporate_invoice.duplicated_as_draft",
        actor_user_id=current_user.id,
        entity_type="corporate_invoice",
        entity_id=new_invoice.id,
        after={"source_invoice_id": str(source.id)}
    )
    db.commit()
    db.refresh(new_invoice)
    return new_invoice


# ── Payment Operations ────────────────────────────────────────────────────────

def record_payment(
    db: Session, invoice_id: uuid.UUID, payload: PaymentCreateSchema, current_user: User
) -> CorporatePayment:
    # Acquire row-level lock on invoice when dialect supports it (PostgreSQL) to block concurrent overpayment races
    db.query(CorporateInvoice.id).filter(CorporateInvoice.id == invoice_id).with_for_update().first()
    invoice = get_invoice_by_id(db, invoice_id)

    if invoice.status == InvoiceStatusEnum.draft.value:
        raise HTTPException(status_code=400, detail="Cannot record payment on a draft invoice. Please issue the invoice first.")
    if invoice.status == InvoiceStatusEnum.cancelled.value:
        raise HTTPException(status_code=400, detail="Cannot record payment on a cancelled invoice.")

    payment_amount = _to_decimal(payload.amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if payment_amount <= 0:
        raise HTTPException(status_code=400, detail="Payment amount must be greater than zero.")

    # Strict overpayment protection
    if payment_amount > invoice.outstanding_amount:
        raise HTTPException(
            status_code=400,
            detail=f"Payment amount (₹{payment_amount}) exceeds outstanding balance (₹{invoice.outstanding_amount}). Overpayment is blocked."
        )

    payment = CorporatePayment(
        invoice_id=invoice.id,
        amount=payment_amount,
        payment_date=payload.payment_date,
        payment_mode=payload.payment_mode,
        transaction_reference=payload.transaction_reference,
        bank_name=payload.bank_name,
        cheque_number=payload.cheque_number,
        notes=payload.notes,
        recorded_by=current_user.id
    )
    db.add(payment)
    db.flush()

    # Recalculate invoice balances atomically
    new_paid = (invoice.paid_amount + payment_amount).quantize(Decimal("0.01"))
    new_outstanding = max(Decimal("0.00"), invoice.grand_total - new_paid).quantize(Decimal("0.01"))
    
    invoice.paid_amount = new_paid
    invoice.outstanding_amount = new_outstanding

    if new_outstanding == Decimal("0.00"):
        invoice.status = InvoiceStatusEnum.paid.value
    else:
        invoice.status = InvoiceStatusEnum.partially_paid.value

    invoice.updated_at = datetime.now(timezone.utc)
    db.flush()

    audit_service.log_synchronous(
        db, "corporate_invoice.payment_recorded",
        actor_user_id=current_user.id,
        entity_type="corporate_payment",
        entity_id=payment.id,
        after={
            "invoice_id": str(invoice.id),
            "amount": float(payment.amount),
            "mode": payment.payment_mode,
            "new_outstanding": float(invoice.outstanding_amount)
        }
    )
    from backend.app.services import corporate_email_service
    corporate_email_service.queue_corporate_payment_receipt_email(
        db,
        invoice_id=invoice.id,
        payment_id=payment.id,
        cf_payment_id=payment.transaction_reference,
        actor_user_id=current_user.id,
    )
    db.commit()
    corporate_email_service.flush_corporate_payment_receipt_emails(db)
    db.refresh(payment)
    return payment


# ── Query & Fetch Operations ──────────────────────────────────────────────────

def get_invoice_by_id(db: Session, invoice_id: uuid.UUID, *, check_overdue: bool = True) -> CorporateInvoice:
    invoice = db.query(CorporateInvoice).options(
        joinedload(CorporateInvoice.company),
        joinedload(CorporateInvoice.camp),
        joinedload(CorporateInvoice.items),
        joinedload(CorporateInvoice.payments),
        joinedload(CorporateInvoice.email_logs),
        joinedload(CorporateInvoice.creator),
        joinedload(CorporateInvoice.issuer),
        joinedload(CorporateInvoice.canceller),
    ).filter(CorporateInvoice.id == invoice_id).first()

    if not invoice:
        raise HTTPException(status_code=404, detail="Corporate invoice not found")

    # Compute effective overdue display status without dirtying the ORM session on GET
    if check_overdue:
        today = date.today()
        if invoice.status in (InvoiceStatusEnum.issued.value, InvoiceStatusEnum.partially_paid.value):
            if invoice.due_date < today and invoice.outstanding_amount > 0:
                set_committed_value(invoice, "status", InvoiceStatusEnum.overdue.value)

    if invoice.company:
        _decrypt_company_instance(invoice.company)

    return invoice


def get_invoices_paginated(
    db: Session,
    page: int = 1,
    page_size: int = 20,
    search: Optional[str] = None,
    status: Optional[str] = None,
    company_id: Optional[uuid.UUID] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """
    Returns server-side paginated list of corporate invoices.
    Applies search across invoice number, company name, camp name, PO number, contact person.
    """
    page = max(1, page)
    page_size = min(max(1, page_size), 100)  # Bound between 1 and 100

    query = db.query(CorporateInvoice).join(CorporateCompany, CorporateInvoice.company_id == CorporateCompany.id)

    if company_id:
        query = query.filter(CorporateInvoice.company_id == company_id)

    if status and status.lower() != "all":
        today = date.today()
        if status.lower() == "overdue":
            query = query.filter(
                CorporateInvoice.status.in_([InvoiceStatusEnum.issued.value, InvoiceStatusEnum.partially_paid.value, InvoiceStatusEnum.overdue.value]),
                CorporateInvoice.due_date < today,
                CorporateInvoice.outstanding_amount > 0
            )
        elif status.lower() == "unpaid":
            query = query.filter(
                CorporateInvoice.status.in_([InvoiceStatusEnum.issued.value, InvoiceStatusEnum.overdue.value]),
                CorporateInvoice.paid_amount == 0
            )
        else:
            query = query.filter(CorporateInvoice.status == status.lower())

    if date_from:
        query = query.filter(CorporateInvoice.invoice_date >= date_from)
    if date_to:
        query = query.filter(CorporateInvoice.invoice_date <= date_to)

    if search:
        esc = search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        s = f"%{esc}%"
        # Optional camp join for camp search
        query = query.outerjoin(CorporateCamp, CorporateInvoice.camp_id == CorporateCamp.id).filter(
            or_(
                CorporateInvoice.invoice_number.ilike(s, escape="\\"),
                CorporateCompany.company_name.ilike(s, escape="\\"),
                CorporateCompany.contact_person.ilike(s, escape="\\"),
                CorporateCamp.camp_name.ilike(s, escape="\\"),
                CorporateInvoice.po_number.ilike(s, escape="\\"),
                CorporateInvoice.government_order_number.ilike(s, escape="\\"),
                CorporateInvoice.reference_number.ilike(s, escape="\\"),
            )
        )

    total_records = query.count()
    total_pages = (total_records + page_size - 1) // page_size if total_records > 0 else 1

    invoices = query.options(
        joinedload(CorporateInvoice.company),
        joinedload(CorporateInvoice.camp),
        joinedload(CorporateInvoice.creator),
        selectinload(CorporateInvoice.email_logs)
    ).order_by(CorporateInvoice.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()

    today = date.today()
    refund_map = _build_invoice_list_refund_map(db, [inv.id for inv in invoices])
    results = []
    for inv in invoices:
        effective_status = inv.status
        if effective_status in (InvoiceStatusEnum.issued.value, InvoiceStatusEnum.partially_paid.value):
            if inv.due_date < today and inv.outstanding_amount > 0:
                effective_status = InvoiceStatusEnum.overdue.value

        last_email = inv.email_logs[0] if inv.email_logs else None
        email_status = last_email.status if last_email else "not_sent"
        ref_info = summarize_invoice_refund(
            refund_map.get(inv.id),
            grand_total=inv.grand_total,
            paid_amount=inv.paid_amount,
            inv_status=effective_status,
        )

        results.append({
            "id": inv.id,
            "invoice_number": inv.invoice_number or "DRAFT",
            "company_id": inv.company_id,
            "company_name": inv.company.company_name if inv.company else "Unknown",
            "camp_name": inv.camp.camp_name if inv.camp else None,
            "invoice_date": inv.invoice_date,
            "due_date": inv.due_date,
            "grand_total": inv.grand_total,
            "paid_amount": inv.paid_amount,
            "outstanding_amount": inv.outstanding_amount,
            "status": effective_status,
            "email_status": email_status,
            "cancellation_reason": inv.cancellation_reason,
            **ref_info,
            "created_by_name": inv.creator.name if inv.creator else "Admin",
            "created_at": inv.created_at,
        })

    return results, total_records, total_pages
