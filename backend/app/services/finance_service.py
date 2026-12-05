"""Finance service — expenses, revenue aggregation, profit/loss."""
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, List
from zoneinfo import ZoneInfo
from sqlalchemy.orm import Session
from sqlalchemy import func

from backend.app.models.expense import Expense
from backend.app.models.patient import Patient, PatientStatusEnum
from backend.app.repositories import audit_repo
from backend.app.services import audit_service
from backend.app.core import scale_cache

IST = ZoneInfo("Asia/Kolkata")


def _ist_range_utc(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    start_dt = datetime.combine(date_from, time.min).replace(tzinfo=IST).astimezone(timezone.utc)
    end_dt = datetime.combine(date_to, time.max).replace(tzinfo=IST).astimezone(timezone.utc)
    return start_dt, end_dt


def create_expense(db: Session, payload, actor_id: uuid.UUID) -> dict:
    expense = Expense(
        category=payload.category,
        description=payload.description,
        amount=payload.amount,
        paid_to=payload.paid_to,
        payment_mode=payload.payment_mode,
        expense_date=payload.expense_date,
        recorded_by=actor_id,
    )
    db.add(expense)
    db.flush()
    audit_service.log(db, "expense.create", actor_user_id=actor_id,
                      entity_type="expense", entity_id=expense.id,
                      after={"amount": payload.amount, "category": payload.category})
    db.commit()
    scale_cache.invalidate_namespace("finance")
    return _expense_to_dict(expense)


def list_expenses(db: Session, date_from: Optional[date] = None,
                  date_to: Optional[date] = None, category: Optional[str] = None,
                  search_query: Optional[str] = None,
                  page: int = 1, page_size: int = 50):
    q = db.query(Expense)
    if date_from:
        q = q.filter(Expense.expense_date >= date_from)
    if date_to:
        q = q.filter(Expense.expense_date <= date_to)
    if category:
        q = q.filter(Expense.category == category)
    if search_query and search_query.strip():
        esc_q = search_query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        search = f"%{esc_q}%"
        q = q.filter(
            Expense.description.ilike(search, escape="\\") | Expense.paid_to.ilike(search, escape="\\")
        )
    total = q.count()
    items = q.order_by(Expense.expense_date.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return [_expense_to_dict(e) for e in items], total


def _run_with_db(db: Optional[Session], db_factory, fn):
    if db is not None:
        return fn(db)
    with db_factory() as lazy_db:
        return fn(lazy_db)


def _compute_profit_loss_raw(session: Session, date_from: date, date_to: date) -> dict:
    start_dt, end_dt = _ist_range_utc(date_from, date_to)

    pat_row = session.query(
        func.coalesce(func.sum(Patient.amount_paid), 0),
        func.coalesce(func.sum(Patient.referred_doctor_commission_amount), 0),
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
        Patient.status != PatientStatusEnum.cancelled,
    ).one()
    revenue = pat_row[0] or 0
    commissions = pat_row[1] or 0

    expenses = session.query(func.sum(Expense.amount)).filter(
        Expense.expense_date >= date_from,
        Expense.expense_date <= date_to,
    ).scalar() or 0

    from decimal import Decimal, ROUND_HALF_UP
    rev_d = Decimal(str(revenue or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    exp_d = Decimal(str(expenses or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    comm_d = Decimal(str(commissions or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    net_d = (rev_d - exp_d - comm_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    return {
        "from_date": str(date_from),
        "to_date": str(date_to),
        "total_revenue": float(rev_d),
        "total_expenses": float(exp_d),
        "total_doctor_commissions": float(comm_d),
        "net_profit": float(net_d),
    }


def get_profit_loss(db: Optional[Session], date_from: date, date_to: date, *, db_factory=None) -> dict:
    """FR-9.1 — Net profit/loss over a date range using single-pass Index-Only Scan + scale_cache."""
    return scale_cache.get_or_compute(
        "finance",
        f"pl:{date_from}:{date_to}",
        lambda: _run_with_db(db, db_factory, lambda s: _compute_profit_loss_raw(s, date_from, date_to)),
        redis_ttl=15,
        distributed_singleflight=True,
    )


def _compute_daily_revenue_raw(session: Session, date_from: date, date_to: date) -> dict:
    start_dt, end_dt = _ist_range_utc(date_from, date_to)

    rows = session.query(
        func.date(func.timezone('Asia/Kolkata', Patient.created_at)).label("day"),
        func.sum(Patient.amount_paid).label("revenue"),
        func.count(Patient.id).label("count"),
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
        Patient.status != PatientStatusEnum.cancelled,
    ).group_by(func.date(func.timezone('Asia/Kolkata', Patient.created_at))).order_by("day").all()

    data = [{"period": str(r.day), "revenue": float(r.revenue or 0), "patient_count": r.count} for r in rows]
    return {"data": data, "total": sum(d["revenue"] for d in data)}


def get_daily_revenue(db: Optional[Session], date_from: date, date_to: date, *, db_factory=None) -> dict:
    """FR-8.1 — Daily revenue series for charts (Index SARGable + scale_cache)."""
    return scale_cache.get_or_compute(
        "finance",
        f"daily:{date_from}:{date_to}",
        lambda: _run_with_db(db, db_factory, lambda s: _compute_daily_revenue_raw(s, date_from, date_to)),
        redis_ttl=15,
        distributed_singleflight=True,
    )


def _compute_monthly_revenue_raw(session: Session, year: int) -> dict:
    start_dt, end_dt = _ist_range_utc(date(year, 1, 1), date(year, 12, 31))

    rows = session.query(
        func.extract("month", func.timezone('Asia/Kolkata', Patient.created_at)).label("month"),
        func.sum(Patient.amount_paid).label("revenue"),
        func.count(Patient.id).label("count"),
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
        Patient.status != PatientStatusEnum.cancelled,
    ).group_by(func.extract("month", func.timezone('Asia/Kolkata', Patient.created_at))).order_by("month").all()

    months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    data = [{"period": months[int(r.month)-1], "revenue": float(r.revenue or 0), "patient_count": r.count} for r in rows]
    return {"data": data, "total": sum(d["revenue"] for d in data)}


def get_monthly_revenue(db: Optional[Session], year: int, *, db_factory=None) -> dict:
    """FR-8.1 — Monthly revenue series (Index SARGable + scale_cache)."""
    return scale_cache.get_or_compute(
        "finance",
        f"monthly:{year}",
        lambda: _run_with_db(db, db_factory, lambda s: _compute_monthly_revenue_raw(s, year)),
        redis_ttl=30,
        distributed_singleflight=True,
    )


def _compute_payment_split_raw(session: Session, date_from: date, date_to: date) -> dict:
    start_dt, end_dt = _ist_range_utc(date_from, date_to)

    rows = session.query(
        Patient.payment_mode,
        func.sum(Patient.amount_paid),
        func.count(Patient.id)
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
        Patient.status != PatientStatusEnum.cancelled,
        Patient.payment_mode.in_(["cash", "qr"])
    ).group_by(Patient.payment_mode).all()

    split_map = {row[0]: (float(row[1] or 0), row[2] or 0) for row in rows if row[0]}
    cash_amt, cash_cnt = split_map.get("cash", (0.0, 0))
    qr_amt, qr_cnt = split_map.get("qr", (0.0, 0))

    return {
        "cash_amount": cash_amt,
        "cash_count": cash_cnt,
        "qr_amount": qr_amt,
        "qr_count": qr_cnt,
    }


def get_payment_split(db: Optional[Session], date_from: date, date_to: date, *, db_factory=None) -> dict:
    return scale_cache.get_or_compute(
        "finance",
        f"split:{date_from}:{date_to}",
        lambda: _run_with_db(db, db_factory, lambda s: _compute_payment_split_raw(s, date_from, date_to)),
        redis_ttl=15,
        distributed_singleflight=True,
    )


def _compute_dashboard_stats_raw(session: Session) -> dict:
    from backend.app.repositories.patient_repo import get_today_stats
    from backend.app.repositories.user_repo import count_active_staff

    today = datetime.now(IST).date()
    today_stats = get_today_stats(session)
    month_start = today.replace(day=1)
    pl = get_profit_loss(session, month_start, today)
    total_staff = count_active_staff(session)
    return {
        "today_revenue": today_stats["revenue"],
        "today_patients": today_stats["count"],
        "pending_reports": today_stats["pending"],
        "outstanding_due": today_stats["due"],
        "staff_present": 0,
        "staff_total": total_staff,
        "monthly_revenue": pl["total_revenue"],
        "monthly_expenses": pl["total_expenses"],
        "monthly_doctor_commissions": pl["total_doctor_commissions"],
        "monthly_profit": pl["net_profit"],
    }


def get_dashboard_stats(db: Optional[Session] = None, *, db_factory=None) -> dict:
    """Dashboard summary with two-tier L1+Redis singleflight cache-aside (30s Redis / 2s L1)."""
    today = datetime.now(IST).date()
    return scale_cache.get_or_compute(
        "finance",
        f"dashboard:{today.isoformat()}",
        lambda: _run_with_db(db, db_factory, _compute_dashboard_stats_raw),
        redis_ttl=30,
        distributed_singleflight=True,
    )


async def aget_profit_loss_response(db_factory, date_from: date, date_to: date):
    return await scale_cache.aget_json_response(
        "finance",
        f"pl:{date_from}:{date_to}",
        lambda: _run_with_db(None, db_factory, lambda s: _compute_profit_loss_raw(s, date_from, date_to)),
        redis_ttl=15,
        cache_control="private, max-age=10",
        distributed_singleflight=True,
    )


async def aget_daily_revenue_response(db_factory, date_from: date, date_to: date):
    return await scale_cache.aget_json_response(
        "finance",
        f"daily:{date_from}:{date_to}",
        lambda: _run_with_db(None, db_factory, lambda s: _compute_daily_revenue_raw(s, date_from, date_to)),
        redis_ttl=15,
        cache_control="private, max-age=10",
        distributed_singleflight=True,
    )


async def aget_monthly_revenue_response(db_factory, year: int):
    return await scale_cache.aget_json_response(
        "finance",
        f"monthly:{year}",
        lambda: _run_with_db(None, db_factory, lambda s: _compute_monthly_revenue_raw(s, year)),
        redis_ttl=30,
        cache_control="private, max-age=15",
        distributed_singleflight=True,
    )


async def aget_payment_split_response(db_factory, date_from: date, date_to: date):
    return await scale_cache.aget_json_response(
        "finance",
        f"split:{date_from}:{date_to}",
        lambda: _run_with_db(None, db_factory, lambda s: _compute_payment_split_raw(s, date_from, date_to)),
        redis_ttl=15,
        cache_control="private, max-age=10",
        distributed_singleflight=True,
    )


async def aget_dashboard_stats_response(db_factory):
    today = date.today()
    return await scale_cache.aget_json_response(
        "finance",
        f"dashboard:{today.isoformat()}",
        lambda: _run_with_db(None, db_factory, _compute_dashboard_stats_raw),
        redis_ttl=30,
        cache_control="private, max-age=10",
        distributed_singleflight=True,
    )


def _expense_to_dict(e) -> dict:
    return {
        "id": str(e.id),
        "category": e.category,
        "description": e.description,
        "amount": float(e.amount),
        "paid_to": e.paid_to,
        "payment_mode": e.payment_mode,
        "expense_date": str(e.expense_date),
        "created_at": e.created_at.isoformat() if e.created_at else None,
        "recorded_by_name": e.recorder.name if hasattr(e, "recorder") and e.recorder else None,
    }
