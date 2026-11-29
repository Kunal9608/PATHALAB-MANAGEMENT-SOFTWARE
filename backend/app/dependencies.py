"""FastAPI shared dependencies — get_current_user, require_role, idempotency."""
from fastapi import Depends, HTTPException, Request, Header
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from typing import Optional
import uuid

from backend.app.core.db import get_db
from backend.app.core.security import decode_token
from backend.app.repositories import user_repo
from backend.app.models.user import User, RoleEnum, ViewScopeEnum

security = HTTPBearer(auto_error=False)


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """Extract and verify JWT from Authorization header or access_token cookie, enforce CSRF on cookie writes, and set PG RLS GUCs."""
    import hmac as _hmac
    from backend.app.core.db import set_db_rls_context

    token = None
    used_cookie = False

    # Try Authorization header first
    if credentials and credentials.credentials:
        token = credentials.credentials

    # Fall back to httpOnly cookie
    if not token:
        token = request.cookies.get("access_token")
        if token:
            used_cookie = True

    if not token:
        raise HTTPException(status_code=401, detail="Not authenticated")

    if used_cookie and request.method.upper() in ("POST", "PUT", "PATCH", "DELETE"):
        csrf_cookie = request.cookies.get("csrf_token") or ""
        csrf_header = request.headers.get("X-CSRF-Token") or request.headers.get("x-csrf-token") or ""
        if not csrf_cookie or not csrf_header or not _hmac.compare_digest(csrf_cookie, csrf_header):
            raise HTTPException(status_code=403, detail="CSRF validation failed")

    try:
        payload = decode_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    token_type = payload.get("type")
    if token_type != "access":
        raise HTTPException(status_code=401, detail="Invalid token type: access token required")

    user_id = payload.get("sub")
    sid = payload.get("sid")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")

    if not sid:
        raise HTTPException(status_code=401, detail="Session has been terminated or is invalid")

    from backend.app.models.active_session import ActiveSession
    session = db.query(ActiveSession).filter(ActiveSession.id == uuid.UUID(sid)).first()
    if not session or session.revoked_at is not None:
        raise HTTPException(status_code=401, detail="Session has been terminated by another device login")

    user = user_repo.get_by_id(db, uuid.UUID(user_id))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User inactive or not found")

    if getattr(user, "is_locked", False):
        raise HTTPException(status_code=403, detail="Account is locked. Please contact administrator.")

    set_db_rls_context(db, user)
    return user


def get_current_user_stateless(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """
    Verify JWT, CSRF, and active session inside a short-lived DB scope that closes
    BEFORE returning `User` — required for SSE/streaming routes so DB pool connections
    are never held open across queue waits or token streaming.
    """
    from backend.app.core.db import SessionLocal

    with SessionLocal() as db:
        user = get_current_user(request=request, db=db, credentials=credentials)
        # Materialize scalar attributes before detaching from closed session
        _ = (
            user.id,
            user.role,
            user.view_scope,
            user.name,
            user.email,
            user.staff_code,
            user.created_at,
            user.is_active,
            user.is_locked,
        )
        db.expunge(user)
        return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    user_role = getattr(current_user.role, "value", current_user.role)
    if user_role != RoleEnum.admin and user_role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


def require_role(allowed_roles: list):
    def dep(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return current_user
    return dep


def get_client_ip(request: Request) -> str:
    """
    Extract real client IP safely:
    Only trust X-Forwarded-For when direct TCP peer matches TRUSTED_PROXY_CIDRS,
    and walk right-to-left skipping trusted proxy hops so spoofed headers fail.
    """
    import ipaddress
    from backend.app.config import settings

    direct_ip = request.client.host if request.client else "0.0.0.0"
    raw_cidrs = getattr(settings, "TRUSTED_PROXY_CIDRS", "127.0.0.1/32,::1/128")
    trusted_nets = []
    for c in str(raw_cidrs).split(","):
        c = c.strip()
        if c:
            try:
                trusted_nets.append(ipaddress.ip_network(c, strict=False))
            except ValueError:
                continue

    def _is_trusted(ip_str: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip_str)
            return any(addr in net for net in trusted_nets)
        except ValueError:
            return False

    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded and _is_trusted(direct_ip):
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        # Walk right-to-left to find the first untrusted client IP appended by our edge proxy
        for hop in reversed(hops):
            if not _is_trusted(hop):
                try:
                    ipaddress.ip_address(hop)
                    return hop
                except ValueError:
                    break
        if hops:
            return hops[0]

    return direct_ip


def get_idempotency_key(
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key")
) -> Optional[str]:
    """Extract Idempotency-Key header — required on mutating endpoints."""
    return idempotency_key


def check_patient_access(current_user: User, patient) -> None:
    """Enforce patient access scope: admin, full scope, or own registered patients."""
    user_role = getattr(current_user.role, "value", current_user.role)
    if user_role == RoleEnum.admin or user_role == "admin":
        return
    user_scope = getattr(current_user.view_scope, "value", current_user.view_scope)
    if user_scope == ViewScopeEnum.all or user_scope == "all":
        return
    if str(getattr(patient, "collected_by", None)) == str(current_user.id):
        return
    raise HTTPException(
        status_code=403,
        detail="You do not have permission to view or modify this patient record"
    )

