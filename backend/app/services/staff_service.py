"""Staff service — manage staff & admins, ID sequences, OTP verification, edit/deactivate."""
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import or_

from backend.app.core.security import hash_password, normalize_aadhar, hash_aadhar, legacy_hash_aadhar
from backend.app.dependencies import invalidate_cached_user_sessions
from backend.app.repositories import user_repo
from backend.app.services import audit_service, auth_service, notification_service
from backend.app.models.user import RoleEnum, User


def _generate_yearly_code(db: Session, year: int, table_name: str, model_cls, prefix: str) -> str:
    """Concurrency-safe O(1) atomic counter upsert on an internal yearly counter table."""
    from sqlalchemy import text
    year_short = str(year)[-2:]
    try:
        seq_val = db.execute(
            text(
                f"INSERT INTO {table_name} (year, last_seq, updated_at) "
                "VALUES (:yr, 1, now()) "
                "ON CONFLICT (year) DO UPDATE "
                f"SET last_seq = {table_name}.last_seq + 1, updated_at = now() "
                "RETURNING last_seq"
            ),
            {"yr": int(year)},
        ).scalar()
    except Exception:
        row = db.query(model_cls).filter(model_cls.year == int(year)).first()
        if row is None:
            row = model_cls(year=int(year), last_seq=1)
            db.add(row)
            db.flush()
            seq_val = 1
        else:
            row.last_seq = (row.last_seq or 0) + 1
            db.flush()
            seq_val = row.last_seq
    padded = str(seq_val).zfill(3)
    return f"{prefix}{year_short}{padded}"


def generate_staff_code(db: Session, year: int) -> str:
    """Generate sequential yearly staff code (`STAFF{yy}{001}`)."""
    from backend.app.models.reliability import YearlyStaffCounter
    return _generate_yearly_code(db, year, "yearly_staff_counters", YearlyStaffCounter, "STAFF")


def generate_admin_code(db: Session, year: int) -> str:
    """Generate sequential yearly admin code (`ADM{yy}{001}`)."""
    from backend.app.models.reliability import YearlyAdminCounter
    return _generate_yearly_code(db, year, "yearly_admin_counters", YearlyAdminCounter, "ADM")


def _gen_temp_password() -> str:
    from backend.app.core.security import generate_temp_password
    return generate_temp_password(16)


def _resolve_email_for_conflict_check(email: str) -> str:
    if email.startswith("deactivated+"):
        parts = email.split("+", 2)
        if len(parts) == 3:
            return parts[2]
    return email


def _ensure_canonical_email_available(
    db: Session,
    email: str,
    target_role: RoleEnum,
    exclude_user_id: Optional[uuid.UUID] = None,
) -> str:
    """Enforce one active account per canonical email across both Admin and Staff."""
    from backend.app.repositories.user_repo import normalize_email

    norm_email = normalize_email(email)
    matches = user_repo.get_all_by_email(db, norm_email, exclude_user_id=exclude_user_id)
    target_role_str = target_role.value if hasattr(target_role, "value") else str(target_role)

    for u in matches:
        if bool(u.is_active) and u.deactivated_at is None:
            existing_role = u.role.value if hasattr(u.role, "value") else str(u.role)
            ident = u.staff_code or u.name
            if existing_role != target_role_str:
                raise ValueError(
                    f"An active {existing_role.title()} account ({ident}) already exists with this email. "
                    f"Please block/deactivate that {existing_role.title()} account first before registering a {target_role_str.title()} account."
                )
            raise ValueError(
                f"An active {existing_role.title()} account ({ident}) is already registered with this email."
            )

    for u in matches:
        if not u.email.startswith("deactivated+"):
            u.email = f"deactivated+{u.id.hex[:8]}+{u.email}"[:255]
    if matches:
        db.flush()

    return norm_email


def create_staff(db: Session, payload, actor_user_id: uuid.UUID, background_tasks) -> dict:
    """Add staff or admin account. Creating an admin requires `can_create_admins` + current-admin OTP token."""
    role_str = (getattr(payload, "role", "staff") or "staff").strip().lower()
    if role_str not in ("staff", "admin"):
        raise ValueError("role must be 'staff' or 'admin'")
    target_role = RoleEnum.admin if role_str == "admin" else RoleEnum.staff

    token_id = None
    token_ttl = 600
    token_owner = None
    can_create_admins_flag = False

    if target_role == RoleEnum.admin:
        actor = db.query(User).filter(User.id == actor_user_id).with_for_update().first()
        if not actor or actor.role != RoleEnum.admin or not bool(getattr(actor, "can_create_admins", False)):
            raise PermissionError("You do not have permission to create administrator accounts.")
        token_val = getattr(payload, "admin_verification_token", None) or ""
        token_id, token_ttl = auth_service.verify_short_lived_verification_token(
            token_val, "admin_create", actor_user_id
        )
        can_create_admins_flag = bool(getattr(payload, "can_create_admins", False))

    # Check duplicate canonical email across Admin + Staff (allows re-use only after blocking/deactivating)
    _ensure_canonical_email_available(db, payload.email, target_role)

    # Check duplicate mobile
    if payload.mobile:
        existing_mobile = db.query(User).filter(User.mobile == payload.mobile).first()
        if existing_mobile:
            raise ValueError("Mobile number already registered")

    # Check duplicate Aadhar using keyed HMAC with legacy fallback
    aadhar_hash = None
    aadhar_last4 = None
    if payload.aadhar:
        normalized = normalize_aadhar(payload.aadhar)
        hmac_digest = hash_aadhar(normalized)
        legacy_digest = legacy_hash_aadhar(normalized)
        existing_aadhar = db.query(User).filter(
            or_(User.aadhar_encrypted == hmac_digest, User.aadhar_encrypted == legacy_digest)
        ).first()
        if existing_aadhar:
            raise ValueError("Aadhar number already registered")
        aadhar_hash = hmac_digest
        aadhar_last4 = normalized[-4:]

    # Reserve single-use OTP verification token atomically after input validation succeeds
    if target_role == RoleEnum.admin:
        from backend.app.models.otp_request import OtpRequest, OtpPurposeEnum
        consumed_marker = db.query(OtpRequest).filter(
            OtpRequest.otp_hash == f"admin_create:{token_id}",
            OtpRequest.purpose == OtpPurposeEnum.admin_create,
            OtpRequest.used_at.isnot(None),
        ).first()
        if consumed_marker:
            raise PermissionError("OTP verification token has already been used. Please verify a fresh OTP.")
        token_owner = auth_service.acquire_single_use_token_reservation(token_id, duration_seconds=token_ttl)
        if not token_owner:
            raise PermissionError("OTP verification token has already been used. Please verify a fresh OTP.")

    try:
        temp_pw = _gen_temp_password()
        pw_hash = hash_password(temp_pw)

        current_year = datetime.now(timezone.utc).year
        staff_code = (
            generate_admin_code(db, current_year)
            if target_role == RoleEnum.admin
            else generate_staff_code(db, current_year)
        )
        effective_scope = "all" if target_role == RoleEnum.admin else (payload.view_scope or "own")

        user = user_repo.create_user(
            db,
            role=target_role,
            staff_code=staff_code,
            name=payload.name,
            email=payload.email,
            password_hash=pw_hash,
            mobile=payload.mobile,
            dob=payload.dob,
            aadhar_encrypted=aadhar_hash,
            aadhar_last4=aadhar_last4,
            view_scope=effective_scope,
            face_registered=False,
            is_active=True,
            must_reset_password=True,
            can_create_admins=can_create_admins_flag,
        )

        audit_action = "admin.create" if target_role == RoleEnum.admin else "staff.create"
        audit_service.log(
            db,
            audit_action,
            actor_user_id=actor_user_id,
            entity_type="user",
            entity_id=user.id,
            after={
                "name": user.name,
                "email": user.email,
                "staff_code": staff_code,
                "role": role_str,
                "can_create_admins": can_create_admins_flag,
            },
        )
        if target_role == RoleEnum.admin and token_id:
            from backend.app.models.otp_request import OtpRequest, OtpPurposeEnum
            db.add(OtpRequest(
                email=actor.email,
                otp_hash=f"admin_create:{token_id}",
                purpose=OtpPurposeEnum.admin_create,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=15),
                used_at=datetime.now(timezone.utc),
            ))
        db.commit()
    except Exception:
        db.rollback()
        if token_id and token_owner:
            auth_service.release_single_use_token_reservation(token_id, token_owner)
        raise

    if token_id and token_owner:
        auth_service.finalize_single_use_token_consumption(token_id, token_owner, duration_seconds=token_ttl)

    if target_role == RoleEnum.admin:
        background_tasks.add_task(
            notification_service.notify,
            "welcome_admin",
            user.email,
            {
                "name": user.name,
                "staff_code": staff_code,
                "temp_password": temp_pw,
                "can_create_admins": can_create_admins_flag,
            },
        )
    else:
        background_tasks.add_task(
            notification_service.notify,
            "welcome_staff",
            user.email,
            {"name": user.name, "staff_code": staff_code, "temp_password": temp_pw},
        )

    return _user_to_dict(user)


def update_staff(db: Session, staff_id: uuid.UUID, payload, actor_user_id: uuid.UUID) -> dict:
    staff = user_repo.get_by_id(db, staff_id)
    if not staff or staff.role not in (RoleEnum.staff, RoleEnum.admin):
        raise ValueError("Staff or admin account not found")

    actor = user_repo.get_by_id(db, actor_user_id)
    actor_can_create = bool(actor and actor.role == RoleEnum.admin and getattr(actor, "can_create_admins", False))
    target_role_str = staff.role.value if hasattr(staff.role, "value") else str(staff.role)

    before = _user_to_dict(staff)
    updates = payload.model_dump(exclude_none=True)

    # Strict role immutability: no staff->admin upgrades or admin->staff downgrades
    requested_role = updates.pop("role", None)
    if requested_role is not None and str(requested_role).strip().lower() != target_role_str:
        raise ValueError(
            "Role changes are strictly prohibited: existing staff cannot be upgraded to admin "
            "and existing admin cannot be downgraded to staff."
        )

    # Admin-creation privilege & cross-admin protection
    if staff.role == RoleEnum.staff:
        if updates.pop("can_create_admins", None) is True:
            raise ValueError("Staff accounts cannot hold admin-creation permissions.")
    else:
        if "can_create_admins" in updates:
            if not actor_can_create:
                raise PermissionError("Only admins with admin-creation authority can change this permission.")
            if staff.id == actor_user_id and updates["can_create_admins"] is False:
                raise ValueError("You cannot revoke your own admin-creation permission.")
        if bool(getattr(staff, "can_create_admins", False)) and not actor_can_create and staff.id != actor_user_id:
            raise PermissionError("You are not authorized to modify a super-admin account.")
        if staff.id != actor_user_id and not actor_can_create:
            raise PermissionError("Only admins with admin-creation authority can modify another administrator account.")
        if updates.get("is_active") is False and staff.id == actor_user_id:
            raise ValueError("You cannot deactivate your own admin account.")

    # Duplicate check for Email update (canonical across Admin + Staff)
    if "email" in updates and updates["email"]:
        updates["email"] = _ensure_canonical_email_available(
            db, updates["email"], staff.role, exclude_user_id=staff_id
        )

    # Duplicate check for Mobile update
    if "mobile" in updates and updates["mobile"]:
        existing = db.query(User).filter(User.mobile == updates["mobile"], User.id != staff_id).first()
        if existing:
            raise ValueError("Mobile number already registered by another user")

    # Duplicate check for Aadhar update
    if "aadhar" in updates:
        aadhar_val = updates.pop("aadhar")
        if aadhar_val:
            normalized = normalize_aadhar(aadhar_val)
            hmac_digest = hash_aadhar(normalized)
            legacy_digest = legacy_hash_aadhar(normalized)
            existing = db.query(User).filter(
                or_(User.aadhar_encrypted == hmac_digest, User.aadhar_encrypted == legacy_digest),
                User.id != staff_id,
            ).first()
            if existing:
                raise ValueError("Aadhar number already registered by another user")
            updates["aadhar_encrypted"] = hmac_digest
            updates["aadhar_last4"] = normalized[-4:]

    deactivating = updates.get("is_active") is False and staff.is_active
    reactivating = updates.get("is_active") is True and not staff.is_active
    if deactivating:
        updates["deactivated_at"] = datetime.now(timezone.utc)
    elif reactivating:
        effective_email = _resolve_email_for_conflict_check(updates.get("email") or staff.email)
        restored_norm = _ensure_canonical_email_available(
            db, effective_email, staff.role, exclude_user_id=staff_id
        )
        if staff.email.startswith("deactivated+") and "email" not in updates:
            updates["email"] = restored_norm
        updates["deactivated_at"] = None

    user_repo.update_user(db, staff_id, **updates)
    if deactivating:
        from backend.app.repositories import session_repo
        session_repo.revoke_all_user_sessions(db, staff_id)

    staff_dict = _user_to_dict(staff)
    audit_after = {k: v for k, v in updates.items() if k != "aadhar_encrypted"}
    if "aadhar_encrypted" in updates:
        audit_after["aadhar_updated"] = True
    audit_service.log(
        db,
        f"{target_role_str}.edit",
        actor_user_id=actor_user_id,
        entity_type="user",
        entity_id=staff_id,
        before=before,
        after=audit_after,
    )
    db.commit()
    invalidate_cached_user_sessions(db, staff_id)

    return staff_dict


def deactivate_staff(db: Session, staff_id: uuid.UUID, actor_user_id: uuid.UUID) -> dict:
    staff = user_repo.get_by_id(db, staff_id)
    if not staff or staff.role not in (RoleEnum.staff, RoleEnum.admin):
        raise ValueError("Staff or admin account not found")

    if staff.id == actor_user_id:
        raise ValueError("You cannot deactivate your own admin account.")

    actor = user_repo.get_by_id(db, actor_user_id)
    actor_can_create = bool(actor and actor.role == RoleEnum.admin and getattr(actor, "can_create_admins", False))
    if staff.role == RoleEnum.admin and not actor_can_create:
        raise PermissionError("Only admins with admin-creation authority can deactivate another administrator account.")

    user_repo.update_user(
        db,
        staff_id,
        is_active=False,
        deactivated_at=datetime.now(timezone.utc),
    )

    from backend.app.repositories import session_repo
    session_repo.revoke_all_user_sessions(db, staff_id)

    target_role_str = staff.role.value if hasattr(staff.role, "value") else str(staff.role)
    audit_service.log(
        db,
        f"{target_role_str}.deactivate",
        actor_user_id=actor_user_id,
        entity_type="user",
        entity_id=staff_id,
    )
    db.commit()
    invalidate_cached_user_sessions(db, staff_id)
    return {"message": f"{target_role_str.capitalize()} deactivated"}


def list_staff(
    db: Session,
    include_inactive: bool = False,
    q: Optional[str] = None,
    is_active: Optional[bool] = None,
    role: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
):
    items, total = user_repo.get_staff_paginated(
        db,
        include_inactive=include_inactive,
        q=q,
        is_active=is_active,
        role=role,
        page=page,
        page_size=page_size,
    )
    total_pages = (total + page_size - 1) // page_size
    return {
        "items": [_user_to_dict(u) for u in items],
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


def get_staff(db: Session, staff_id: uuid.UUID):
    staff = user_repo.get_by_id(db, staff_id)
    if not staff or staff.role not in (RoleEnum.staff, RoleEnum.admin):
        raise ValueError("Staff or admin account not found")
    return _user_to_dict(staff)


def _user_to_dict(user) -> dict:
    return {
        "id": str(user.id),
        "staff_code": user.staff_code,
        "name": user.name,
        "email": user.email,
        "mobile": user.mobile,
        "dob": user.dob.isoformat() if user.dob else None,
        "role": user.role.value if hasattr(user.role, "value") else str(user.role),
        "view_scope": user.view_scope.value if hasattr(user.view_scope, "value") else str(user.view_scope),
        "can_create_admins": bool(getattr(user, "can_create_admins", False)),
        "face_registered": user.face_registered,
        "is_active": user.is_active,
        "aadhar_last4": user.aadhar_last4,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "deactivated_at": user.deactivated_at.isoformat() if user.deactivated_at else None,
    }


def backfill_staff_codes(db: Session):
    """Backfill missing sequential STAFF and ADM codes on existing users."""
    changed = False
    current_year = datetime.now(timezone.utc).year

    staff_members = (
        db.query(User)
        .filter(User.role == RoleEnum.staff)
        .filter((User.staff_code.is_(None)) | (User.staff_code == ""))
        .order_by(User.created_at.asc(), User.id.asc())
        .all()
    )
    for member in staff_members:
        yr = member.created_at.year if getattr(member, "created_at", None) else current_year
        member.staff_code = generate_staff_code(db, yr)
        changed = True

    admin_members = (
        db.query(User)
        .filter(User.role == RoleEnum.admin)
        .filter((User.staff_code.is_(None)) | (User.staff_code == ""))
        .order_by(User.created_at.asc(), User.id.asc())
        .all()
    )
    for admin_user in admin_members:
        yr = admin_user.created_at.year if getattr(admin_user, "created_at", None) else current_year
        admin_user.staff_code = generate_admin_code(db, yr)
        changed = True

    if changed:
        db.commit()
