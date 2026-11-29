"""Finance service — expenses, revenue aggregation, profit/loss."""
import uuid
from datetime import date, datetime, timedelta
from typing import Optional, List
from sqlalchemy.orm import Session
from sqlalchemy import func

from backend.app.models.expense import Expense
from backend.app.models.patient import Patient
from backend.app.repositories import audit_repo
from backend.app.services import audit_service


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
    if search_query:
        search = f"%{search_query.strip()}%"
        q = q.filter(
            Expense.description.ilike(search) | Expense.paid_to.ilike(search)
        )
    total = q.count()
    items = q.order_by(Expense.expense_date.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return [_expense_to_dict(e) for e in items], total


def get_profit_loss(db: Session, date_from: date, date_to: date) -> dict:
    """FR-9.1 — Net profit/loss over a date range using single-pass Index-Only Scan."""
    start_dt = datetime.combine(date_from, datetime.min.time())
    end_dt = datetime.combine(date_to, datetime.max.time())

    pat_row = db.query(
        func.coalesce(func.sum(Patient.amount_paid), 0),
        func.coalesce(func.sum(Patient.referred_doctor_commission_amount), 0),
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
    ).one()
    revenue = pat_row[0] or 0
    commissions = pat_row[1] or 0

    expenses = db.query(func.sum(Expense.amount)).filter(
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


def get_daily_revenue(db: Session, date_from: date, date_to: date) -> dict:
    """FR-8.1 — Daily revenue series for charts (Index SARGable)."""
    start_dt = datetime.combine(date_from, datetime.min.time())
    end_dt = datetime.combine(date_to, datetime.max.time())

    rows = db.query(
        func.date(func.timezone('Asia/Kolkata', Patient.created_at)).label("day"),
        func.sum(Patient.amount_paid).label("revenue"),
        func.count(Patient.id).label("count"),
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
    ).group_by(func.date(func.timezone('Asia/Kolkata', Patient.created_at))).order_by("day").all()

    data = [{"period": str(r.day), "revenue": float(r.revenue or 0), "patient_count": r.count} for r in rows]
    return {"data": data, "total": sum(d["revenue"] for d in data)}


def get_monthly_revenue(db: Session, year: int) -> dict:
    """FR-8.1 — Monthly revenue series (Index SARGable)."""
    start_dt = datetime(year, 1, 1, 0, 0, 0)
    end_dt = datetime(year, 12, 31, 23, 59, 59)

    rows = db.query(
        func.extract("month", Patient.created_at).label("month"),
        func.sum(Patient.amount_paid).label("revenue"),
        func.count(Patient.id).label("count"),
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
    ).group_by(func.extract("month", Patient.created_at)).order_by("month").all()

    months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"]
    data = [{"period": months[int(r.month)-1], "revenue": float(r.revenue or 0), "patient_count": r.count} for r in rows]
    return {"data": data, "total": sum(d["revenue"] for d in data)}


def get_payment_split(db: Session, date_from: date, date_to: date) -> dict:
    start_dt = datetime.combine(date_from, datetime.min.time())
    end_dt = datetime.combine(date_to, datetime.max.time())

    # Single aggregation pass grouping by payment_mode instead of two separate table scans
    rows = db.query(
        Patient.payment_mode,
        func.sum(Patient.amount_paid),
        func.count(Patient.id)
    ).filter(
        Patient.created_at >= start_dt,
        Patient.created_at <= end_dt,
        Patient.deleted_at.is_(None),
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


def get_dashboard_stats(db: Session) -> dict:
    """Dashboard summary with Redis singleflight cache-aside (30s TTL) to eliminate 50M thundering herds."""
    import json
    import time
    from backend.app.core.redis_client import get_redis
    from backend.app.repositories.patient_repo import get_today_stats
    from backend.app.repositories.attendance_repo import get_today_present_user_ids
    from backend.app.repositories.user_repo import count_active_staff

    today = date.today()
    cache_key = f"akriti:finance:dashboard:{today.isoformat()}"
    lock_key = f"akriti:lock:finance:dashboard:{today.isoformat()}"
    r = get_redis()
    acquired_lock = False
    if r is not None:
        try:
            cached = r.get(cache_key)
            if cached:
                return json.loads(cached)
            acquired_lock = bool(r.set(lock_key, "1", nx=True, ex=15))
            if not acquired_lock:
                # Wait briefly for peer leader computing cold aggregates instead of launching N full scans
                for _ in range(60):
                    time.sleep(0.15)
                    cached = r.get(cache_key)
                    if cached:
                        return json.loads(cached)
        except Exception:
            pass

    try:
        today_stats = get_today_stats(db)
        month_start = today.replace(day=1)

        pl = get_profit_loss(db, month_start, today)
        present_ids = get_today_present_user_ids(db)
        total_staff = count_active_staff(db)

        result = {
            "today_revenue": today_stats["revenue"],
            "today_patients": today_stats["count"],
            "pending_reports": today_stats["pending"],
            "outstanding_due": today_stats["due"],
            "staff_present": len(present_ids),
            "staff_total": total_staff,
            "monthly_revenue": pl["total_revenue"],
            "monthly_expenses": pl["total_expenses"],
            "monthly_doctor_commissions": pl["total_doctor_commissions"],
            "monthly_profit": pl["net_profit"],
        }
        if r is not None:
            try:
                r.set(cache_key, json.dumps(result), ex=30)
            except Exception:
                pass
        return result
    finally:
        if r is not None and acquired_lock:
            try:
                r.delete(lock_key)
            except Exception:
                pass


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
