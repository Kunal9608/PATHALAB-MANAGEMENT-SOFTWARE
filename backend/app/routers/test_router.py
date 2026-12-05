"""Test catalog router."""
from fastapi import APIRouter, Depends, Query, Body, HTTPException, Request, Response
from sqlalchemy.orm import Session
from typing import Optional, Any, List, Dict
import uuid

from backend.app.core.db import get_db
from backend.app.core.scale_cache import lazy_db_session, invalidate_namespace
from backend.app.dependencies import (
    get_current_user,
    get_current_user_stateless,
    aget_current_user_stateless,
    require_admin,
)
from backend.app.schemas.test import TestCreate, TestUpdate, DoctorCreate, DoctorUpdate
from backend.app.schemas.test_parameter import TestParameterBulkSave, TestParameterResponse
from backend.app.services import test_service
from backend.app.repositories import test_repo

router = APIRouter(tags=["tests"])


# --- Tests ---
test_router = APIRouter(prefix="/tests")

@test_router.get("")
async def list_tests(
    request: Request,
    active_only: bool = True,
    q: Optional[str] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=1000),
    current_user=Depends(aget_current_user_stateless),
):
    """Paginated + searchable test catalog (non-blocking L1 byte hit, zero DB on cache hit)."""
    return await test_service.aget_tests_paginated_response(
        lambda: lazy_db_session(request),
        active_only,
        q,
        page,
        page_size,
    )


@test_router.get("/{test_id}/price-history")
def get_price_history(
    test_id: uuid.UUID,
    db: Session = Depends(get_db),
    admin=Depends(require_admin),
):
    """Return price change history for a test."""
    from backend.app.models.test_price_history import TestPriceHistory
    from backend.app.models.user import User
    from sqlalchemy.orm import joinedload
    rows = (
        db.query(TestPriceHistory)
        .options(joinedload(TestPriceHistory.changed_by_user))
        .filter(TestPriceHistory.test_id == test_id)
        .order_by(TestPriceHistory.changed_at.desc())
        .all()
    )
    return [
        {
            "changed_at": r.changed_at.isoformat() if r.changed_at else None,
            "old_price": float(r.old_price),
            "new_price": float(r.new_price),
            "changed_by_name": r.changed_by_user.name if r.changed_by_user else None,
        }
        for r in rows
    ]


@test_router.get("/{test_id}")
def get_test(
    test_id: uuid.UUID,
    request: Request,
    response: Response,
    current_user=Depends(get_current_user_stateless),
):
    response.headers["Cache-Control"] = "private, max-age=15"
    t = test_service.get_test_detail_cached(lambda: lazy_db_session(request), test_id)
    if not t:
        raise HTTPException(status_code=404, detail="Test not found")
    return t


@test_router.post("", status_code=201)
def create_test(
    payload: TestCreate,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    category = payload.category or getattr(payload, 'description', None)
    return test_service.create_test(db, payload.name, payload.price, category, admin.id)


@test_router.patch("/{test_id}")
def update_test(
    test_id: uuid.UUID,
    payload: TestUpdate,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    if payload.category is None and payload.description is not None:
        payload.category = payload.description
    return test_service.update_test(db, test_id, payload, admin.id)


@test_router.delete("/{test_id}")
def soft_delete_test(
    test_id: uuid.UUID,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Soft-delete — sets is_active=False."""
    from backend.app.schemas.test import TestUpdate
    payload = TestUpdate(is_active=False)
    return test_service.update_test(db, test_id, payload, admin.id)


@test_router.get("/{test_id}/parameters")
async def get_test_parameters(
    test_id: uuid.UUID,
    request: Request,
    current_user=Depends(aget_current_user_stateless),
):
    from backend.app.services import test_parameter_service
    return await test_parameter_service.aget_test_parameters_response(lambda: lazy_db_session(request), test_id)


@test_router.post("/{test_id}/parameters")
def save_test_parameters(
    test_id: uuid.UUID,
    payload: TestParameterBulkSave,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    from backend.app.services import test_parameter_service
    params = test_parameter_service.save_test_parameters(db, test_id, payload, admin.id)
    return [TestParameterResponse.model_validate(p) for p in params]


@test_router.post("/seed-parameters")
@test_router.post("/seed-standard-catalog")
def seed_parameters_endpoint(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin endpoint to trigger pre-population of test parameters for standard tests."""
    from backend.seed.seed_parameters import seed_test_parameters
    count = seed_test_parameters(db)
    invalidate_namespace("tests")
    return {"status": "ok", "seeded_tests_count": count, "seeded_count": count}


# --- Doctors ---
doctor_router = APIRouter(prefix="/doctors")

@doctor_router.get("")
async def list_doctors(
    request: Request,
    include_inactive: bool = Query(False),
    q: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=1000),
    current_user=Depends(aget_current_user_stateless),
):
    role_val = getattr(getattr(current_user, "role", None), "value", getattr(current_user, "role", None))
    is_admin = str(role_val or "").lower() == "admin"
    return await test_service.aget_doctors_paginated_response(
        lambda: lazy_db_session(request),
        include_inactive,
        q,
        page,
        page_size,
        include_commission=is_admin,
    )


@doctor_router.post("", status_code=201)
def create_doctor(payload: DoctorCreate, db: Session = Depends(get_db),
                  admin=Depends(require_admin)):
    return test_service.create_doctor(db, payload.name, payload.clinic_name, payload.commission_pct, admin.id)


@doctor_router.patch("/{doctor_id}")
def update_doctor(doctor_id: uuid.UUID, payload: DoctorUpdate, db: Session = Depends(get_db),
                  admin=Depends(require_admin)):
    try:
        return test_service.update_doctor(db, doctor_id, payload, admin.id)
    except ValueError as e:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=str(e))


router.include_router(test_router)
router.include_router(doctor_router)
