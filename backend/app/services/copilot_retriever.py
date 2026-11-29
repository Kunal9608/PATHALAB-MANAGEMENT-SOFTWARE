"""
Copilot Deterministic Retriever — Backend is the Source of Truth.
Zero Hallucinations, RBAC verification, safe parameterized queries,
Redis-first cache-aside, and strict LookupStatus contract.
"""
import re
import logging
from enum import Enum
from dataclasses import dataclass
from typing import Optional, Any, Dict, List, Tuple
from datetime import datetime, time, date, timedelta, timezone
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, case, text
from sqlalchemy.exc import OperationalError, InterfaceError, SQLAlchemyError

from backend.app.models.user import User, RoleEnum, ViewScopeEnum
from backend.app.models.patient import Patient, PatientStatusEnum
from backend.app.models.report import Report
from backend.app.models.test import Test
from backend.app.models.test_parameter import TestParameter
from backend.app.models.patient_test_result import PatientTestResult
from backend.app.models.patient_test import PatientTest
from backend.app.models.doctor import Doctor
from backend.app.models.expense import Expense
from backend.app.models.audit_log import AuditLog
from backend.app.models.attendance_event import AttendanceEvent, EventTypeEnum
from backend.app.models.cached_patient_registration import CachedPatientRegistration
from backend.app.models.active_session import ActiveSession
from backend.app.models.login_history import LoginHistory
from backend.app.models.corporate_billing import (
    CorporateCompany, CorporateCamp, CorporateInvoice, CorporatePayment, InvoiceStatusEnum
)
from backend.app.core import copilot_cache
from backend.app.config import settings

logger = logging.getLogger("akriti.copilot.retriever")

IST = timezone(timedelta(hours=5, minutes=30))


class LookupStatus(str, Enum):
    success = "success"
    not_found = "not_found"
    invalid_input = "invalid_input"
    ambiguous = "ambiguous"
    forbidden = "forbidden"
    service_unavailable = "service_unavailable"
    error = "error"


@dataclass
class BackendLookupResult:
    status: LookupStatus
    entity_type: str
    identifier: Optional[str] = None
    data: Optional[Any] = None
    message: Optional[str] = None
    is_cached: bool = False
    cache_source: Optional[str] = None
    suggestions: Optional[List[str]] = None


def _query_total_patient_due(db: Session) -> float:
    """Compute total positive outstanding balance across non-deleted patients in SQL."""
    raw_due = (
        func.coalesce(Patient.total_amount, 0)
        - func.coalesce(Patient.discount_amount, 0)
        - func.coalesce(Patient.amount_paid, 0)
    )
    due_sum = (
        db.query(func.sum(case((raw_due > 0, raw_due), else_=0)))
        .filter(Patient.deleted_at.is_(None))
        .scalar()
        or 0
    )
    return float(due_sum)


# Standard: PAT followed by 6 to 12 digits (e.g. PAT260050, PAT2610000000 for 10M+ scale)
# Legacy:   AKR followed by 6 to 12 digits (e.g. AKR1234567)
PATIENT_ID_EXACT_REGEX = re.compile(r'^(PAT\d{6,12}|AKR\d{6,12})$', re.IGNORECASE)
PATIENT_ID_SCAN_REGEX = re.compile(r'\b(PAT\d{6,12}|AKR\d{6,12})\b', re.IGNORECASE)
# Malformed patient candidate: hyphenated patterns like PAT-TEST-001 or unpadded PAT123
MALFORMED_PATIENT_SCAN_REGEX = re.compile(r'\b((?:PAT|AKR)[-_][A-Z0-9_\-]+|(?:PAT|AKR)\d+[A-Z0-9_\-]*)\b', re.IGNORECASE)

RESERVED_WORDS = {
    "PATIENT", "PATIENTS", "PATHOLOGY", "PATHLAB", "PATTERN", "PATTERNS",
    "PATH", "PATHS", "PATCH", "PATCHES", "PATROL"
}

PHONE_EXACT_REGEX = re.compile(r'^[6-9]\d{9}$')
PHONE_SCAN_REGEX = re.compile(r'\b[6-9]\d{9}\b')

TEST_CODE_EXACT_REGEX = re.compile(r'^(TST|TEST)\d{3,6}$', re.IGNORECASE)
TEST_CODE_SCAN_REGEX = re.compile(r'\b((?:TST|TEST)\d{3,6})\b', re.IGNORECASE)

STAFF_ID_EXACT_REGEX = re.compile(r'^(?:STAFF|STF)\d{3,8}$', re.IGNORECASE)
STAFF_ID_SCAN_REGEX = re.compile(r'\b((?:STAFF|STF)\d{3,8})\b', re.IGNORECASE)

CORP_INVOICE_SCAN_REGEX = re.compile(r'\b(ADC[/-]CB[/-]\d{4}[-/]\d{2}[/-]\d{4})\b', re.IGNORECASE)


def validate_patient_id(candidate: str) -> Tuple[bool, Optional[str]]:
    """Validates patient code format against production and legacy specifications."""
    normalized = candidate.strip().upper()
    if PATIENT_ID_EXACT_REGEX.match(normalized):
        return True, normalized
    return False, normalized


# ── Core Deterministic Retrieval Functions ─────────────────────────────────────

async def retrieve_patient(
    db: Session,
    patient_code: str,
    current_user: User
) -> BackendLookupResult:
    """
    Deterministic retrieval for a single patient ID.
    Follows: Validate -> Negative Cache -> Redis Cache -> PostgreSQL -> Cache Result.
    """
    is_valid, normalized_id = validate_patient_id(patient_code)
    if not is_valid or not normalized_id:
        return BackendLookupResult(
            status=LookupStatus.invalid_input,
            entity_type="patient",
            identifier=patient_code,
            message=f"Invalid patient ID format: '{patient_code}'. Patient ID must follow format 'PAT' followed by 6-8 digits (e.g. PAT260050) or legacy 'AKR' format."
        )

    # 1. Check Negative Cache
    neg_key = copilot_cache.patient_not_found_key(normalized_id)
    if await copilot_cache.get_negative_cache(neg_key):
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="patient",
            identifier=normalized_id,
            message=f"No patient record exists with ID {normalized_id} in the current database.",
            is_cached=True,
            cache_source="redis_negative"
        )

    # 2. Check Scoped Redis Cache
    scope = "all" if getattr(current_user, 'role', None) == RoleEnum.admin or getattr(current_user, 'view_scope', None) == ViewScopeEnum.all else f"user:{current_user.id}"
    cache_key = copilot_cache.patient_key(normalized_id, scope)
    cached_data = await copilot_cache.get_cached(cache_key)
    if cached_data is not None:
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="patient",
            identifier=normalized_id,
            data=cached_data,
            is_cached=True,
            cache_source="redis"
        )

    # 3. Query PostgreSQL with Safe Parameterized Lookup
    try:
        query = db.query(Patient).filter(
            Patient.patient_code == normalized_id,
            Patient.deleted_at.is_(None)
        )
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            query = query.filter(Patient.collected_by == current_user.id)

        patient = query.first()

    except (OperationalError, InterfaceError) as e:
        logger.error(f"PostgreSQL connection/operational failure during patient lookup: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="patient",
            identifier=normalized_id,
            message="Database connection error. Unable to verify patient records. Please try again in a few moments."
        )
    except SQLAlchemyError as e:
        logger.error(f"PostgreSQL query error during patient lookup: {e}")
        return BackendLookupResult(
            status=LookupStatus.error,
            entity_type="patient",
            identifier=normalized_id,
            message="Internal database error occurred while retrieving patient record."
        )

    # 4. Handle Not Found vs Forbidden
    if not patient:
        # Check if record exists under another staff member's scope (Forbidden vs Not Found)
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            try:
                exists_elsewhere = db.query(Patient.id).filter(
                    Patient.patient_code == normalized_id,
                    Patient.deleted_at.is_(None)
                ).first()
                if exists_elsewhere:
                    return BackendLookupResult(
                        status=LookupStatus.forbidden,
                        entity_type="patient",
                        identifier=normalized_id,
                        message="You do not have permission to access this patient record."
                    )
            except Exception:
                pass

        # Authoritative Not Found confirmed: Set negative cache to protect DB
        await copilot_cache.set_negative_cache(neg_key, ttl=settings.REDIS_NEGATIVE_TTL)
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="patient",
            identifier=normalized_id,
            message=f"No patient record exists with ID {normalized_id} in the current database."
        )

    # 5. Extract Structured Authorized Patient Data
    structured_patient = _extract_patient_details(db, patient)

    # 6. Cache Valid Result in Redis
    await copilot_cache.set_cached(cache_key, structured_patient, ttl=settings.REDIS_DEFAULT_TTL)

    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="patient",
        identifier=normalized_id,
        data=structured_patient,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_by_phone(
    db: Session,
    phone_number: str,
    current_user: User
) -> BackendLookupResult:
    """Retrieve patient records associated with a verified 10-digit mobile number."""
    if not PHONE_EXACT_REGEX.match(phone_number):
        return BackendLookupResult(
            status=LookupStatus.invalid_input,
            entity_type="phone",
            identifier=phone_number,
            message=f"Invalid mobile number format: '{phone_number}'. Must be a 10-digit number starting with 6-9."
        )

    scope = "all" if getattr(current_user, 'role', None) == RoleEnum.admin or getattr(current_user, 'view_scope', None) == ViewScopeEnum.all else f"user:{current_user.id}"
    cache_key = copilot_cache.phone_key(phone_number, scope)
    cached_data = await copilot_cache.get_cached(cache_key)
    if cached_data is not None:
        msg = None if cached_data else f"No patient records found associated with mobile number {phone_number}."
        return BackendLookupResult(
            status=LookupStatus.success if cached_data else LookupStatus.not_found,
            entity_type="phone",
            identifier=phone_number,
            data=cached_data,
            message=msg,
            is_cached=True,
            cache_source="redis"
        )

    try:
        query = db.query(Patient).filter(
            Patient.mobile == phone_number,
            Patient.deleted_at.is_(None)
        )
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            query = query.filter(Patient.collected_by == current_user.id)

        patients = query.order_by(Patient.created_at.desc()).limit(10).all()
    except (OperationalError, InterfaceError) as e:
        logger.error(f"PostgreSQL failure during phone search: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="phone",
            identifier=phone_number,
            message="Database connection error. Unable to verify records. Please try again."
        )

    if not patients:
        await copilot_cache.set_cached(cache_key, [], ttl=settings.REDIS_NEGATIVE_TTL)
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="phone",
            identifier=phone_number,
            message=f"No patient records found associated with mobile number {phone_number}."
        )

    structured_list = [_extract_patient_details(db, p) for p in patients]
    await copilot_cache.set_cached(cache_key, structured_list, ttl=settings.REDIS_DEFAULT_TTL)

    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="phone",
        identifier=phone_number,
        data=structured_list,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_test(
    db: Session,
    test_code: str
) -> BackendLookupResult:
    """Retrieve test catalog information by test code."""
    norm_code = test_code.strip().upper()
    cache_key = copilot_cache.test_key(norm_code)
    cached_data = await copilot_cache.get_cached(cache_key)
    if cached_data is not None:
        if not cached_data:
            return BackendLookupResult(
                status=LookupStatus.not_found,
                entity_type="test",
                identifier=norm_code,
                message=f"No laboratory test exists with code or name '{norm_code}' in the test catalog.",
                is_cached=True,
                cache_source="redis"
            )
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="test",
            identifier=norm_code,
            data=cached_data,
            is_cached=True,
            cache_source="redis"
        )

    try:
        test = db.query(Test).filter(
            or_(
                func.upper(Test.test_code) == norm_code,
                func.upper(Test.name) == norm_code,
                Test.name.ilike(f"%{norm_code}%")
            )
        ).first()
    except Exception as e:
        logger.error(f"Database error during test lookup: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="test",
            identifier=norm_code,
            message="Database connection error while retrieving test information."
        )

    if not test:
        await copilot_cache.set_cached(cache_key, {}, ttl=settings.REDIS_NEGATIVE_TTL)
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="test",
            identifier=norm_code,
            message=f"No laboratory test exists with code or name '{norm_code}' in the test catalog."
        )

    test_data = {
        "test_code": str(getattr(test, 'test_code', norm_code)),
        "name": str(getattr(test, 'name', '')),
        "price": float(getattr(test, 'price', 0)),
        "category": str(getattr(test, 'category', '')),
        "is_active": bool(getattr(test, 'is_active', True)),
        "parameters": [str(p.parameter_name) for p in test.parameters] if getattr(test, 'parameters', None) else []
    }
    await copilot_cache.set_cached(cache_key, test_data, ttl=settings.REDIS_DEFAULT_TTL)

    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="test",
        identifier=norm_code,
        data=test_data,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_finance(
    db: Session,
    current_user: User,
    specific_date: Optional[date] = None
) -> BackendLookupResult:
    """Compute exact financial revenue, expenses, and profit. ADMIN ONLY."""
    if getattr(current_user, 'role', None) != RoleEnum.admin:
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="finance",
            message="You do not have permission to access financial information."
        )

    date_str = specific_date.isoformat() if specific_date else date.today().isoformat()
    cache_key = copilot_cache.finance_key(date_str, "admin")
    cached = await copilot_cache.get_cached(cache_key)
    if cached is not None:
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="finance",
            data=cached,
            is_cached=True,
            cache_source="redis"
        )

    try:
        from sqlalchemy import case
        now_ist = datetime.now(timezone.utc).astimezone(IST)
        today_start = datetime.combine(now_ist.date(), time.min).replace(tzinfo=IST).astimezone(timezone.utc)
        yesterday_start = today_start - timedelta(days=1)
        yesterday_end = today_start
        month_start = datetime.combine(now_ist.date().replace(day=1), time.min).replace(tzinfo=IST).astimezone(timezone.utc)

        # Single-pass bounded aggregation for today / yesterday / current month (uses created_at keyset index)
        recent_agg = (
            db.query(
                func.coalesce(func.sum(case((Patient.created_at >= today_start, Patient.amount_paid), else_=0)), 0),
                func.coalesce(
                    func.sum(
                        case(
                            ((Patient.created_at >= yesterday_start) & (Patient.created_at < yesterday_end), Patient.amount_paid),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(func.sum(Patient.amount_paid), 0),
            )
            .filter(Patient.created_at >= min(yesterday_start, month_start), Patient.deleted_at.is_(None))
            .one()
        )
        today_rev, yesterday_rev, month_rev = recent_agg[0] or 0, recent_agg[1] or 0, recent_agg[2] or 0

        exp_agg = (
            db.query(
                func.coalesce(func.sum(case((Expense.created_at >= today_start, Expense.amount), else_=0)), 0),
                func.coalesce(
                    func.sum(
                        case(
                            ((Expense.created_at >= yesterday_start) & (Expense.created_at < yesterday_end), Expense.amount),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(func.sum(Expense.amount), 0),
            )
            .filter(Expense.created_at >= min(yesterday_start, month_start))
            .one()
        )
        today_exp, yesterday_exp, total_month_exp = exp_agg[0] or 0, exp_agg[1] or 0, exp_agg[2] or 0
        month_exp = total_month_exp

        # Cache-friendly all-time sums in one pass each
        total_rev = db.query(func.coalesce(func.sum(Patient.amount_paid), 0)).filter(Patient.deleted_at.is_(None)).scalar() or 0
        total_exp = db.query(func.coalesce(func.sum(Expense.amount), 0)).scalar() or 0
        total_patient_due = _query_total_patient_due(db)

        data: Dict[str, Any] = {
            "today_revenue": float(today_rev),
            "today_expense": float(today_exp),
            "today_net": float(today_rev - today_exp),
            "yesterday_revenue": float(yesterday_rev),
            "yesterday_expense": float(yesterday_exp),
            "yesterday_net": float(yesterday_rev - yesterday_exp),
            "month_revenue": float(month_rev),
            "month_expense": float(month_exp),
            "month_net": float(month_rev - month_exp),
            "total_revenue": float(total_rev),
            "total_expense": float(total_exp),
            "total_net": float(total_rev - total_exp),
            "total_patient_due": float(total_patient_due),
        }

        if specific_date:
            s_start = datetime.combine(specific_date, time.min).replace(tzinfo=IST).astimezone(timezone.utc)
            s_end = s_start + timedelta(days=1)
            s_rev = db.query(func.coalesce(func.sum(Patient.amount_paid), 0)).filter(
                Patient.created_at >= s_start, Patient.created_at < s_end, Patient.deleted_at.is_(None)
            ).scalar() or 0
            data["specific_date"] = specific_date.isoformat()
            data["specific_date_revenue"] = float(s_rev)

        await copilot_cache.set_cached(cache_key, data, ttl=settings.REDIS_FINANCE_TTL)
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="finance",
            data=data,
            is_cached=False,
            cache_source="postgresql"
        )
    except Exception as e:
        logger.error(f"Finance calculation error: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="finance",
            message="Database connection error while computing financial analytics."
        )


async def retrieve_pending_reports(
    db: Session,
    current_user: User
) -> BackendLookupResult:
    """Retrieve pending patient reports with RBAC scope."""
    scope = "all" if getattr(current_user, 'role', None) == RoleEnum.admin or getattr(current_user, 'view_scope', None) == ViewScopeEnum.all else f"user:{current_user.id}"
    cache_key = copilot_cache.pending_reports_key(scope)
    cached = await copilot_cache.get_cached(cache_key)
    if cached is not None:
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="pending_reports",
            data=cached,
            is_cached=True,
            cache_source="redis"
        )

    try:
        query = db.query(Patient).filter(
            Patient.status != PatientStatusEnum.report_ready,
            Patient.deleted_at.is_(None)
        )
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            query = query.filter(Patient.collected_by == current_user.id)

        pending_patients = query.order_by(Patient.created_at.desc()).limit(15).all()
        pending_list = []
        for p in pending_patients:
            status_str = p.status.value if hasattr(p.status, 'value') else str(p.status)
            p_date = getattr(p, 'sample_date', None)
            pending_list.append({
                "patient_code": p.patient_code,
                "name": p.name,
                "status": status_str,
                "date": str(p_date) if p_date else "N/A"
            })

        await copilot_cache.set_cached(cache_key, pending_list, ttl=settings.REDIS_DEFAULT_TTL)
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="pending_reports",
            data=pending_list,
            is_cached=False,
            cache_source="postgresql"
        )
    except Exception as e:
        logger.error(f"Error retrieving pending reports: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="pending_reports",
            message="Database error occurred while fetching pending reports."
        )


# ── Helper to format authorized patient details ────────────────────────────────

def _extract_patient_details(db: Session, patient: Patient) -> Dict[str, Any]:
    p: Any = patient
    # Doctor info
    doc_name = "Self"
    if p.doctor_id:
        doc = db.query(Doctor).filter(Doctor.id == p.doctor_id).first()
        if doc:
            doc_name = f"Dr. {doc.name}"

    # Collector info
    collector_name = "System"
    if p.collected_by:
        col = db.query(User).filter(User.id == p.collected_by).first()
        if col:
            collector_name = col.name

    # Reports — Retrieve ONLY the single latest report (e.g. latest version)
    reports_data = []
    reports = db.query(Report).filter(
        Report.patient_id == p.id
    ).order_by(Report.version.desc(), Report.uploaded_at.desc()).all()
    if reports:
        # Prefer the report marked is_latest=True, or fallback to the top version
        latest_r = next((r for r in reports if getattr(r, 'is_latest', False)), reports[0])
        r_up = getattr(latest_r, 'uploaded_at', None)
        uploaded_str = "N/A"
        if r_up:
            if r_up.tzinfo is None:
                r_up = r_up.replace(tzinfo=timezone.utc)
            uploaded_str = r_up.astimezone(IST).strftime('%d %b %Y, %I:%M %p')

        v_num = getattr(latest_r, 'version', 1)
        reports_data.append({
            "id": str(latest_r.id),
            "version": v_num,
            "version_label": f"v{v_num}" if v_num else "Latest",
            "is_latest": True,
            "uploaded_at": uploaded_str,
            "download_url": f"/api/v1/reports/download/{latest_r.id}?action=view"
        })

    # Booked Tests
    booked_tests = []
    patient_tests = db.query(PatientTest).filter(PatientTest.patient_id == p.id).all()
    for pt in patient_tests:
        pt_test = getattr(pt, 'test', None)
        t_name = pt_test.name if pt_test else "Test"
        price_snap = float(getattr(pt, 'price_at_booking', 0))
        booked_tests.append(f"{t_name} (Rs {price_snap})")

    # Test Results
    results_data = []
    test_results = db.query(PatientTestResult).filter(PatientTestResult.patient_id == p.id).all()
    for tr in test_results:
        param = db.query(TestParameter).filter(TestParameter.id == tr.parameter_id).first()
        if param:
            ref_str = ""
            if param.reference_text:
                ref_str = str(param.reference_text).strip()
            elif param.reference_low is not None and param.reference_high is not None:
                ref_str = f"{param.reference_low} - {param.reference_high}"
            elif param.reference_low is not None:
                ref_str = f">= {param.reference_low}"
            elif param.reference_high is not None:
                ref_str = f"<= {param.reference_high}"

            results_data.append({
                "parameter": param.parameter_name,
                "value": tr.entered_value,
                "unit": param.unit or "",
                "normal_range": ref_str,
                "is_abnormal": tr.is_abnormal
            })

    gender_val = p.gender.value if hasattr(p.gender, 'value') else str(p.gender)
    status_val = p.status.value if hasattr(p.status, 'value') else str(p.status)
    s_date = getattr(p, 'sample_date', None)

    return {
        "id": str(p.id),
        "patient_code": str(p.patient_code),
        "name": str(p.name),
        "age": int(p.age),
        "gender": gender_val,
        "mobile": str(p.mobile),
        "status": status_val,
        "sample_date": str(s_date) if s_date else "N/A",
        "total_amount": float(p.total_amount or 0),
        "discount_amount": float(p.discount_amount or 0),
        "amount_paid": float(p.amount_paid or 0),
        "amount_due": float(p.amount_due or 0),
        "payment_status": str(p.payment_status),
        "referred_by": doc_name,
        "collected_by": collector_name,
        "booked_tests": booked_tests,
        "reports": reports_data,
        "test_results": results_data
    }


async def retrieve_latest_reports(
    db: Session,
    current_user: User,
    limit: int = 5
) -> BackendLookupResult:
    """
    Retrieves the most recent released diagnostic reports with full patient details.
    Enforces RBAC: Staff only see their own patients unless view_scope == all.
    """
    cache_key = f"copilot:v1:latest_reports:role_{current_user.role}:scope_{current_user.view_scope}:user_{current_user.id}"
    cached_data = await copilot_cache.get_cached(cache_key)
    if cached_data is not None:
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="latest_reports",
            data=cached_data,
            is_cached=True,
            cache_source="redis"
        )

    try:
        # Check Report table first
        query = db.query(Report).join(Patient, Report.patient_id == Patient.id).filter(
            Patient.deleted_at.is_(None)
        )
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            query = query.filter(Patient.collected_by == current_user.id)

        reports = query.order_by(Report.uploaded_at.desc()).limit(limit).all()

        results_list = []
        if reports:
            for r in reports:
                p = r.patient
                p_details = _extract_patient_details(db, p)
                p_details["latest_report_id"] = str(r.id)
                p_details["latest_report_version"] = getattr(r, 'version', 1)
                r_up = getattr(r, 'uploaded_at', None)
                if r_up:
                    if r_up.tzinfo is None:
                        r_up = r_up.replace(tzinfo=timezone.utc)
                    p_details["latest_report_uploaded_at"] = r_up.astimezone(IST).strftime('%d %b %Y, %I:%M %p')
                else:
                    p_details["latest_report_uploaded_at"] = "N/A"
                p_details["latest_report_url"] = f"/api/v1/reports/download/{r.id}?action=view"
                results_list.append(p_details)
        else:
            # Fallback to patients with status == report_ready
            p_query = db.query(Patient).filter(
                Patient.deleted_at.is_(None),
                Patient.status == PatientStatusEnum.report_ready
            )
            if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
                p_query = p_query.filter(Patient.collected_by == current_user.id)
            ready_patients = p_query.order_by(Patient.updated_at.desc()).limit(limit).all()
            for p in ready_patients:
                results_list.append(_extract_patient_details(db, p))

        await copilot_cache.set_cached(cache_key, results_list, ttl=settings.REDIS_DEFAULT_TTL)
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="latest_reports",
            data=results_list,
            is_cached=False,
            cache_source="postgresql"
        )
    except Exception as e:
        logger.error(f"Error retrieving latest reports: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="latest_reports",
            message="Database error occurred while fetching latest reports."
        )


async def retrieve_latest_patient(
    db: Session,
    current_user: User
) -> BackendLookupResult:
    """
    Retrieves the most recently registered patient in the database.
    """
    try:
        query = db.query(Patient).filter(Patient.deleted_at.is_(None))
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            query = query.filter(Patient.collected_by == current_user.id)

        last_patient = query.order_by(Patient.created_at.desc()).first()
        if not last_patient:
            return BackendLookupResult(
                status=LookupStatus.not_found,
                entity_type="patient",
                message="No patient records found in the system."
            )
        data = _extract_patient_details(db, last_patient)
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="patient",
            identifier=str(last_patient.patient_code),
            data=data
        )
    except Exception as e:
        logger.error(f"Error retrieving latest patient: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="patient",
            message="Database error occurred while fetching recent patient."
        )


def _format_staff_profile(user: User, fallback_code: Optional[str] = None) -> Dict[str, Any]:
    role_str = user.role.value if hasattr(user.role, 'value') else str(user.role)
    scope_str = user.view_scope.value if hasattr(user.view_scope, 'value') else str(user.view_scope)
    reg_date = user.created_at.strftime("%d-%b-%Y") if user.created_at else "N/A"
    status_str = "Active" if user.is_active else "Inactive"

    return {
        "name": user.name,
        "staff_code": user.staff_code or fallback_code or "N/A",
        "role": role_str.capitalize(),
        "email": user.email,
        "mobile": user.mobile or "N/A",
        "status": status_str,
        "view_scope": scope_str.capitalize(),
        "registered_on": reg_date,
    }


async def retrieve_staff(
    db: Session,
    staff_code: str,
    current_user: User
) -> BackendLookupResult:
    """
    Retrieve real staff member profile by staff code (e.g. STAFF26003).
    Admin can view any staff; staff can only view their own profile.
    """
    norm_code = staff_code.strip().upper()
    is_admin = getattr(current_user, 'role', None) == RoleEnum.admin
    own_code = (getattr(current_user, 'staff_code', None) or "").strip().upper()
    if not is_admin and norm_code != own_code:
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="staff",
            identifier=norm_code,
            message="You do not have permission to view other staff members' profiles."
        )
    try:
        user = db.query(User).filter(
            func.upper(User.staff_code) == norm_code
        ).first()
    except Exception as e:
        logger.error(f"Database error during staff lookup: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="staff",
            identifier=norm_code,
            message="Database connection error while retrieving staff information."
        )

    if not user:
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="staff",
            identifier=norm_code,
            message=f"No staff member exists with code '{norm_code}' in Akriti Diagnostics database."
        )

    staff_data = _format_staff_profile(user, fallback_code=norm_code)

    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="staff",
        identifier=norm_code,
        data=staff_data,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_staff_by_phone(
    db: Session,
    phone_number: str,
    current_user: User
) -> BackendLookupResult:
    """
    Retrieve real staff member profile by mobile number (Admin only, or own mobile).
    """
    clean_phone = re.sub(r'\D', '', phone_number)
    if len(clean_phone) > 10 and clean_phone.startswith("91"):
        clean_phone = clean_phone[-10:]
    is_admin = getattr(current_user, 'role', None) == RoleEnum.admin
    own_phone = re.sub(r'\D', '', getattr(current_user, 'mobile', '') or '')[-10:]
    if not is_admin and clean_phone != own_phone:
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="staff",
            identifier=clean_phone,
            message="You do not have permission to view other staff members' profiles."
        )
    try:
        user = db.query(User).filter(
            User.mobile == clean_phone
        ).first()
    except Exception as e:
        logger.error(f"Database error during staff phone lookup: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="staff",
            identifier=clean_phone,
            message="Database connection error while retrieving staff information."
        )

    if not user:
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="staff",
            identifier=clean_phone,
            message=f"No staff member found associated with mobile number {clean_phone} in Akriti Diagnostics database."
        )

    staff_data = _format_staff_profile(user)

    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="staff",
        identifier=clean_phone,
        data=staff_data,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_staff_by_name(
    db: Session,
    name: str,
    current_user: User
) -> BackendLookupResult:
    """
    Retrieve staff member profile by name (Admin only).
    """
    if getattr(current_user, 'role', None) != RoleEnum.admin:
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="staff",
            identifier=name,
            message="You do not have permission to search other staff members."
        )
    clean_name = name.strip()
    try:
        users = db.query(User).filter(
            User.name.ilike(f"%{clean_name}%")
        ).all()
    except Exception as e:
        logger.error(f"Database error during staff name lookup: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="staff",
            identifier=clean_name,
            message="Database connection error while retrieving staff information."
        )

    if not users:
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="staff",
            identifier=clean_name,
            message=f"No staff member found matching '{clean_name}' in Akriti Diagnostics database."
        )

    if len(users) == 1:
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="staff",
            identifier=clean_name,
            data=_format_staff_profile(users[0]),
            is_cached=False,
            cache_source="postgresql"
        )
    else:
        results = [_format_staff_profile(u) for u in users]
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="staff_list",
            identifier=clean_name,
            data=results,
            is_cached=False,
            cache_source="postgresql"
        )


async def retrieve_all_staff(
    db: Session,
    current_user: User
) -> BackendLookupResult:
    """Retrieve verified list of staff members from users table (Admin only)."""
    if getattr(current_user, 'role', None) != RoleEnum.admin:
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="staff_list",
            message="You do not have permission to view the staff directory or staff count."
        )
    try:
        staff_members = db.query(User).filter(User.role == RoleEnum.staff).order_by(User.created_at.asc()).all()
        staff_list = []
        for s in staff_members:
            staff_list.append({
                "name": s.name,
                "staff_code": s.staff_code or "N/A",
                "email": s.email,
                "mobile": s.mobile or "N/A",
                "status": "Active" if s.is_active else "Inactive",
                "face_registered": bool(getattr(s, "face_registered", False)),
            })
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="staff_list",
            data=staff_list,
            is_cached=False,
            cache_source="postgresql"
        )
    except Exception as e:
        logger.error(f"Error retrieving staff list: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="staff_list",
            message="Database error occurred while fetching staff list."
        )


async def retrieve_all_tests(db: Session) -> BackendLookupResult:
    """Retrieve verified catalog of active laboratory tests with prices."""
    try:
        tests = db.query(Test).filter(Test.is_active.is_(True)).order_by(Test.category, Test.name).all()
        test_list = []
        for t in tests:
            test_list.append({
                "test_code": t.test_code,
                "name": t.name,
                "price": float(t.price),
                "category": t.category or "General"
            })
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="test_catalog",
            data=test_list,
            is_cached=False,
            cache_source="postgresql"
        )
    except Exception as e:
        logger.error(f"Error retrieving test catalog: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="test_catalog",
            message="Database connection error while retrieving test catalog."
        )


async def retrieve_by_patient_name(
    db: Session,
    name_query: str,
    current_user: User
) -> BackendLookupResult:
    """
    Search patient records by name with strict RBAC enforcement.
    """
    clean_name = name_query.strip()
    if len(clean_name) < 2:
        return BackendLookupResult(
            status=LookupStatus.invalid_input,
            entity_type="patient",
            message="Please provide at least 2 characters for patient name search."
        )

    try:
        query = db.query(Patient).filter(
            Patient.name.ilike(f"%{clean_name}%"),
            Patient.deleted_at.is_(None)
        )
        if getattr(current_user, 'role', None) == RoleEnum.staff and getattr(current_user, 'view_scope', None) != ViewScopeEnum.all:
            query = query.filter(Patient.collected_by == current_user.id)

        patients = query.order_by(Patient.created_at.desc()).limit(10).all()
    except Exception as e:
        logger.error(f"PostgreSQL failure during patient name search: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="patient",
            identifier=clean_name,
            message="Database connection error while searching patient records."
        )

    if not patients:
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="patient",
            identifier=clean_name,
            message=f"No patient records found matching name '{clean_name}' in the database."
        )

    structured_list = [_extract_patient_details(db, p) for p in patients]
    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="patient",
        identifier=clean_name,
        data=structured_list,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_doctors(
    db: Session,
    current_user: User,
    doctor_query: Optional[str] = None
) -> BackendLookupResult:
    """
    Retrieve registered referring doctors from database.
    Hides commercial commission data from staff (Admin only).
    """
    try:
        query = db.query(Doctor).filter(Doctor.is_active.is_(True))
        if doctor_query:
            clean_q = doctor_query.strip().replace("Dr.", "").replace("Dr", "").strip()
            query = query.filter(Doctor.name.ilike(f"%{clean_q}%"))

        doctors = query.order_by(Doctor.name.asc()).all()
    except Exception as e:
        logger.error(f"Error retrieving doctors: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="doctor",
            message="Database connection error while retrieving doctor records."
        )

    if not doctors:
        not_found_msg = f"No doctor registered with name '{doctor_query}' in the database." if doctor_query else "No doctors registered in the system."
        return BackendLookupResult(
            status=LookupStatus.not_found,
            entity_type="doctor",
            identifier=doctor_query,
            message=not_found_msg
        )

    is_admin = getattr(current_user, 'role', None) == RoleEnum.admin
    doc_list = []
    for d in doctors:
        doc_item = {
            "name": f"Dr. {d.name}" if not d.name.lower().startswith("dr") else d.name,
            "clinic_name": d.clinic_name or "N/A",
            "is_active": d.is_active
        }
        if is_admin:
            doc_item["commission_pct"] = float(d.commission_pct or 0.0)
        doc_list.append(doc_item)

    return BackendLookupResult(
        status=LookupStatus.success,
        entity_type="doctor",
        identifier=doctor_query,
        data=doc_list,
        is_cached=False,
        cache_source="postgresql"
    )


async def retrieve_corporate_billing(
    db: Session,
    message: str,
    current_user: User
) -> BackendLookupResult:
    """
    Deterministic retriever for Corporate & Government Bulk Billing analytics.
    STRICTLY READ-ONLY. Zero mutation capability.
    Enforces Admin authorization — Staff queries are strictly rejected.
    """
    # 1. Authorization Gate
    if getattr(current_user, 'role', None) != RoleEnum.admin:
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="corporate_billing",
            message="You do not have permission to access Corporate Billing information."
        )

    msg_lower = message.lower().strip()

    # 2. Strict Mutation Defense
    mutation_keywords = [
        "delete", "remove", "drop", "truncate", "cancel", "create", "insert",
        "update", "change", "alter", "modify", "record payment", "add payment",
        "issue invoice", "send email"
    ]
    if any(k in msg_lower for k in mutation_keywords):
        return BackendLookupResult(
            status=LookupStatus.forbidden,
            entity_type="corporate_billing",
            message="Security Policy: PathLab AI Copilot is strictly read-only. Modifying, creating, cancelling, or deleting corporate billing records via AI is forbidden. Please use the authorized Admin Corporate Billing dashboard."
        )

    try:
        # Check if looking for specific invoice number
        inv_matches = CORP_INVOICE_SCAN_REGEX.findall(message)
        if inv_matches:
            target_num = inv_matches[0].upper().replace("-", "/")
            inv = db.query(CorporateInvoice).filter(
                func.upper(CorporateInvoice.invoice_number) == target_num
            ).first()
            if not inv:
                return BackendLookupResult(
                    status=LookupStatus.not_found,
                    entity_type="corporate_billing",
                    identifier=target_num,
                    message=f"No matching record was found in the PathLab database for corporate invoice '{target_num}'."
                )

            comp_name = inv.company.company_name if inv.company else "Unknown Organization"
            camp_name = inv.camp.camp_name if inv.camp else "N/A"
            inv_data = {
                "invoice_number": inv.invoice_number,
                "company_name": comp_name,
                "camp_name": camp_name,
                "invoice_date": inv.invoice_date.strftime("%d-%b-%Y") if inv.invoice_date else "N/A",
                "due_date": inv.due_date.strftime("%d-%b-%Y") if inv.due_date else "N/A",
                "grand_total": float(inv.grand_total or 0),
                "paid_amount": float(inv.paid_amount or 0),
                "outstanding_amount": float(inv.outstanding_amount or 0),
                "status": inv.status.upper()
            }
            return BackendLookupResult(
                status=LookupStatus.success,
                entity_type="corporate_billing",
                identifier=target_num,
                data=inv_data,
                is_cached=False,
                cache_source="postgresql"
            )

        # Check if querying a specific company (SQL-bounded + aggregate metrics, zero full-table invoice load)
        companies = (
            db.query(CorporateCompany)
            .filter(CorporateCompany.deleted_at.is_(None))
            .order_by(CorporateCompany.created_at.desc())
            .limit(250)
            .all()
        )
        matched_company = None
        for c in companies:
            c_name = c.company_name.lower()
            if c_name in msg_lower or (len(c_name.split()) > 1 and any(part in msg_lower for part in c_name.split() if len(part) > 3)):
                matched_company = c
                break

        if matched_company:
            today = date.today()
            agg = (
                db.query(
                    func.count(CorporateInvoice.id),
                    func.coalesce(func.sum(CorporateInvoice.grand_total), 0),
                    func.coalesce(func.sum(CorporateInvoice.paid_amount), 0),
                    func.coalesce(func.sum(CorporateInvoice.outstanding_amount), 0),
                    func.coalesce(
                        func.sum(
                            case(
                                ((CorporateInvoice.due_date < today) & (CorporateInvoice.outstanding_amount > 0), CorporateInvoice.outstanding_amount),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                )
                .filter(
                    CorporateInvoice.company_id == matched_company.id,
                    CorporateInvoice.status != InvoiceStatusEnum.draft.value,
                    CorporateInvoice.status != InvoiceStatusEnum.cancelled.value,
                )
                .one()
            )
            recent_invoices = (
                db.query(CorporateInvoice)
                .filter(
                    CorporateInvoice.company_id == matched_company.id,
                    CorporateInvoice.status != InvoiceStatusEnum.draft.value,
                    CorporateInvoice.status != InvoiceStatusEnum.cancelled.value,
                )
                .order_by(CorporateInvoice.invoice_date.desc(), CorporateInvoice.created_at.desc())
                .limit(10)
                .all()
            )

            data = {
                "company_name": matched_company.company_name,
                "organization_type": matched_company.organization_type,
                "contact_person": matched_company.contact_person,
                "email": matched_company.email,
                "phone": matched_company.phone,
                "total_invoices": int(agg[0] or 0),
                "total_billed": float(agg[1] or 0),
                "total_paid": float(agg[2] or 0),
                "total_outstanding": float(agg[3] or 0),
                "overdue_amount": float(agg[4] or 0),
                "invoices": [
                    {
                        "invoice_number": i.invoice_number,
                        "date": i.invoice_date.strftime("%d-%b-%Y") if i.invoice_date else "N/A",
                        "amount": float(i.grand_total or 0),
                        "status": i.status.upper()
                    }
                    for i in recent_invoices
                ]
            }
            return BackendLookupResult(
                status=LookupStatus.success,
                entity_type="corporate_billing",
                identifier=matched_company.company_name,
                data=data,
                is_cached=False,
                cache_source="postgresql"
            )

        # Check if querying camp highest billing (single SQL GROUP BY query)
        if "highest billing" in msg_lower or "top camp" in msg_lower:
            top_row = (
                db.query(
                    CorporateCamp,
                    func.coalesce(func.sum(CorporateInvoice.grand_total), 0).label("billed_total"),
                )
                .join(CorporateInvoice, CorporateInvoice.camp_id == CorporateCamp.id)
                .filter(
                    CorporateInvoice.status.notin_([InvoiceStatusEnum.draft.value, InvoiceStatusEnum.cancelled.value])
                )
                .group_by(CorporateCamp.id)
                .order_by(func.sum(CorporateInvoice.grand_total).desc())
                .first()
            )
            if top_row and float(top_row[1] or 0) > 0:
                top_camp, top_amount = top_row[0], float(top_row[1])
                data = {
                    "top_camp_name": top_camp.camp_name,
                    "location": top_camp.location,
                    "company": top_camp.company.company_name if top_camp.company else "N/A",
                    "total_billed": top_amount
                }
                return BackendLookupResult(
                    status=LookupStatus.success,
                    entity_type="corporate_billing",
                    data=data,
                    is_cached=False,
                    cache_source="postgresql"
                )
            else:
                return BackendLookupResult(
                    status=LookupStatus.not_found,
                    entity_type="corporate_billing",
                    message="No diagnostic camps with issued billing records were found."
                )

        # General Corporate Billing Summary / Overdue queries (SQL single-pass aggregates + LIMIT 10)
        today = date.today()
        month_start = today.replace(day=1)

        summary_agg = (
            db.query(
                func.count(CorporateInvoice.id),
                func.coalesce(func.sum(CorporateInvoice.grand_total), 0),
                func.coalesce(func.sum(CorporateInvoice.paid_amount), 0),
                func.coalesce(func.sum(CorporateInvoice.outstanding_amount), 0),
                func.coalesce(func.sum(case((CorporateInvoice.invoice_date >= month_start, CorporateInvoice.grand_total), else_=0)), 0),
                func.coalesce(func.sum(case((CorporateInvoice.invoice_date >= month_start, CorporateInvoice.paid_amount), else_=0)), 0),
                func.coalesce(func.sum(case(((CorporateInvoice.due_date < today) & (CorporateInvoice.outstanding_amount > 0), CorporateInvoice.outstanding_amount), else_=0)), 0),
                func.coalesce(func.sum(case(((CorporateInvoice.due_date < today) & (CorporateInvoice.outstanding_amount > 0), 1), else_=0)), 0),
            )
            .filter(
                CorporateInvoice.status != InvoiceStatusEnum.draft.value,
                CorporateInvoice.status != InvoiceStatusEnum.cancelled.value,
            )
            .one()
        )

        overdue_rows = (
            db.query(CorporateInvoice)
            .filter(
                CorporateInvoice.status != InvoiceStatusEnum.draft.value,
                CorporateInvoice.status != InvoiceStatusEnum.cancelled.value,
                CorporateInvoice.due_date < today,
                CorporateInvoice.outstanding_amount > 0,
            )
            .order_by(CorporateInvoice.due_date.asc())
            .limit(10)
            .all()
        )
        overdue_invoices = [
            {
                "invoice_number": i.invoice_number,
                "company": i.company.company_name if i.company else "Unknown",
                "due_date": i.due_date.strftime("%d-%b-%Y") if i.due_date else "N/A",
                "outstanding": float(i.outstanding_amount or 0)
            }
            for i in overdue_rows
        ]

        data = {
            "total_invoices": int(summary_agg[0] or 0),
            "total_corporate_billed": float(summary_agg[1] or 0),
            "total_corporate_paid": float(summary_agg[2] or 0),
            "total_corporate_outstanding": float(summary_agg[3] or 0),
            "month_corporate_billed": float(summary_agg[4] or 0),
            "month_corporate_paid": float(summary_agg[5] or 0),
            "total_overdue_amount": float(summary_agg[6] or 0),
            "overdue_invoices_count": int(summary_agg[7] or 0),
            "overdue_invoices": overdue_invoices,
        }
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="corporate_billing",
            data=data,
            is_cached=False,
            cache_source="postgresql"
        )

    except Exception as e:
        logger.error(f"Error querying corporate billing in copilot: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="corporate_billing",
            message="Database connection error while retrieving corporate billing information."
        )


async def retrieve_attendance_summary(
    db: Session,
    current_user: User,
    target_date: Optional[date] = None,
) -> BackendLookupResult:
    """
    Read-only attendance summary for today (IST) or target_date.
    Admin sees all staff attendance; Staff sees only their own attendance events.
    """
    try:
        ist_now = datetime.now(timezone.utc).astimezone(IST)
        ref_date = target_date or ist_now.date()
        day_start_ist = datetime.combine(ref_date, time.min).replace(tzinfo=IST)
        day_end_ist = day_start_ist + timedelta(days=1)
        day_start_utc = day_start_ist.astimezone(timezone.utc)
        day_end_utc = day_end_ist.astimezone(timezone.utc)

        is_admin = getattr(current_user, 'role', None) == RoleEnum.admin
        q = db.query(AttendanceEvent).filter(
            AttendanceEvent.event_time >= day_start_utc,
            AttendanceEvent.event_time < day_end_utc,
        )
        if not is_admin:
            q = q.filter(AttendanceEvent.user_id == current_user.id)

        events = q.order_by(AttendanceEvent.event_time.asc()).all()

        if not is_admin:
            formatted = []
            for ev in events:
                t_val = ev.event_time
                if t_val and t_val.tzinfo is None:
                    t_val = t_val.replace(tzinfo=timezone.utc)
                t_str = t_val.astimezone(IST).strftime("%I:%M %p") if t_val else "N/A"
                ev_type = ev.event_type.value if hasattr(ev.event_type, "value") else str(ev.event_type)
                formatted.append({"event": ev_type, "time": t_str})
            return BackendLookupResult(
                status=LookupStatus.success,
                entity_type="attendance",
                data={
                    "scope": "own",
                    "date": ref_date.isoformat(),
                    "events": formatted,
                    "present": len(formatted) > 0,
                },
            )

        # Admin view: summarize across all active staff
        active_staff = db.query(User).filter(User.role == RoleEnum.staff, User.is_active == True).order_by(User.name.asc()).all()
        user_events: Dict[str, List[AttendanceEvent]] = {}
        for ev in events:
            user_events.setdefault(str(ev.user_id), []).append(ev)

        present_list = []
        absent_list = []
        for s in active_staff:
            evs = user_events.get(str(s.id), [])
            if evs:
                first_in = next((e for e in evs if (e.event_type.value if hasattr(e.event_type, "value") else str(e.event_type)) == "check_in"), evs[0])
                last_out = next((e for e in reversed(evs) if (e.event_type.value if hasattr(e.event_type, "value") else str(e.event_type)) == "check_out"), None)
                t_in = first_in.event_time
                if t_in and t_in.tzinfo is None:
                    t_in = t_in.replace(tzinfo=timezone.utc)
                in_str = t_in.astimezone(IST).strftime("%I:%M %p") if t_in else "N/A"
                out_str = None
                if last_out and last_out.event_time:
                    t_out = last_out.event_time
                    if t_out.tzinfo is None:
                        t_out = t_out.replace(tzinfo=timezone.utc)
                    out_str = t_out.astimezone(IST).strftime("%I:%M %p")
                present_list.append({
                    "name": s.name,
                    "staff_code": s.staff_code or "N/A",
                    "check_in": in_str,
                    "check_out": out_str,
                })
            else:
                absent_list.append({"name": s.name, "staff_code": s.staff_code or "N/A"})

        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="attendance",
            data={
                "scope": "admin",
                "date": ref_date.isoformat(),
                "total_active_staff": len(active_staff),
                "present_count": len(present_list),
                "absent_count": len(absent_list),
                "present_staff": present_list,
                "absent_staff": absent_list,
            },
        )
    except Exception as e:
        logger.error(f"Error retrieving attendance summary: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="attendance",
            message="Database error while retrieving attendance summary.",
        )


async def retrieve_failed_registrations(
    db: Session,
    current_user: User,
) -> BackendLookupResult:
    """
    Strictly creator-isolated read-only lookup of failed offline registrations
    for the currently logged-in user (Admin or Staff).
    """
    try:
        rows = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.owner_id == current_user.id,
                CachedPatientRegistration.status == "FAILED",
            )
            .order_by(CachedPatientRegistration.created_at.desc())
            .limit(15)
            .all()
        )
        items = []
        for r in rows:
            pdata = r.patient_data or {}
            items.append({
                "temp_ref_id": r.temp_ref_id,
                "patient_name": pdata.get("name", "Unknown"),
                "mobile": pdata.get("mobile", "N/A"),
                "reason": r.failure_reason or "Sync error",
                "retry_count": int(r.retry_count or 0),
            })
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="failed_registrations",
            data={"count": len(items), "items": items},
        )
    except Exception as e:
        logger.error(f"Error retrieving failed registrations: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="failed_registrations",
            message="Database error while retrieving failed registrations.",
        )


async def retrieve_security_activity(
    db: Session,
    current_user: User,
) -> BackendLookupResult:
    """
    Read-only sessions & login history summary.
    Admin sees system-wide active sessions & recent login attempts; Staff sees ONLY their own.
    """
    try:
        is_admin = getattr(current_user, 'role', None) == RoleEnum.admin
        sess_q = db.query(ActiveSession).filter(ActiveSession.revoked_at.is_(None))
        lh_q = db.query(LoginHistory)
        if not is_admin:
            sess_q = sess_q.filter(ActiveSession.user_id == current_user.id)
            lh_q = lh_q.filter(LoginHistory.user_id == current_user.id)

        active_sessions_count = sess_q.count()
        recent_logins = lh_q.order_by(LoginHistory.attempted_at.desc()).limit(8).all()
        login_items = []
        for l in recent_logins:
            t_val = l.attempted_at
            if t_val and t_val.tzinfo is None:
                t_val = t_val.replace(tzinfo=timezone.utc)
            t_str = t_val.astimezone(IST).strftime("%d %b %Y, %I:%M %p") if t_val else "N/A"
            out_str = l.outcome.value if hasattr(l.outcome, "value") else str(l.outcome)
            login_items.append({
                "email": l.email_attempted,
                "outcome": out_str,
                "ip": l.ip_address,
                "time": t_str,
            })
        return BackendLookupResult(
            status=LookupStatus.success,
            entity_type="security_activity",
            data={
                "scope": "admin" if is_admin else "own",
                "active_sessions_count": active_sessions_count,
                "recent_logins": login_items,
            },
        )
    except Exception as e:
        logger.error(f"Error retrieving security activity: {e}")
        return BackendLookupResult(
            status=LookupStatus.service_unavailable,
            entity_type="security_activity",
            message="Database error while retrieving session and login activity.",
        )


async def retrieve_lab_overview(
    db: Session,
    current_user: User,
) -> Dict[str, Any]:
    """
    Role-scoped live read-only summary across Akriti Diagnostics tables.
    Provides verified factual grounding to prevent false 'Not Found' replies.
    """
    is_admin = getattr(current_user, 'role', None) == RoleEnum.admin
    has_all_patients = is_admin or getattr(current_user, 'view_scope', None) == ViewScopeEnum.all

    ist_now = datetime.now(timezone.utc).astimezone(IST)
    today_start_utc = datetime.combine(ist_now.date(), time.min).replace(tzinfo=IST).astimezone(timezone.utc)

    p_q = db.query(Patient).filter(Patient.deleted_at.is_(None))
    if not has_all_patients:
        p_q = p_q.filter(Patient.collected_by == current_user.id)

    # Fast Redis cache (60s) for lab overview counts at 50M scale
    ov_cache_key = f"copilot:lab_overview:{'admin' if is_admin else ('staff_all' if has_all_patients else str(current_user.id))}"
    cached_ov = await copilot_cache.get_cached(ov_cache_key)
    if isinstance(cached_ov, dict):
        return cached_ov

    # Avoid slow exact full-table count at 50M scale when unfiltered: use indexed estimate + bounded exact counts
    if has_all_patients:
        est_row = db.execute(
            text("SELECT COALESCE(reltuples::bigint, 0) FROM pg_class WHERE relname = 'patients'")
        ).scalar()
        total_patients = int(est_row or 0) if (est_row or 0) > 100000 else p_q.count()
    else:
        total_patients = p_q.count()
    today_patients = p_q.filter(Patient.created_at >= today_start_utc).count()
    pending_reports = p_q.filter(
        Patient.status.in_([PatientStatusEnum.registered, PatientStatusEnum.sample_collected, PatientStatusEnum.processing])
    ).count()
    ready_reports = max(0, total_patients - pending_reports) if has_all_patients and total_patients > 100000 else p_q.filter(
        Patient.status == PatientStatusEnum.report_ready
    ).count()

    active_tests_count = db.query(Test).filter(Test.is_active == True).count()
    active_doctors_count = db.query(Doctor).filter(Doctor.is_active == True).count()
    own_failed_count = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.owner_id == current_user.id,
        CachedPatientRegistration.status == "FAILED",
    ).count()

    overview: Dict[str, Any] = {
        "role": "admin" if is_admin else "staff",
        "total_accessible_patients": total_patients,
        "today_patients": today_patients,
        "pending_reports": pending_reports,
        "ready_reports": ready_reports,
        "active_tests_count": active_tests_count,
        "active_doctors_count": active_doctors_count,
        "my_failed_registrations": own_failed_count,
    }

    if is_admin:
        total_staff = db.query(User).filter(User.role == RoleEnum.staff).count()
        active_staff = db.query(User).filter(User.role == RoleEnum.staff, User.is_active == True).count()
        face_enrolled = db.query(User).filter(User.role == RoleEnum.staff, User.face_registered == True).count()
        today_att_users = (
            db.query(AttendanceEvent.user_id)
            .filter(AttendanceEvent.event_time >= today_start_utc)
            .distinct()
            .count()
        )
        today_rev = db.query(func.sum(Patient.amount_paid)).filter(
            Patient.created_at >= today_start_utc, Patient.deleted_at.is_(None)
        ).scalar() or 0
        today_exp = db.query(func.sum(Expense.amount)).filter(Expense.created_at >= today_start_utc).scalar() or 0
        total_due = _query_total_patient_due(db)
        corp_companies = db.query(CorporateCompany).filter(CorporateCompany.deleted_at.is_(None)).count()
        corp_invoices = db.query(CorporateInvoice).filter(
            CorporateInvoice.status.notin_([InvoiceStatusEnum.draft.value, InvoiceStatusEnum.cancelled.value])
        ).count()
        overview.update({
            "total_staff": total_staff,
            "active_staff": active_staff,
            "inactive_staff": max(0, total_staff - active_staff),
            "face_enrolled_staff": face_enrolled,
            "today_staff_present": today_att_users,
            "today_revenue": float(today_rev),
            "today_expense": float(today_exp),
            "total_patient_due": float(total_due),
            "corporate_companies_count": corp_companies,
            "corporate_active_invoices": corp_invoices,
        })

    await copilot_cache.set_cached(ov_cache_key, overview, ttl=60)
    return overview



