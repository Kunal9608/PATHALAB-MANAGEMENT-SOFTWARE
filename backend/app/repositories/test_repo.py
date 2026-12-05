"""Test repository."""
from sqlalchemy.orm import Session
from typing import Optional, List, Tuple
import uuid

from backend.app.models.test import Test
from backend.app.models.test_price_history import TestPriceHistory
from backend.app.models.doctor import Doctor


def _test_order_by():
    """Order tests sequentially by Test ID (TEST26001, TEST26002, ...), with nulls last."""
    from sqlalchemy import func
    return (
        Test.test_code.is_(None),
        func.length(Test.test_code),
        Test.test_code.asc(),
        Test.name.asc(),
    )


def get_all_tests(db: Session, active_only: bool = True) -> List[Test]:
    q = db.query(Test)
    if active_only:
        q = q.filter(Test.is_active == True)
    return q.order_by(*_test_order_by()).all()


def _escape_like(val: str) -> str:
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_tests_filtered_query(
    db: Session,
    *,
    active_only: bool = True,
    q: Optional[str] = None,
    with_param_count: bool = False,
):
    from sqlalchemy import func, or_
    if with_param_count:
        from backend.app.models.test_parameter import TestParameter
        param_cnt_sq = (
            db.query(
                TestParameter.test_id.label("tid"),
                func.count(TestParameter.id).label("cnt"),
            )
            .group_by(TestParameter.test_id)
            .subquery()
        )
        query = db.query(Test, func.coalesce(param_cnt_sq.c.cnt, 0)).outerjoin(
            param_cnt_sq, Test.id == param_cnt_sq.c.tid
        )
    else:
        query = db.query(Test)
    if active_only:
        query = query.filter(Test.is_active == True)
    if q:
        pattern = f"%{_escape_like(q.strip())}%"
        search_filter = or_(
            Test.name.ilike(pattern, escape="\\"),
            Test.test_code.ilike(pattern, escape="\\"),
            Test.category.ilike(pattern, escape="\\"),
        )
        query = query.filter(search_filter)
    return query


def get_tests_paginated_with_counts(
    db: Session,
    active_only: bool = True,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 30,
) -> Tuple[List[Tuple[Test, int]], int]:
    """Fetch paginated tests with scalar SQL parameter counts (zero TestParameter row hydration)."""
    from sqlalchemy import or_
    count_q = db.query(Test.id)
    if active_only:
        count_q = count_q.filter(Test.is_active == True)
    if q:
        pattern = f"%{_escape_like(q.strip())}%"
        count_q = count_q.filter(
            or_(
                Test.name.ilike(pattern, escape="\\"),
                Test.test_code.ilike(pattern, escape="\\"),
                Test.category.ilike(pattern, escape="\\"),
            )
        )
    total = count_q.count()
    items = (
        _build_tests_filtered_query(db, active_only=active_only, q=q, with_param_count=True)
        .order_by(*_test_order_by())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    return items, total


def get_tests_paginated(
    db: Session,
    active_only: bool = True,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 30,
) -> Tuple[List[Test], int]:
    rows, total = get_tests_paginated_with_counts(db, active_only, q, page, page_size)
    return [t for t, _cnt in rows], total


def get_test_by_id(db: Session, test_id: uuid.UUID) -> Optional[Test]:
    return db.query(Test).filter(Test.id == test_id).first()


def get_test_by_name(db: Session, name: str) -> Optional[Test]:
    esc_name = (name or "").strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return db.query(Test).filter(Test.name.ilike(esc_name, escape="\\")).first()


def generate_test_code(db: Session, year: int) -> str:
    from sqlalchemy import text
    seq_name = f"test_seq_{year}"
    db.execute(text(f"CREATE SEQUENCE IF NOT EXISTS {seq_name} START 1"))
    result = db.execute(text(f"SELECT nextval('{seq_name}')"))
    seq_val = result.scalar()
    year_short = str(year)[-2:]
    padded = str(seq_val).zfill(3)
    return f"TEST{year_short}{padded}"


def backfill_test_codes(db: Session):
    from datetime import datetime
    tests = db.query(Test).filter((Test.test_code.is_(None)) | (Test.test_code == "")).all()
    if not tests:
        return
    current_year = datetime.now().year
    for test in tests:
        test.test_code = generate_test_code(db, current_year)
    db.commit()


def create_test(db: Session, name: str, price: float, category: Optional[str] = None) -> Test:
    from datetime import datetime
    current_year = datetime.now().year
    code = generate_test_code(db, current_year)
    test = Test(name=name.strip(), price=price, category=category, test_code=code)
    db.add(test)
    db.flush()
    return test


def update_test(db: Session, test_id: uuid.UUID, **kwargs) -> Optional[Tuple[Test, float]]:
    test = get_test_by_id(db, test_id)
    if not test:
        return None
    old_price = float(test.price)
    for k, v in kwargs.items():
        setattr(test, k, v)
    db.flush()
    return test, old_price


def record_price_change(db: Session, test_id: uuid.UUID, old_price: float,
                        new_price: float, changed_by: uuid.UUID):
    history = TestPriceHistory(
        test_id=test_id, old_price=old_price,
        new_price=new_price, changed_by=changed_by
    )
    db.add(history)
    db.flush()


def get_current_prices(db: Session, test_ids: List[uuid.UUID], active_only: bool = True) -> dict:
    """Returns {test_id: price} for quick total computation."""
    q = db.query(Test).filter(Test.id.in_(test_ids))
    if active_only:
        q = q.filter(Test.is_active == True)
    tests = q.all()
    return {str(t.id): float(t.price) for t in tests}


# Doctor CRUD
def get_all_doctors(db: Session, include_inactive: bool = False) -> List[Doctor]:
    q = db.query(Doctor)
    if not include_inactive:
        q = q.filter(Doctor.is_active == True)
    return q.order_by(Doctor.name).all()


def get_doctors_paginated(
    db: Session,
    include_inactive: bool = False,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
) -> Tuple[List[Doctor], int]:
    query = db.query(Doctor)
    if not include_inactive:
        query = query.filter(Doctor.is_active == True)
    if q:
        search = f"%{_escape_like(q.strip())}%"
        query = query.filter(
            Doctor.name.ilike(search, escape="\\") | Doctor.clinic_name.ilike(search, escape="\\")
        )
    total = query.count()
    items = query.order_by(Doctor.name).offset((page - 1) * page_size).limit(page_size).all()
    return items, total



def get_doctor_by_id(db: Session, doctor_id: uuid.UUID) -> Optional[Doctor]:
    return db.query(Doctor).filter(Doctor.id == doctor_id).first()


def create_doctor(db: Session, name: str, clinic_name: Optional[str] = None, commission_pct: float = 0.0) -> Doctor:
    doc = Doctor(name=name.strip(), clinic_name=clinic_name, commission_pct=commission_pct)
    db.add(doc)
    db.flush()
    return doc


def update_doctor(db: Session, doctor_id: uuid.UUID, **updates) -> Optional[Doctor]:
    doc = get_doctor_by_id(db, doctor_id)
    if not doc:
        return None
    for k, v in updates.items():
        if v is not None:
            setattr(doc, k, v)
    db.flush()
    return doc
