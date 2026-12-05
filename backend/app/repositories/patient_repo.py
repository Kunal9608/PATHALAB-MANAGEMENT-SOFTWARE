"""Patient repository — all DB queries for patients, patient_tests."""
from sqlalchemy.orm import Session, joinedload, selectinload
from sqlalchemy import func, or_, and_, desc
from typing import Optional, List, Tuple
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
import uuid

from backend.app.models.patient import Patient, PatientStatusEnum
from backend.app.models.patient_test import PatientTest
from backend.app.models.test import Test
from backend.app.models.doctor import Doctor
from backend.app.models.patient_status_history import PatientStatusHistory


def create_patient(db: Session, **kwargs) -> Patient:
    patient = Patient(**kwargs)
    db.add(patient)
    db.flush()
    return patient


def add_patient_test(db: Session, patient_id: uuid.UUID, test_id: uuid.UUID, price: float) -> PatientTest:
    pt = PatientTest(patient_id=patient_id, test_id=test_id, price_at_booking=price)
    db.add(pt)
    db.flush()
    return pt

def get_by_id(db: Session, patient_id: uuid.UUID) -> Optional[Patient]:
    return (
        db.query(Patient)
        .options(
            selectinload(Patient.patient_tests).joinedload(PatientTest.test),
            joinedload(Patient.doctor),
            joinedload(Patient.collector),
            selectinload(Patient.reports),
            selectinload(Patient.status_history).joinedload(PatientStatusHistory.updater),
        )
        .filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
        .first()
    )


def get_by_code(db: Session, patient_code: str) -> Optional[Patient]:
    return db.query(Patient).filter(Patient.patient_code == patient_code).first()


def _encode_patient_cursor(created_at: datetime, patient_id: uuid.UUID) -> str:
    import base64
    ts_str = created_at.isoformat() if created_at else ""
    raw = f"{ts_str}|{patient_id}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _decode_patient_cursor(cursor: str) -> Optional[Tuple[datetime, uuid.UUID]]:
    import base64
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        ts_str, pid_str = raw.split("|", 1)
        dt = datetime.fromisoformat(ts_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt, uuid.UUID(pid_str)
    except Exception:
        return None


def list_patients(
    db: Session,
    q: Optional[str] = None,
    doctor_id: Optional[uuid.UUID] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    status: Optional[str] = None,
    collected_by: Optional[uuid.UUID] = None,  # for view_scope enforcement
    page: int = 1,
    page_size: int = 20,
    cursor: Optional[str] = None,
    include_exact_total: bool = False,
) -> Tuple[List[Patient], int, Optional[str], bool, bool]:
    """
    50M-scale keyset cursor + bounded offset patient listing.
    Returns (items, total, next_cursor, has_more, total_is_estimated).
    """
    from sqlalchemy import tuple_, text
    from fastapi import HTTPException

    query = (
        db.query(Patient)
        .options(
            selectinload(Patient.patient_tests).joinedload(PatientTest.test),
            joinedload(Patient.doctor),
            joinedload(Patient.collector),
            selectinload(Patient.reports),
        )
        .filter(Patient.deleted_at.is_(None))
    )

    count_query = db.query(func.count(Patient.id)).filter(Patient.deleted_at.is_(None))
    has_filters = False

    if q:
        raw_q = q.strip().lstrip("%_").strip()[:120]
        def _esc_like(val: str) -> str:
            return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        if raw_q:
            has_filters = True
            if raw_q.upper().startswith("PAT") or raw_q.upper().startswith("TMP"):
                # SARGable prefix scan on patient_code B-tree text_pattern_ops index
                flt = Patient.patient_code.like(f"{_esc_like(raw_q.upper())}%", escape="\\")
            elif raw_q.isdigit():
                # SARGable prefix scan on mobile B-tree text_pattern_ops index
                flt = Patient.mobile.like(f"{_esc_like(raw_q)}%", escape="\\")
            else:
                # SARGable functional lower(name) prefix scan on text_pattern_ops B-tree index
                flt = func.lower(Patient.name).like(f"{_esc_like(raw_q.lower())}%", escape="\\")
            query = query.filter(flt)
            count_query = count_query.filter(flt)

    if doctor_id:
        has_filters = True
        query = query.filter(Patient.doctor_id == doctor_id)
        count_query = count_query.filter(Patient.doctor_id == doctor_id)

    if date_from:
        has_filters = True
        start_dt = datetime.combine(date_from, datetime.min.time())
        query = query.filter(Patient.created_at >= start_dt)
        count_query = count_query.filter(Patient.created_at >= start_dt)

    if date_to:
        has_filters = True
        end_dt = datetime.combine(date_to, datetime.max.time())
        query = query.filter(Patient.created_at <= end_dt)
        count_query = count_query.filter(Patient.created_at <= end_dt)

    if status:
        has_filters = True
        query = query.filter(Patient.status == status)
        count_query = count_query.filter(Patient.status == status)

    if collected_by:  # view_scope = own enforcement — server-side
        has_filters = True
        query = query.filter(Patient.collected_by == collected_by)
        count_query = count_query.filter(Patient.collected_by == collected_by)

    total_is_estimated = False
    if not has_filters and not include_exact_total:
        try:
            est = db.execute(
                text("SELECT COALESCE(reltuples::bigint, 0) FROM pg_class WHERE relname = 'patients'")
            ).scalar()
            if est is not None and int(est) > 50000:
                total = int(est)
                total_is_estimated = True
            else:
                total = int(count_query.scalar() or 0)
        except Exception:
            total = int(count_query.scalar() or 0)
    else:
        if include_exact_total:
            total = int(count_query.scalar() or 0)
        else:
            id_sub = count_query.with_entities(Patient.id).limit(1001).subquery()
            total = int(db.query(func.count()).select_from(id_sub).scalar() or 0)
            if total > 1000:
                total = 1000
                total_is_estimated = True

    ordered = query.order_by(desc(Patient.created_at), desc(Patient.id))

    if cursor:
        decoded = _decode_patient_cursor(cursor)
        if not decoded:
            raise HTTPException(status_code=400, detail="Invalid pagination cursor")
        c_ts, c_id = decoded
        ordered = ordered.filter(tuple_(Patient.created_at, Patient.id) < (c_ts, c_id))
        rows = ordered.limit(page_size + 1).all()
    else:
        if (page - 1) * page_size > 10000:
            raise HTTPException(
                status_code=400,
                detail="Deep offset pagination beyond 10,000 rows is disabled at scale; pass keyset 'cursor' instead.",
            )
        rows = ordered.offset((page - 1) * page_size).limit(page_size + 1).all()

    has_more = len(rows) > page_size
    items = rows[:page_size]
    next_cursor = None
    if has_more and items:
        last_item = items[-1]
        if last_item.created_at is not None:
            next_cursor = _encode_patient_cursor(last_item.created_at, last_item.id)

    return items, total, next_cursor, has_more, total_is_estimated


def search_by_mobile(db: Session, mobile: str, collected_by: Optional[uuid.UUID] = None) -> List[Patient]:
    query = (
        db.query(Patient)
        .options(
            selectinload(Patient.patient_tests).joinedload(PatientTest.test),
            joinedload(Patient.doctor),
            joinedload(Patient.collector),
            selectinload(Patient.reports),
        )
        .filter(Patient.mobile == mobile, Patient.deleted_at.is_(None))
    )
    if collected_by:
        query = query.filter(Patient.collected_by == collected_by)
    return (
        query
        .order_by(desc(Patient.created_at))
        .limit(5)
        .all()
    )


def update_patient(db: Session, patient_id: uuid.UUID, **kwargs) -> Optional[Patient]:
    patient = db.query(Patient).filter(Patient.id == patient_id).first()
    if not patient:
        return None
    for k, v in kwargs.items():
        setattr(patient, k, v)
    # pyrefly: ignore [bad-assignment]
    patient.updated_at = datetime.now(timezone.utc)
    db.flush()
    return patient


def delete_patient_tests(db: Session, patient_id: uuid.UUID):
    db.query(PatientTest).filter(PatientTest.patient_id == patient_id).delete()
    db.flush()


def get_today_stats(db: Session):
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    # SARGable equality on sample_date utilizes covering Index-Only Scan idx_patients_sample_date_cover (Heap Fetches: 0)
    stats = db.query(
        func.count(),
        func.sum(Patient.amount_paid),
    ).filter(
        Patient.sample_date == today,
        Patient.deleted_at.is_(None),
        Patient.status != PatientStatusEnum.cancelled,
    ).first()

    from sqlalchemy import text
    count = stats[0] or 0
    revenue = float(stats[1] or 0)

    try:
        agg_row = db.execute(
            text(
                "SELECT COALESCE(SUM(pending_count), 0), COALESCE(SUM(outstanding_due), 0.00) "
                "FROM patient_global_summary"
            )
        ).first()
        pending = int(agg_row[0] or 0) if agg_row else 0
        due = float(agg_row[1] or 0.0) if agg_row else 0.0
    except Exception:
        pending = db.query(func.count(Patient.id)).filter(
            Patient.status.in_([PatientStatusEnum.sample_collected, PatientStatusEnum.under_process]),
            Patient.deleted_at.is_(None),
        ).scalar() or 0
        due = db.query(func.sum(Patient.total_amount - Patient.discount_amount - Patient.amount_paid)).filter(
            Patient.deleted_at.is_(None),
            Patient.status != PatientStatusEnum.cancelled,
            Patient.amount_paid < (Patient.total_amount - Patient.discount_amount),
        ).scalar() or 0

    return {"revenue": revenue, "count": int(count), "pending": int(pending), "due": float(due)}


import threading as _seq_threading

_SYNCED_PG_PATIENT_SEQ_YEARS: set[int] = set()
_SEQ_INIT_LOCK = _seq_threading.Lock()


def _ensure_pg_patient_seq(db: Session, year_int: int) -> None:
    if year_int in _SYNCED_PG_PATIENT_SEQ_YEARS:
        return
    from sqlalchemy import text
    seq_name = f"patient_seq_{year_int}"
    with _SEQ_INIT_LOCK:
        if year_int in _SYNCED_PG_PATIENT_SEQ_YEARS:
            return
        db.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {seq_name} START 1"))
        row_cnt = db.execute(
            text("SELECT COALESCE(last_seq, 0) FROM yearly_patient_counters WHERE year = :yr"),
            {"yr": year_int},
        ).scalar() or 0
        if row_cnt > 0:
            db.execute(
                text(
                    f"SELECT CASE WHEN (NOT is_called AND :mv >= 1) OR (is_called AND last_value < :mv) "
                    f"THEN setval('{seq_name}', :mv, true) ELSE last_value END FROM {seq_name}"
                ),
                {"mv": int(row_cnt)},
            )
        _SYNCED_PG_PATIENT_SEQ_YEARS.add(year_int)


def generate_patient_code(db: Session, year: int) -> str:
    """
    Lock-free O(1) PostgreSQL SEQUENCE (`nextval`) for 1,000+ TPS patient registrations
    without single-row contention; safely falls back to YearlyPatientCounter on SQLite.
    """
    from sqlalchemy import text
    year_int = int(year)
    year_short = str(year_int)[-2:]
    is_pg = bool(getattr(db, "bind", None) and db.bind.dialect.name != "sqlite")

    if is_pg:
        _ensure_pg_patient_seq(db, year_int)
        seq_val = db.execute(text(f"SELECT nextval('patient_seq_{year_int}')")).scalar()
    else:
        from backend.app.models.reliability import YearlyPatientCounter
        row = db.query(YearlyPatientCounter).filter(YearlyPatientCounter.year == year_int).first()
        if row is None:
            row = YearlyPatientCounter(year=year_int, last_seq=1)
            db.add(row)
            db.flush()
            seq_val = 1
        else:
            row.last_seq = (row.last_seq or 0) + 1
            db.flush()
            seq_val = row.last_seq

    padded = str(seq_val).zfill(4)
    return f"PAT{year_short}{padded}"
