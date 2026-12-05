"""Finance router — expenses, revenue, profit/loss, dashboard."""
from fastapi import APIRouter, Depends, Query, HTTPException, Request, Response
from sqlalchemy.orm import Session
from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo

from backend.app.core.db import get_db
from backend.app.core.scale_cache import lazy_db_session
from backend.app.dependencies import (
    get_current_user,
    require_admin,
    require_admin_stateless,
    arequire_admin_stateless,
)
from backend.app.schemas.finance import ExpenseCreate
from backend.app.services import finance_service

router = APIRouter(tags=["finance"])

finance_router = APIRouter(prefix="/finance")
revenue_router = APIRouter(prefix="/revenue")
dashboard_router = APIRouter(prefix="/dashboard")


# Dashboard
@dashboard_router.get("/stats")
async def dashboard_stats(
    request: Request,
    admin=Depends(arequire_admin_stateless),
):
    return await finance_service.aget_dashboard_stats_response(lambda: lazy_db_session(request))


@finance_router.get("/dashboard")
async def finance_dashboard(
    request: Request,
    admin=Depends(arequire_admin_stateless),
):
    return await finance_service.aget_dashboard_stats_response(lambda: lazy_db_session(request))


# Revenue
@revenue_router.get("/daily")
async def daily_revenue(
    request: Request,
    date_from: Optional[date] = Query(None), date_to: Optional[date] = Query(None),
    from_date: Optional[date] = Query(None, alias="from"), to_date: Optional[date] = Query(None, alias="to"),
    admin=Depends(arequire_admin_stateless),
):
    f = date_from or from_date
    t = date_to or to_date
    if not t:
        t = date.today()
    if not f:
        f = t.replace(day=1)
    if f > t:
        raise HTTPException(status_code=400, detail="'from' date must be before or equal to 'to' date")
    return await finance_service.aget_daily_revenue_response(lambda: lazy_db_session(request), f, t)


@revenue_router.get("/monthly")
async def monthly_revenue(
    request: Request,
    year: Optional[int] = Query(default=None, ge=2000, le=2100),
    admin=Depends(arequire_admin_stateless),
):
    eff_year = year if year is not None else datetime.now(ZoneInfo("Asia/Kolkata")).year
    return await finance_service.aget_monthly_revenue_response(lambda: lazy_db_session(request), eff_year)


@revenue_router.get("/payment-split")
async def payment_split(
    request: Request,
    date_from: Optional[date] = Query(None), date_to: Optional[date] = Query(None),
    from_date: Optional[date] = Query(None, alias="from"), to_date: Optional[date] = Query(None, alias="to"),
    admin=Depends(arequire_admin_stateless),
):
    f = date_from or from_date
    t = date_to or to_date
    if not t:
        t = date.today()
    if not f:
        f = t.replace(day=1)
    if f > t:
        raise HTTPException(status_code=400, detail="'from' date must be before or equal to 'to' date")
    return await finance_service.aget_payment_split_response(lambda: lazy_db_session(request), f, t)


# Expenses
@finance_router.post("/expenses", status_code=201)
def create_expense(payload: ExpenseCreate, admin=Depends(require_admin),
                   db: Session = Depends(get_db)):
    return finance_service.create_expense(db, payload, admin.id)


@finance_router.get("/expenses")
def list_expenses(
    date_from: Optional[date] = None, date_to: Optional[date] = None,
    category: Optional[str] = None, q: Optional[str] = Query(None, max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    admin=Depends(require_admin), db: Session = Depends(get_db)
):
    items, total = finance_service.list_expenses(db, date_from, date_to, category, q, page, page_size)
    return {"items": items, "total": total}


@finance_router.get("/profit-loss")
async def profit_loss(
    request: Request,
    date_from: Optional[date] = Query(None), date_to: Optional[date] = Query(None),
    from_date: Optional[date] = Query(None, alias="from"), to_date: Optional[date] = Query(None, alias="to"),
    admin=Depends(arequire_admin_stateless),
):
    f = date_from or from_date
    t = date_to or to_date
    if not t:
        t = date.today()
    if not f:
        f = t.replace(day=1)
    if f > t:
        raise HTTPException(status_code=400, detail="'from' date must be before or equal to 'to' date")
    return await finance_service.aget_profit_loss_response(lambda: lazy_db_session(request), f, t)


router.include_router(finance_router)
router.include_router(revenue_router)
router.include_router(dashboard_router)
