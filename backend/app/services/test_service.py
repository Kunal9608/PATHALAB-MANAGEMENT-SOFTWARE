"""Test service — catalog CRUD, price history."""
import uuid
from typing import Optional, List
from sqlalchemy.orm import Session

from backend.app.repositories import test_repo
from backend.app.services import audit_service
from backend.app.core import scale_cache


def get_all_tests(db: Session, active_only: bool = True) -> List[dict]:
    def _compute():
        tests = test_repo.get_all_tests(db, active_only)
        return [_test_to_dict(t) for t in tests]

    return scale_cache.get_or_compute(
        "tests", f"all:{int(bool(active_only))}", _compute, redis_ttl=60
    )


def _compute_tests_paginated(
    db: Optional[Session],
    active_only: bool,
    q: Optional[str],
    page: int,
    page_size: int,
    db_factory=None,
) -> dict:
    if db is not None:
        rows, total = test_repo.get_tests_paginated_with_counts(db, active_only, q, page, page_size)
    else:
        with db_factory() as lazy_db:
            rows, total = test_repo.get_tests_paginated_with_counts(lazy_db, active_only, q, page, page_size)
            items = [_test_to_dict(t, param_count=int(cnt or 0)) for t, cnt in rows]
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": (total + page_size - 1) // page_size,
            }
    return {
        "items": [_test_to_dict(t, param_count=int(cnt or 0)) for t, cnt in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


def get_tests_paginated(
    db: Optional[Session],
    active_only: bool = True,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 30,
    *,
    db_factory=None,
) -> dict:
    subkey = f"page:{int(bool(active_only))}:{page}:{page_size}:{(q or '').strip().lower()}"
    return scale_cache.get_or_compute(
        "tests",
        subkey,
        lambda: _compute_tests_paginated(db, active_only, q, page, page_size, db_factory),
        redis_ttl=60,
    )


async def aget_tests_paginated_response(
    db_factory,
    active_only: bool = True,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 30,
):
    subkey = f"page:{int(bool(active_only))}:{page}:{page_size}:{(q or '').strip().lower()}"
    return await scale_cache.aget_json_response(
        "tests",
        subkey,
        lambda: _compute_tests_paginated(None, active_only, q, page, page_size, db_factory),
        redis_ttl=60,
        cache_control="private, max-age=15",
    )


def get_test_detail_cached(db_factory, test_id: uuid.UUID) -> Optional[dict]:
    def _compute():
        with db_factory() as lazy_db:
            t = test_repo.get_test_by_id(lazy_db, test_id)
            if not t:
                return None
            return _test_to_dict(t)

    return scale_cache.get_or_compute("tests", f"id:{test_id}", _compute, redis_ttl=60)


def create_test(db: Session, name: str, price: float,
                category: Optional[str], actor_id: uuid.UUID) -> dict:
    existing = test_repo.get_test_by_name(db, name)
    if existing:
        raise ValueError(f"Test '{name}' already exists")

    test = test_repo.create_test(db, name, price, category)
    audit_service.log(db, "test.create", actor_user_id=actor_id,
                      entity_type="test", entity_id=test.id,
                      after={"name": name, "price": price})
    db.commit()
    scale_cache.invalidate_namespace("tests")
    try:
        from backend.app.core import copilot_cache
        copilot_cache.invalidate_test_sync(str(test.test_code) if test and getattr(test, 'test_code', None) else None)
    except Exception:
        pass
    return _test_to_dict(test)


def update_test(db: Session, test_id: uuid.UUID, payload, actor_id: uuid.UUID) -> dict:
    result = test_repo.update_test(db, test_id, **payload.model_dump(exclude_none=True))
    if not result:
        raise ValueError("Test not found")

    test, old_price = result
    # Log price change if price changed
    new_price = payload.price
    if new_price is not None and float(old_price) != float(new_price):
        test_repo.record_price_change(db, test_id, old_price, new_price, actor_id)
        audit_service.log(db, "test.price_change", actor_user_id=actor_id,
                          entity_type="test", entity_id=test_id,
                          before={"price": old_price}, after={"price": new_price})

    db.commit()
    scale_cache.invalidate_namespace("tests")
    try:
        from backend.app.core import copilot_cache
        copilot_cache.invalidate_test_sync(str(test.test_code) if test and getattr(test, 'test_code', None) else None)
    except Exception:
        pass
    return _test_to_dict(test)


def get_all_doctors(db: Session, include_inactive: bool = False, include_commission: bool = True) -> List[dict]:
    def _compute():
        doctors = test_repo.get_all_doctors(db, include_inactive)
        res = []
        for d in doctors:
            item = {
                "id": str(d.id),
                "name": d.name,
                "clinic_name": d.clinic_name,
                "is_active": d.is_active,
            }
            if include_commission:
                item["commission_pct"] = float(d.commission_pct)
            res.append(item)
        return res

    return scale_cache.get_or_compute(
        "doctors", f"all:{int(bool(include_inactive))}:comm={int(bool(include_commission))}", _compute, redis_ttl=60
    )


def _doctor_to_dict(d, include_commission: bool = True) -> dict:
    item = {
        "id": str(d.id),
        "name": d.name,
        "clinic_name": d.clinic_name,
        "is_active": d.is_active,
    }
    if include_commission:
        item["commission_pct"] = float(d.commission_pct)
    return item


def _compute_doctors_paginated(
    db: Optional[Session],
    include_inactive: bool,
    q: Optional[str],
    page: int,
    page_size: int,
    db_factory=None,
    include_commission: bool = True,
) -> dict:
    if db is not None:
        items, total = test_repo.get_doctors_paginated(db, include_inactive, q, page, page_size)
    else:
        with db_factory() as lazy_db:
            items, total = test_repo.get_doctors_paginated(lazy_db, include_inactive, q, page, page_size)
            serialized = [_doctor_to_dict(d, include_commission=include_commission) for d in items]
            return {
                "items": serialized,
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": (total + page_size - 1) // page_size,
            }
    return {
        "items": [_doctor_to_dict(d, include_commission=include_commission) for d in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": (total + page_size - 1) // page_size,
    }


def get_doctors_paginated(
    db: Optional[Session],
    include_inactive: bool = False,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    *,
    db_factory=None,
    include_commission: bool = True,
) -> dict:
    subkey = f"page:{int(bool(include_inactive))}:comm={int(bool(include_commission))}:{page}:{page_size}:{(q or '').strip().lower()}"
    return scale_cache.get_or_compute(
        "doctors",
        subkey,
        lambda: _compute_doctors_paginated(db, include_inactive, q, page, page_size, db_factory, include_commission=include_commission),
        redis_ttl=60,
    )


async def aget_doctors_paginated_response(
    db_factory,
    include_inactive: bool = False,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    include_commission: bool = True,
):
    subkey = f"page:{int(bool(include_inactive))}:comm={int(bool(include_commission))}:{page}:{page_size}:{(q or '').strip().lower()}"
    return await scale_cache.aget_json_response(
        "doctors",
        subkey,
        lambda: _compute_doctors_paginated(None, include_inactive, q, page, page_size, db_factory, include_commission=include_commission),
        redis_ttl=60,
        cache_control="private, max-age=15",
    )



def create_doctor(db: Session, name: str, clinic_name: Optional[str],
                  commission_pct: float, actor_id: uuid.UUID) -> dict:
    doc = test_repo.create_doctor(db, name, clinic_name, commission_pct)
    audit_service.log(db, "doctor.create", actor_user_id=actor_id,
                      entity_type="doctor", entity_id=doc.id,
                      after={"name": doc.name, "commission_pct": commission_pct})
    db.commit()
    scale_cache.invalidate_namespace("doctors")
    return {
        "id": str(doc.id),
        "name": doc.name,
        "clinic_name": doc.clinic_name,
        "commission_pct": float(doc.commission_pct),
        "is_active": doc.is_active,
    }


def update_doctor(db: Session, doctor_id: uuid.UUID, payload, actor_id: uuid.UUID) -> dict:
    doc = test_repo.get_doctor_by_id(db, doctor_id)
    if not doc:
        raise ValueError("Doctor not found")
    before = {
        "name": doc.name,
        "clinic_name": doc.clinic_name,
        "commission_pct": float(doc.commission_pct),
        "is_active": doc.is_active,
    }
    updates = payload.model_dump(exclude_none=True)
    updated = test_repo.update_doctor(db, doctor_id, **updates)
    if not updated:
        raise ValueError("Doctor not found")
    audit_service.log(db, "doctor.edit", actor_user_id=actor_id,
                      entity_type="doctor", entity_id=doctor_id,
                      before=before, after=updates)
    db.commit()
    scale_cache.invalidate_namespace("doctors")
    return {
        "id": str(updated.id),
        "name": updated.name,
        "clinic_name": updated.clinic_name,
        "commission_pct": float(updated.commission_pct),
        "is_active": updated.is_active,
    }


def _test_to_dict(test, param_count: Optional[int] = None) -> dict:
    if param_count is None:
        param_count = len(test.parameters) if getattr(test, "parameters", None) is not None else 0
    return {
        "id": str(test.id),
        "test_code": test.test_code,
        "name": test.name,
        "description": test.category or "",  # category shown as 'Description' column in UI
        "price": float(test.price),
        "category": test.category,
        "parameters_count": param_count,
        "is_active": test.is_active,
        "created_at": test.created_at.isoformat() if test.created_at else None,
    }
