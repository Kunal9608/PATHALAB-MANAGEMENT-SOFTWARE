"""Auth router — cookie-only token delivery, CSRF double-submit, refresh rotation, and session revocation."""
import hmac
import os
import secrets
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel as PydanticModel
from sqlalchemy.orm import Session

from backend.app.config import settings
from backend.app.core.db import get_db
from backend.app.core.limiter import limiter, require_prod_limiter_ready
from backend.app.dependencies import get_client_ip, get_current_user
from backend.app.schemas.auth import (
    LoginRequest,
    MessageResponse,
    OtpRequestSchema,
    OtpVerifyRequest,
    PasswordResetRequest,
)
from backend.app.services import auth_service

router = APIRouter(prefix="/auth", tags=["auth"])
security_bearer = HTTPBearer(auto_error=False)
LOGIN_RATE_LIMIT = os.getenv("LOGIN_RATE_LIMIT", "60/minute")


def _set_auth_cookies(response: Response, access_token: str, refresh_token: str) -> str:
    """Set HttpOnly auth cookies and a non-HttpOnly CSRF double-submit cookie."""
    secure = settings.cookie_secure
    csrf_val = secrets.token_urlsafe(32)
    response.set_cookie(
        "access_token",
        access_token,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=settings.JWT_ACCESS_EXPIRE_MINUTES * 60,
    )
    response.set_cookie(
        "refresh_token",
        refresh_token,
        path="/",
        httponly=True,
        secure=secure,
        samesite="lax",
        max_age=settings.JWT_REFRESH_EXPIRE_HOURS * 3600,
    )
    response.set_cookie(
        "csrf_token",
        csrf_val,
        path="/",
        httponly=False,
        secure=secure,
        samesite="lax",
        max_age=settings.JWT_REFRESH_EXPIRE_HOURS * 3600,
    )
    return csrf_val


def _clear_auth_cookies(response: Response) -> None:
    secure = settings.cookie_secure
    for name, ho in (("access_token", True), ("refresh_token", True), ("csrf_token", False)):
        response.delete_cookie(name, path="/", httponly=ho, secure=secure, samesite="lax")


def _verify_cookie_csrf(request: Request) -> None:
    csrf_cookie = request.cookies.get("csrf_token") or ""
    csrf_header = request.headers.get("X-CSRF-Token") or request.headers.get("x-csrf-token") or ""
    if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


def _sanitize_auth_response(result: dict, csrf_token: Optional[str] = None) -> dict:
    """Never return raw JWT access_token or refresh_token inside JSON bodies."""
    clean = {k: v for k, v in result.items() if k not in ("access_token", "refresh_token")}
    if csrf_token:
        clean["csrf_token"] = csrf_token
    return clean


@router.post("/login")
@limiter.limit(LOGIN_RATE_LIMIT)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    require_prod_limiter_ready()
    from backend.app.services.recaptcha_service import verify_recaptcha_token

    if not verify_recaptcha_token(payload.recaptcha_token):
        raise HTTPException(status_code=400, detail="reCAPTCHA verification failed. Please try again.")

    ip = get_client_ip(request)
    ua = request.headers.get("User-Agent", "")
    result = auth_service.login(db, payload.email, payload.password, ip, ua)

    csrf_val = None
    if not result.get("requires_password_reset") and result.get("access_token"):
        csrf_val = _set_auth_cookies(response, result["access_token"], result["refresh_token"])

    return _sanitize_auth_response(result, csrf_token=csrf_val)


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_bearer),
):
    from backend.app.core.security import decode_token, hash_token
    from backend.app.dependencies import invalidate_cached_auth_session, invalidate_cached_user_sessions
    from backend.app.repositories import session_repo as srepo

    # Verify CSRF if request is authenticated via cookies without explicit Bearer header
    if not (credentials and credentials.credentials) and (
        request.cookies.get("access_token") or request.cookies.get("refresh_token")
    ):
        _verify_cookie_csrf(request)

    access_token = None
    if credentials and credentials.credentials:
        access_token = credentials.credentials
    elif request.cookies.get("access_token"):
        access_token = request.cookies.get("access_token")

    revoked_sids: list[str] = []
    revoked_uids: list[uuid.UUID] = []
    if access_token:
        try:
            payload = decode_token(access_token)
            if payload.get("type") == "access":
                user_id_str = payload.get("sub")
                sid_str = payload.get("sid")
                if user_id_str and sid_str:
                    srepo.revoke_user_session(db, uuid.UUID(sid_str), uuid.UUID(user_id_str))
                    revoked_sids.append(str(sid_str))
        except Exception:
            pass

    refresh = request.cookies.get("refresh_token")
    if refresh:
        try:
            ref_payload = decode_token(refresh)
            if ref_payload.get("type") == "refresh":
                ref_user_id_str = ref_payload.get("sub")
                if ref_user_id_str:
                    uid_obj = uuid.UUID(ref_user_id_str)
                    srepo.revoke_session_by_token_hash(db, hash_token(refresh), user_id=uid_obj)
                    if ref_payload.get("sid"):
                        revoked_sids.append(str(ref_payload["sid"]))
                    else:
                        revoked_uids.append(uid_obj)
        except Exception:
            pass

    db.commit()
    for rsid in revoked_sids:
        invalidate_cached_auth_session(rsid)
    for ruid in revoked_uids:
        invalidate_cached_user_sessions(db, ruid)
    _clear_auth_cookies(response)
    return {"message": "Logged out successfully"}


@router.post("/otp/request")
@limiter.limit("3/5minute")
def request_otp(payload: OtpRequestSchema, request: Request, db: Session = Depends(get_db)):
    require_prod_limiter_ready()
    from backend.app.services.recaptcha_service import verify_recaptcha_token

    purpose_val = getattr(payload.purpose, "value", payload.purpose)
    if purpose_val not in ("login", "password_reset"):
        raise HTTPException(
            status_code=403,
            detail="Privileged OTP purposes must be requested from their authenticated endpoints.",
        )

    if not verify_recaptcha_token(payload.recaptcha_token):
        raise HTTPException(status_code=400, detail="reCAPTCHA verification failed. Please try again.")

    ip = get_client_ip(request)
    try:
        auth_service.request_otp(db, payload.email, payload.purpose, ip)
    except PermissionError as e:
        msg = str(e)
        if "wait" in msg.lower():
            raise HTTPException(status_code=429, detail=msg)
        raise HTTPException(status_code=400, detail=msg)
    return {"message": "OTP request accepted. Please check your registered email."}


@router.post("/otp/verify")
@limiter.limit("5/minute")
def verify_otp(
    payload: OtpVerifyRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    require_prod_limiter_ready()
    otp_val = payload.otp or payload.otp_code
    if not otp_val:
        raise HTTPException(status_code=400, detail="OTP code is required")

    purpose_val = getattr(payload.purpose, "value", payload.purpose)
    if purpose_val not in ("login", "password_reset"):
        raise HTTPException(
            status_code=403,
            detail="Privileged OTP purposes must be verified from their authenticated endpoints.",
        )

    ip = get_client_ip(request)
    ua = request.headers.get("User-Agent", "")
    result = auth_service.verify_otp_code(db, payload.email, otp_val, payload.purpose, ip, ua)

    if result.get("requires_password_reset"):
        return _sanitize_auth_response(result)

    csrf_val = None
    if getattr(payload.purpose, "value", payload.purpose) == "login" and result.get("access_token"):
        csrf_val = _set_auth_cookies(response, result["access_token"], result["refresh_token"])

    return _sanitize_auth_response(result, csrf_token=csrf_val)


@router.post("/password/reset")
@limiter.limit("5/minute")
def reset_password(
    payload: PasswordResetRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    require_prod_limiter_ready()
    import jwt
    from sqlalchemy.exc import InterfaceError, OperationalError
    from backend.app.core.security import (
        create_access_token,
        create_refresh_token,
        decode_token,
        hash_token,
        validate_password_policy,
    )
    from backend.app.repositories import session_repo as srepo, user_repo
    from backend.app.services.auth_service import _parse_device_label

    if payload.confirm_password is not None and payload.new_password != payload.confirm_password:
        raise HTTPException(status_code=400, detail="Passwords do not match")

    if not validate_password_policy(payload.new_password):
        raise HTTPException(
            status_code=400,
            detail="Password must be 8–128 characters and not a common or weak password",
        )

    try:
        token_payload = decode_token(payload.reset_token)
        if token_payload.get("type") != "short" or token_payload.get("purpose") != "password_reset":
            raise ValueError("Invalid reset token type or purpose")
        user_id = token_payload.get("sub")
        if not user_id:
            raise ValueError("Invalid reset token: missing subject")
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Reset token has expired. Please log in again.")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired reset token")

    try:
        auth_service.reset_password(db, payload.reset_token, payload.new_password)
    except ValueError as e:
        msg = str(e)
        if "already been used" in msg.lower():
            raise HTTPException(status_code=409, detail=msg)
        raise HTTPException(status_code=400, detail=msg)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except (OperationalError, InterfaceError):
        raise HTTPException(status_code=503, detail="Database service temporarily unavailable. Please try again.")
    except Exception as e:
        if type(e).__name__ == "ServiceUnavailableError":
            raise HTTPException(status_code=503, detail="Authentication service temporarily unavailable")
        raise

    user = user_repo.get_by_id(db, uuid.UUID(user_id))
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    ip = get_client_ip(request)
    ua = request.headers.get("User-Agent", "")
    device_label = _parse_device_label(ua)
    sid = uuid.uuid4()
    refresh_token = create_refresh_token(str(user.id), session_id=str(sid))
    token_hash = hash_token(refresh_token)
    session = srepo.create_session(db, user.id, token_hash, device_label, ip, session_id=sid)
    access_token = create_access_token(str(user.id), user.role, session_id=str(session.id))
    db.commit()

    csrf_val = _set_auth_cookies(response, access_token, refresh_token)
    return {
        "message": "Password reset and logged in successfully",
        "csrf_token": csrf_val,
        "role": user.role,
        "user": {
            "id": str(user.id),
            "name": user.name,
            "role": user.role,
            "email": user.email,
            "staff_code": user.staff_code,
            "face_registered": bool(user.face_registered),
            "aadhar_last4": user.aadhar_last4,
        },
    }


@router.post("/refresh")
@limiter.limit("30/minute")
def refresh_token(request: Request, response: Response, db: Session = Depends(get_db)):
    require_prod_limiter_ready()
    refresh = request.cookies.get("refresh_token")
    if not refresh:
        raise HTTPException(status_code=401, detail="No refresh token")
    _verify_cookie_csrf(request)
    rotated = auth_service.refresh_access_token(db, refresh)
    if not rotated:
        _clear_auth_cookies(response)
        raise HTTPException(status_code=401, detail="Invalid or expired refresh token")
    csrf_val = _set_auth_cookies(response, rotated["access_token"], rotated["refresh_token"])
    return {"message": "Token refreshed", "csrf_token": csrf_val}


@router.get("/me")
def get_me(current_user=Depends(get_current_user)):
    return {
        "id": str(current_user.id),
        "staff_code": getattr(current_user, "staff_code", None),
        "name": current_user.name,
        "email": current_user.email,
        "mobile": getattr(current_user, "mobile", None),
        "dob": current_user.dob.isoformat() if getattr(current_user, "dob", None) else None,
        "aadhar_last4": getattr(current_user, "aadhar_last4", None),
        "role": current_user.role,
        "can_create_admins": bool(getattr(current_user, "can_create_admins", False)),
        "view_scope": current_user.view_scope,
        "face_registered": bool(current_user.face_registered),
        "is_active": current_user.is_active,
        "created_at": current_user.created_at.isoformat() if current_user.created_at else None,
    }


class ProfileUpdate(PydanticModel):
    name: Optional[str] = None
    mobile: Optional[str] = None

    @classmethod
    def _validate_non_empty(cls, v: Optional[str], max_len: int, field_name: str) -> Optional[str]:
        if v is None:
            return None
        s = v.strip()
        if not s or len(s) > max_len:
            raise ValueError(f"{field_name} must be 1 to {max_len} characters")
        return s

    from pydantic import field_validator as _fv

    @_fv("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        return cls._validate_non_empty(v, 120, "Name")

    @_fv("mobile")
    @classmethod
    def validate_mobile(cls, v: Optional[str]) -> Optional[str]:
        import re as _re
        if v is not None and not _re.match(r"^[6-9]\d{9}$", v.strip()):
            raise ValueError("Must be a valid 10-digit Indian mobile number")
        return v.strip() if v is not None else None


@router.patch("/me/profile")
def update_my_profile(
    payload: ProfileUpdate,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    from backend.app.dependencies import invalidate_cached_user_sessions
    from backend.app.repositories import user_repo

    updates = payload.model_dump(exclude_none=True)
    updated_user = current_user
    if updates:
        updated_user = user_repo.update_user(db, current_user.id, **updates) or current_user
        db.commit()
        invalidate_cached_user_sessions(db, current_user.id)
    return {
        "id": str(updated_user.id),
        "name": updated_user.name,
        "email": updated_user.email,
        "mobile": getattr(updated_user, "mobile", None),
        "role": updated_user.role,
        "view_scope": updated_user.view_scope,
    }


class AuthenticatedPasswordOtpRequest(PydanticModel):
    recaptcha_token: Optional[str] = None


@router.post("/me/password-otp/request")
@limiter.limit("3/5minute")
def request_my_password_change_otp(
    request: Request,
    payload: Optional[AuthenticatedPasswordOtpRequest] = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Authenticated endpoint for requesting an OTP to change the current user's password."""
    require_prod_limiter_ready()
    from backend.app.models.otp_request import OtpPurposeEnum
    from backend.app.services.recaptcha_service import verify_recaptcha_token

    token = payload.recaptcha_token if payload else None
    if not verify_recaptcha_token(token):
        raise HTTPException(status_code=400, detail="reCAPTCHA verification failed. Please try again.")

    ip = get_client_ip(request)
    try:
        auth_service.request_otp(db, current_user.email, OtpPurposeEnum.password_change, ip)
    except PermissionError as e:
        msg = str(e)
        if "wait" in msg.lower():
            raise HTTPException(status_code=429, detail=msg)
        raise HTTPException(status_code=400, detail=msg)
    return {"message": "OTP request accepted. Please check your registered email."}


class ChangePasswordPayload(PydanticModel):
    current_password: Optional[str] = None
    otp_code: Optional[str] = None
    new_password: str


@router.post("/me/change-password")
@limiter.limit("5/minute")
def change_my_password(
    payload: ChangePasswordPayload,
    request: Request,
    response: Response,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    require_prod_limiter_ready()
    from backend.app.core.security import hash_password, validate_password_policy, verify_password
    from backend.app.dependencies import invalidate_cached_user_sessions
    from backend.app.repositories import session_repo as srepo, user_repo

    if not payload.current_password and not payload.otp_code:
        raise ValueError("Either current password or OTP code must be provided")

    ip = get_client_ip(request)
    ua = request.headers.get("user-agent")
    if payload.current_password:
        db_user = user_repo.get_by_id(db, current_user.id)
        is_valid, _ = verify_password(payload.current_password, db_user.password_hash if db_user else "")
        if not is_valid:
            raise ValueError("Current password is incorrect")
    else:
        auth_service.verify_otp_code(db, current_user.email, payload.otp_code, "password_change", ip, ua)

    if not validate_password_policy(payload.new_password):
        raise ValueError(
            "Password must be 8–128 characters and not a common or weak password"
        )
    new_hash = hash_password(payload.new_password)
    user_repo.update_user(db, current_user.id, password_hash=new_hash, must_reset_password=False)
    srepo.revoke_all_user_sessions(db, current_user.id)
    db.commit()
    invalidate_cached_user_sessions(db, current_user.id)
    _clear_auth_cookies(response)
    return {"message": "Password changed successfully. Please sign in again."}
