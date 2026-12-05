"""User repository — all DB queries for the users table."""
from sqlalchemy import case, func
from sqlalchemy.orm import Session
from typing import Optional, List
import uuid

from backend.app.models.user import User, RoleEnum

_GMAIL_DOMAINS = ("gmail.com", "googlemail.com")


def normalize_email(email: str) -> str:
    email = (email or "").lower().strip()
    if "@" in email:
        local, domain = email.rsplit("@", 1)
        if domain in _GMAIL_DOMAINS:
            local = local.replace(".", "")
        return f"{local}@{domain}"
    return email


def _canonical_email_sql():
    domain_expr = func.lower(func.split_part(User.email, "@", 2))
    local_expr = func.lower(func.split_part(User.email, "@", 1))
    return case(
        (
            domain_expr.in_(_GMAIL_DOMAINS),
            func.concat(func.replace(local_expr, ".", ""), "@", domain_expr),
        ),
        else_=func.lower(func.trim(User.email)),
    )


def get_by_email(db: Session, email: str) -> Optional[User]:
    norm = normalize_email(email)
    return (
        db.query(User)
        .filter(_canonical_email_sql() == norm)
        .order_by(User.is_active.desc(), User.created_at.desc())
        .first()
    )


def get_all_by_email(
    db: Session,
    email: str,
    exclude_user_id: Optional[uuid.UUID] = None,
) -> List[User]:
    norm = normalize_email(email)
    q = db.query(User).filter(_canonical_email_sql() == norm)
    if exclude_user_id is not None:
        q = q.filter(User.id != exclude_user_id)
    return q.order_by(User.is_active.desc(), User.created_at.desc()).all()


def get_by_id(db: Session, user_id: uuid.UUID) -> Optional[User]:
    return db.query(User).filter(User.id == user_id).first()


def get_all_staff(db: Session, include_inactive: bool = False) -> List[User]:
    q = db.query(User).filter(User.role == RoleEnum.staff)
    if not include_inactive:
        q = q.filter(User.deactivated_at.is_(None))
    return q.order_by(User.created_at.desc()).all()


def get_staff_paginated(
    db: Session,
    include_inactive: bool = False,
    q: Optional[str] = None,
    is_active: Optional[bool] = None,
    role: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
):
    """Paginated + searchable staff and admin directory list."""
    role_filter = (role or "").strip().lower()
    if role_filter == "staff":
        query = db.query(User).filter(User.role == RoleEnum.staff)
    elif role_filter == "admin":
        query = db.query(User).filter(User.role == RoleEnum.admin)
    else:
        query = db.query(User).filter(User.role.in_([RoleEnum.staff, RoleEnum.admin]))

    if not include_inactive:
        query = query.filter(User.deactivated_at.is_(None))
    if is_active is not None:
        query = query.filter(User.is_active == is_active)
    if q:
        search = f"%{q.strip()}%"
        query = query.filter(
            User.name.ilike(search) | User.email.ilike(search) | User.staff_code.ilike(search)
        )
    count_q = query.limit(1000).subquery()
    total = db.query(count_q).count()
    items = query.order_by(User.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return items, total


def create_user(db: Session, **kwargs) -> User:
    # Normalize email
    if "email" in kwargs:
        kwargs["email"] = normalize_email(kwargs["email"])
    user = User(**kwargs)
    db.add(user)
    db.flush()  # get ID without committing
    return user


def update_user(db: Session, user_id: uuid.UUID, **kwargs) -> Optional[User]:
    user = get_by_id(db, user_id)
    if not user:
        return None
    for k, v in kwargs.items():
        setattr(user, k, v)
    db.flush()
    return user


def count_active_staff(db: Session) -> int:
    return db.query(User.id).filter(
        User.role == RoleEnum.staff,
        User.is_active == True,
        User.deactivated_at.is_(None)
    ).count()
