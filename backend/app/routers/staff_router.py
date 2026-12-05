"""Staff & admin directory router."""
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Optional

from backend.app.core.db import get_db
from backend.app.core.limiter import limiter, require_prod_limiter_ready
from backend.app.dependencies import get_client_ip, get_current_user, require_admin
from backend.app.schemas.staff import StaffCreate, StaffUpdate
from backend.app.services import auth_service, staff_service

router = APIRouter(prefix="/staff", tags=["staff"])


class AdminOtpVerifyPayload(BaseModel):
    otp: Optional[str] = None
    otp_code: Optional[str] = None


def _mask_email(email: str) -> str:
    if "@" not in (email or ""):
        return email or ""
    local, domain = email.split("@", 1)
    if len(local) <= 2:
        masked_local = local[0] + "*" * max(1, len(local) - 1)
    else:
        masked_local = local[:2] + "*" * (len(local) - 2)
    return f"{masked_local}@{domain}"


@router.get("")
def list_staff(
    include_inactive: bool = False,
    q: Optional[str] = None,
    is_active: Optional[bool] = None,
    role: Optional[str] = Query(None, pattern="^(all|staff|admin)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    return staff_service.list_staff(
        db,
        include_inactive=include_inactive,
        q=q,
        is_active=is_active,
        role=role,
        page=page,
        page_size=page_size,
    )


@router.post("/admin-otp/request")
@limiter.limit("3/5minute")
def request_admin_create_otp(
    request: Request,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Send an authorization OTP strictly to the currently logged-in super-admin's registered email."""
    require_prod_limiter_ready()
    if not bool(getattr(admin, "can_create_admins", False)):
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to create administrator accounts.",
        )

    ip = get_client_ip(request)
    try:
        auth_service.request_otp(db, admin.email, "admin_create", ip)
    except PermissionError as e:
        msg = str(e)
        if "wait" in msg.lower() or "too many" in msg.lower():
            raise HTTPException(status_code=429, detail=msg)
        raise HTTPException(status_code=400, detail=msg)
    return {
        "message": f"OTP sent to your registered admin email ({_mask_email(admin.email)}).",
        "masked_email": _mask_email(admin.email),
    }


@router.post("/admin-otp/verify")
@limiter.limit("5/minute")
def verify_admin_create_otp(
    payload: AdminOtpVerifyPayload,
    request: Request,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Verify the current admin's OTP and issue a short-lived single-use admin creation token."""
    require_prod_limiter_ready()
    if not bool(getattr(admin, "can_create_admins", False)):
        raise HTTPException(
            status_code=403,
            detail="You do not have permission to create administrator accounts.",
        )
    otp_val = (payload.otp or payload.otp_code or "").strip()
    if not otp_val:
        raise HTTPException(status_code=400, detail="OTP code is required")

    ip = get_client_ip(request)
    ua = request.headers.get("User-Agent", "")
    result = auth_service.verify_otp_code(db, admin.email, otp_val, "admin_create", ip, ua)
    return {
        "verified": True,
        "verification_token": result.get("verification_token"),
    }


@router.post("")
def create_staff(
    payload: StaffCreate,
    background_tasks: BackgroundTasks,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    from backend.app.core.limiter import require_prod_limiter_ready
    if getattr(payload, "role", "staff") == "admin":
        require_prod_limiter_ready()
    try:
        return staff_service.create_staff(db, payload, admin.id, background_tasks)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/{staff_id}")
def get_staff(staff_id: uuid.UUID, current_user=Depends(get_current_user), db: Session = Depends(get_db)):
    from fastapi import HTTPException
    from backend.app.models.user import RoleEnum

    if current_user.role != RoleEnum.admin and current_user.id != staff_id:
        raise HTTPException(
            status_code=403,
            detail="You are not authorized to view this profile",
        )
    try:
        return staff_service.get_staff(db, staff_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.patch("/{staff_id}")
def update_staff(
    staff_id: uuid.UUID,
    payload: StaffUpdate,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    from fastapi import HTTPException
    try:
        return staff_service.update_staff(db, staff_id, payload, admin.id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        msg = str(e)
        status_code = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg)


@router.delete("/{staff_id}")
def deactivate_staff(
    staff_id: uuid.UUID,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    from fastapi import HTTPException
    try:
        return staff_service.deactivate_staff(db, staff_id, admin.id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        msg = str(e)
        status_code = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status_code, detail=msg)
