"""FastAPI shared dependencies — get_current_user, require_role, idempotency."""
import hmac as _hmac
import json as _json
import logging as _logging
import threading as _threading
import time as _time
from datetime import datetime, timezone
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
_dep_logger = _logging.getLogger("akriti.auth_dep")
_LOCAL_AUTH_CACHE: dict[str, tuple[float, dict]] = {}
_LOCAL_AUTH_CACHE_LOCK = _threading.Lock()


def _auth_cache_key(sid: str) -> str:
    return f"auth:sess:{sid}"


def _build_detached_user(data: dict) -> User:
    role_raw = data.get("role")
    scope_raw = data.get("view_scope")
    created_raw = data.get("created_at")
    dob_raw = data.get("dob")
    created_dt = datetime.fromisoformat(created_raw) if created_raw else datetime.now(timezone.utc)
    dob_dt = None
    if dob_raw:
        try:
            dob_dt = datetime.fromisoformat(dob_raw).date()
        except Exception:
            dob_dt = None
    return User(
        id=uuid.UUID(str(data["id"])),
        role=RoleEnum(role_raw) if role_raw in ("admin", "staff") else role_raw,
        view_scope=ViewScopeEnum(scope_raw) if scope_raw in ("own", "all") else scope_raw,
        name=data.get("name") or "",
        email=data.get("email") or "",
        mobile=data.get("mobile"),
        dob=dob_dt,
        aadhar_last4=data.get("aadhar_last4"),
        face_registered=bool(data.get("face_registered", False)),
        staff_code=data.get("staff_code") or "",
        branch_id=uuid.UUID(str(data["branch_id"])) if data.get("branch_id") else None,
        is_active=True,
        is_locked=False,
        can_create_admins=bool(data.get("can_create_admins", False)),
        created_at=created_dt,
    )


def invalidate_cached_auth_session(sid: Optional[object] = None) -> None:
    """Immediately evict a revoked/logged-out session from shared Redis + local auth caches."""
    if not sid:
        return
    sid_str = str(sid)
    with _LOCAL_AUTH_CACHE_LOCK:
        _LOCAL_AUTH_CACHE.pop(sid_str, None)
    try:
        from backend.app.core.redis_client import get_redis
        r = get_redis()
        if r is not None:
            r.delete(_auth_cache_key(sid_str))
    except Exception:
        pass


def invalidate_cached_user_sessions(db: Session, user_id: uuid.UUID) -> None:
    """Evict all cached session entries belonging to `user_id`."""
    uid_str = str(user_id)
    with _LOCAL_AUTH_CACHE_LOCK:
        for k in [k for k, (_, d) in _LOCAL_AUTH_CACHE.items() if str(d.get("id") or "") == uid_str]:
            _LOCAL_AUTH_CACHE.pop(k, None)
    try:
        from backend.app.core.redis_client import get_redis
        from backend.app.models.active_session import ActiveSession
        r = get_redis()
        if r is None:
            return
        rows = db.query(ActiveSession.id).filter(ActiveSession.user_id == user_id).all()
        keys = [_auth_cache_key(str(row[0])) for row in rows if row and row[0]]
        if keys:
            r.delete(*keys)
    except Exception:
        pass


def _load_user_from_local_only(sid: str, expected_uid: str) -> Optional[User]:
    now_mono = _time.monotonic()
    with _LOCAL_AUTH_CACHE_LOCK:
        entry = _LOCAL_AUTH_CACHE.get(sid)
        if entry is not None:
            exp, data = entry
            if now_mono < exp and str(data.get("id") or "") == expected_uid and data.get("is_active") and not data.get("is_locked"):
                return _build_detached_user(data)
            _LOCAL_AUTH_CACHE.pop(sid, None)
    return None


def _store_user_local_micro(sid: str, payload: dict, ttl_seconds: float) -> None:
    if ttl_seconds <= 0:
        return
    now_mono = _time.monotonic()
    with _LOCAL_AUTH_CACHE_LOCK:
        if len(_LOCAL_AUTH_CACHE) >= 4096:
            expired = [k for k, (exp, _) in _LOCAL_AUTH_CACHE.items() if now_mono >= exp]
            for k in expired:
                _LOCAL_AUTH_CACHE.pop(k, None)
            while len(_LOCAL_AUTH_CACHE) >= 4096:
                try:
                    _LOCAL_AUTH_CACHE.pop(next(iter(_LOCAL_AUTH_CACHE)))
                except StopIteration:
                    break
        _LOCAL_AUTH_CACHE[sid] = (now_mono + ttl_seconds, payload)


def _load_user_from_redis(sid: str, expected_uid: str) -> Optional[User]:
    # Tier 1: Sub-second L1 micro-cache (cleared immediately on local logout/revoke)
    local_user = _load_user_from_local_only(sid, expected_uid)
    if local_user is not None:
        return local_user

    # Tier 2: Shared Redis session cache
    try:
        from backend.app.core.redis_client import get_redis
        r = get_redis()
        if r is not None:
            raw = r.get(_auth_cache_key(sid))
            if not raw:
                return None
            data = _json.loads(raw)
            if str(data.get("id") or "") != expected_uid or not data.get("is_active") or data.get("is_locked"):
                return None
            _store_user_local_micro(sid, data, 0.75)
            return _build_detached_user(data)
    except Exception:
        pass
    return None


def _store_user_in_redis(sid: str, user: User) -> None:
    try:
        from backend.app.config import settings
        from backend.app.core.redis_client import get_redis
        ttl = int(getattr(settings, "AUTH_SESSION_CACHE_TTL_SECONDS", 15) or 0)
        if ttl <= 0:
            return
        role_val = getattr(getattr(user, "role", None), "value", getattr(user, "role", "")) or ""
        scope_val = getattr(getattr(user, "view_scope", None), "value", getattr(user, "view_scope", "own")) or "own"
        payload = {
            "id": str(user.id),
            "role": str(role_val),
            "view_scope": str(scope_val),
            "name": user.name or "",
            "email": user.email or "",
            "mobile": getattr(user, "mobile", None),
            "dob": user.dob.isoformat() if getattr(user, "dob", None) else None,
            "aadhar_last4": getattr(user, "aadhar_last4", None),
            "face_registered": bool(getattr(user, "face_registered", False)),
            "staff_code": getattr(user, "staff_code", "") or "",
            "branch_id": str(getattr(user, "branch_id")) if getattr(user, "branch_id", None) else None,
            "is_active": bool(user.is_active),
            "is_locked": bool(getattr(user, "is_locked", False)),
            "can_create_admins": bool(getattr(user, "can_create_admins", False)),
            "created_at": user.created_at.isoformat() if getattr(user, "created_at", None) else None,
        }
        r = get_redis()
        if r is not None:
            r.setex(_auth_cache_key(sid), ttl, _json.dumps(payload))
            _store_user_local_micro(sid, payload, min(0.75, float(ttl)))
            return
        # Short local fallback cache (2s) when Redis isn't available
        _store_user_local_micro(sid, payload, min(2.0, float(ttl)))
    except Exception:
        pass


def _extract_verified_claims(request: Request, credentials: Optional[HTTPAuthorizationCredentials]) -> tuple[str, str]:
    token = None
    used_cookie = False

    if credentials and credentials.credentials:
        token = credentials.credentials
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

    if payload.get("type") != "access":
        raise HTTPException(status_code=401, detail="Invalid token type: access token required")

    user_id = payload.get("sub")
    sid = payload.get("sid")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")
    if not sid:
        raise HTTPException(status_code=401, detail="Session has been terminated or is invalid")
    return str(user_id), str(sid)


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """Extract and verify JWT, enforce CSRF on cookie writes, use Redis session micro-cache, and set PG RLS GUCs."""
    from backend.app.core.db import set_db_rls_context

    user_id, sid = _extract_verified_claims(request, credentials)
    cached_user = _load_user_from_redis(sid, user_id)
    if cached_user is not None:
        set_db_rls_context(db, cached_user)
        return cached_user

    from backend.app.models.active_session import ActiveSession
    session = db.query(ActiveSession).filter(ActiveSession.id == uuid.UUID(sid)).first()
    if not session or session.revoked_at is not None:
        raise HTTPException(status_code=401, detail="Session has been terminated by another device login")

    user = user_repo.get_by_id(db, uuid.UUID(user_id))
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User inactive or not found")

    if getattr(user, "is_locked", False):
        raise HTTPException(status_code=403, detail="Account is locked. Please contact administrator.")

    _store_user_in_redis(sid, user)
    set_db_rls_context(db, user)
    return user


def get_current_user_stateless(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """
    Verify JWT, CSRF, and active session WITHOUT holding any DB pool connection open.
    Hits Redis/local session micro-cache first (~0.5ms, zero SQL); honors dependency_overrides for tests.
    """
    from backend.app.core.db import SessionLocal

    override = getattr(getattr(request, "app", None), "dependency_overrides", {}).get(get_current_user)
    if override is not None:
        return override()

    user_id, sid = _extract_verified_claims(request, credentials)
    cached_user = _load_user_from_redis(sid, user_id)
    if cached_user is not None:
        return cached_user

    with SessionLocal() as db:
        from backend.app.models.active_session import ActiveSession
        session = db.query(ActiveSession).filter(ActiveSession.id == uuid.UUID(sid)).first()
        if not session or session.revoked_at is not None:
            raise HTTPException(status_code=401, detail="Session has been terminated by another device login")

        user = user_repo.get_by_id(db, uuid.UUID(user_id))
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="User inactive or not found")
        if getattr(user, "is_locked", False):
            raise HTTPException(status_code=403, detail="Account is locked. Please contact administrator.")

        _store_user_in_redis(sid, user)
        _ = (
            user.id,
            user.role,
            user.view_scope,
            user.name,
            user.email,
            user.staff_code,
            getattr(user, "branch_id", None),
            user.created_at,
            user.is_active,
            user.is_locked,
        )
        db.expunge(user)
        return user


def require_admin_stateless(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """Admin role guard without keeping a SQLAlchemy session pinned across the request."""
    override = getattr(getattr(request, "app", None), "dependency_overrides", {}).get(require_admin)
    if override is not None:
        return override()
    current_user = get_current_user_stateless(request=request, credentials=credentials)
    user_role = getattr(current_user.role, "value", current_user.role)
    if user_role != RoleEnum.admin and user_role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


def _resolve_stateless_miss(sid: str, user_id: str) -> User:
    from backend.app.core.db import SessionLocal
    from backend.app.models.active_session import ActiveSession

    cached_user = _load_user_from_redis(sid, user_id)
    if cached_user is not None:
        return cached_user

    with SessionLocal() as db:
        session = db.query(ActiveSession).filter(ActiveSession.id == uuid.UUID(sid)).first()
        if not session or session.revoked_at is not None:
            raise HTTPException(status_code=401, detail="Session has been terminated by another device login")

        user = user_repo.get_by_id(db, uuid.UUID(user_id))
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="User inactive or not found")
        if getattr(user, "is_locked", False):
            raise HTTPException(status_code=403, detail="Account is locked. Please contact administrator.")

        _store_user_in_redis(sid, user)
        _ = (
            user.id,
            user.role,
            user.view_scope,
            user.name,
            user.email,
            user.staff_code,
            getattr(user, "branch_id", None),
            user.created_at,
            user.is_active,
            user.is_locked,
        )
        db.expunge(user)
        return user


async def aget_current_user_stateless(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """Async stateless auth: returns directly in event loop on L1 hit, offloads cold Redis/DB to threadpool."""
    from starlette.concurrency import run_in_threadpool

    override = getattr(getattr(request, "app", None), "dependency_overrides", {}).get(get_current_user)
    if override is not None:
        return await run_in_threadpool(override)

    user_id, sid = _extract_verified_claims(request, credentials)
    local_user = _load_user_from_local_only(sid, user_id)
    if local_user is not None:
        return local_user
    return await run_in_threadpool(_resolve_stateless_miss, sid, user_id)


async def arequire_admin_stateless(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> User:
    """Async admin guard matching aget_current_user_stateless zero-threadpool fast path."""
    from starlette.concurrency import run_in_threadpool

    override = getattr(getattr(request, "app", None), "dependency_overrides", {}).get(require_admin)
    if override is not None:
        return await run_in_threadpool(override)

    current_user = await aget_current_user_stateless(request=request, credentials=credentials)
    user_role = getattr(current_user.role, "value", current_user.role)
    if user_role != RoleEnum.admin and user_role != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return current_user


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
        # Walk right-to-left to find the first untrusted client IP appended by our edge proxy.
        # If malformed or all hops are trusted internal CIDRs, never trust leftmost caller-supplied hops[0].
        for hop in reversed(hops):
            if not _is_trusted(hop):
                try:
                    ipaddress.ip_address(hop)
                    return hop
                except ValueError:
                    return direct_ip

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

