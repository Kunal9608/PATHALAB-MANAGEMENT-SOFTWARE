"""
FastAPI application — wires all routers, middleware, static file serving.
This file does NOT contain business logic — only app assembly.
"""
import os
import logging
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Optional

from backend.app.core.log_filter import SensitiveDataRedactingFilter

logger = logging.getLogger("app")
logging.getLogger().addFilter(SensitiveDataRedactingFilter())
for _h in logging.getLogger().handlers:
    _h.addFilter(SensitiveDataRedactingFilter())

from fastapi import FastAPI, Depends, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from slowapi.errors import RateLimitExceeded
from backend.app.core.limiter import limiter

from backend.app.config import settings
from backend.app.dependencies import (
    require_admin,
    get_current_user,
    get_current_user_stateless,
    require_admin_stateless,
    aget_current_user_stateless,
    arequire_admin_stateless,
)
from starlette.exceptions import HTTPException as StarletteHTTPException
from backend.app.middleware.error_handler import (
    http_exception_handler,
    validation_exception_handler,
    value_error_handler,
    permission_error_handler,
    timeout_exception_handler,
    generic_exception_handler,
)
from backend.app.routers import (
    auth_router, staff_router,
    patient_router, test_router, report_router,
    finance_router, security_router, copilot_router,
    whatsapp_router, offline_patient_router,
    vault_router, corporate_billing_router,
    payment_router,
)
from backend.app.core.db import init_db, get_db
from sqlalchemy.orm import Session

ROOT = Path(__file__).parent.parent.parent  # project root
FRONTEND_DIR = ROOT / "frontend"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup: initialize DB tables if they don't exist (fallback for no Alembic)."""
    if settings.is_production:
        key = (settings.JWT_SECRET_KEY or "").strip()
        if not key or key.lower() in getattr(settings, "INSECURE_JWT_PLACEHOLDERS", {"change-this-secret"}) or len(key) < 32 or len(set(key)) < 10:
            import sys
            print("  [FATAL] JWT_SECRET_KEY is insecure, missing, too short, or lacks entropy in production. Exiting.")
            sys.exit(1)
            
    if settings.is_production:
        logger.info("Production environment: Schema evolution is managed via explicit Alembic migrations.")
        try:
            from backend.app.core.db import engine
            from sqlalchemy import text
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info("Production database connectivity verified.")
        except Exception as e:
            logger.critical(f"FATAL: Production database connectivity verification failed: {e}")
            import sys
            sys.exit(1)
    else:
        for attempt in range(1, 4):
            try:
                init_db()
                break
            except Exception as e:
                if attempt < 3:
                    import time
                    time.sleep(0.5)
                else:
                    print(f"  [WARN] DB init: {e}")

    # Recover any stale offline syncing jobs left by previous server crash
    try:
        from backend.app.core.db import SessionLocal
        from backend.app.services.offline_patient_service import recover_stale_syncing_jobs
        with SessionLocal() as db:
            recover_stale_syncing_jobs(db, max_age_seconds=60)
    except Exception as e:
        print(f"  [WARN] Stale syncing recovery on startup: {e}")

    # Tune AnyIO worker threadpool for high-concurrency mixed sync endpoints
    try:
        import anyio.to_thread
        limiter_threads = anyio.to_thread.current_default_thread_limiter()
        limiter_threads.total_tokens = max(40, int(getattr(settings, "ANYIO_THREADPOOL_TOKENS", 128) or 128))
    except Exception as e:
        logger.debug(f"AnyIO threadpool tuning notice: {e}")

    # Start durable transactional audit outbox, background job workers & autonomous Cashfree reconciler
    try:
        from backend.app.services.audit_service import start_audit_worker, stop_audit_worker
        from backend.app.services.background_jobs import start_jobs_worker, stop_jobs_worker
        from backend.app.services.payment_reconciler import start_payment_reconciler, stop_payment_reconciler
        start_audit_worker()
        start_jobs_worker()
        start_payment_reconciler()
    except Exception as e:
        logger.warning(f"Failed starting durable workers: {e}")

    yield

    try:
        stop_payment_reconciler()
        stop_audit_worker()
        stop_jobs_worker()
    except Exception:
        pass

    try:
        from backend.app.services.cashfree_gateway import aclose_http_clients
        await aclose_http_clients()
    except Exception:
        pass

    # Graceful shutdown: close all pooled database connections to prevent connection leaks
    try:
        from backend.app.core.db import engine
        engine.dispose()
    except Exception as e:
        print(f"  [WARN] Database engine disposal on shutdown: {e}")


# Disable Swagger UI, ReDoc, and OpenAPI schema in production to prevent API schema exposure
_docs_url = None if settings.is_production else "/docs"
_redoc_url = None if settings.is_production else "/redoc"
_openapi_url = None if settings.is_production else "/openapi.json"

app = FastAPI(
    title="PATHLAB — Lab Management System",
    description="Pathology lab management API",
    version="1.0.0",
    docs_url=_docs_url,
    redoc_url=_redoc_url,
    openapi_url=_openapi_url,
    lifespan=lifespan,
)

app.state.limiter = limiter

@app.exception_handler(RateLimitExceeded)
async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please try again later.", "message": "Rate limit exceeded"}
    )


try:
    from redis.exceptions import RedisError as _RedisError

    @app.exception_handler(_RedisError)
    async def redis_unavailable_handler(request: Request, exc: _RedisError):
        logger.warning("Redis unavailable during rate-limited request on %s: %s", request.url.path, exc)
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "15"},
            content={"detail": "Rate limiting backend temporarily unavailable", "message": "Service temporarily unavailable"},
        )
except Exception:
    pass

# ── CORS ─────────────────────────────────────────────────────────────────────
ALLOWED_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]
ALLOWED_HEADERS = [
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "X-CSRF-Token",
    "X-Temp-Ref-ID",
    "Accept",
    "Origin",
    "X-Requested-With",
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=ALLOWED_METHODS,
    allow_headers=ALLOWED_HEADERS,
)


def _render_html_with_nonce(file_path: Path, nonce: str, status_code: int = 200):
    import re as _re
    from fastapi.responses import HTMLResponse
    html_text = file_path.read_text(encoding="utf-8")
    rendered = _re.sub(
        r"<script(?=\s|>)(?![^>]*\bnonce=)",
        f'<script nonce="{nonce}"',
        html_text,
        flags=_re.IGNORECASE,
    )
    return HTMLResponse(
        content=rendered,
        status_code=status_code,
        headers={"Cache-Control": "no-cache"},
    )


# ── Pure ASGI Clean URLs + Security Headers Middleware ───────────────────────
_API_CSP_BYTES = b"default-src 'none'; frame-ancestors 'none'"
_X_FRAME_OPTIONS_BYTES = b"DENY"
_X_CONTENT_TYPE_OPTIONS_BYTES = b"nosniff"
_X_XSS_PROTECTION_BYTES = b"1; mode=block"
_REFERRER_POLICY_BYTES = b"strict-origin-when-cross-origin"
_HSTS_BYTES = b"max-age=31536000; includeSubDomains; preload"
_PERMISSIONS_POLICY_BYTES = (
    b"accelerometer=(), camera=(self), geolocation=(), gyroscope=(), "
    b"magnetometer=(), microphone=(), payment=(), usb=()"
)


def _apply_asgi_security_headers(raw_headers: list, *, is_api: bool, nonce: str = "") -> list:
    existing = set()
    cleaned = []
    for k, v in raw_headers:
        kl = k.lower()
        if kl == b"server":
            continue
        existing.add(kl)
        cleaned.append((k, v))

    if b"content-security-policy" not in existing:
        if is_api:
            cleaned.append((b"content-security-policy", _API_CSP_BYTES))
        else:
            csp = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' https://sdk.cashfree.com https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://www.google.com/recaptcha/ https://www.gstatic.com/recaptcha/ https://www.google.com; "
                "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdn.jsdelivr.net https://sdk.cashfree.com; "
                "font-src 'self' https://fonts.gstatic.com; "
                "img-src 'self' data: blob: https://api.qrserver.com https://sandbox.cashfree.com https://api.cashfree.com https://payments.cashfree.com https://cashfree.com; "
                "connect-src 'self' https://api.cashfree.com https://sandbox.cashfree.com https://sdk.cashfree.com https://www.google.com https://www.gstatic.com https://www.google.com/recaptcha/; "
                "frame-src 'self' https://sdk.cashfree.com https://api.cashfree.com https://sandbox.cashfree.com https://payments.cashfree.com https://www.google.com/recaptcha/ https://recaptcha.google.com/recaptcha/ https://www.google.com/; "
                "frame-ancestors 'none';"
            ).encode("latin-1")
            cleaned.append((b"content-security-policy", csp))

    cleaned.append((b"x-frame-options", _X_FRAME_OPTIONS_BYTES))
    cleaned.append((b"x-content-type-options", _X_CONTENT_TYPE_OPTIONS_BYTES))
    cleaned.append((b"x-xss-protection", _X_XSS_PROTECTION_BYTES))
    cleaned.append((b"referrer-policy", _REFERRER_POLICY_BYTES))
    cleaned.append((b"permissions-policy", _PERMISSIONS_POLICY_BYTES))
    if settings.is_production and b"strict-transport-security" not in existing:
        cleaned.append((b"strict-transport-security", _HSTS_BYTES))
    return cleaned


class _SecurityAndCleanURLMiddleware:
    """Zero-allocation pure ASGI middleware for API routes; full nonce CSP & clean URLs for HTML."""

    def __init__(self, asgi_app):
        self.app = asgi_app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        # High-RPS fast path: API, health & docs skip BaseHTTPMiddleware, token_urlsafe & HTML checks
        if path.startswith("/api/") or path == "/health" or path.startswith("/docs") or path.startswith("/redoc") or path == "/openapi.json":
            async def api_send(message):
                if message["type"] == "http.response.start":
                    message = dict(message)
                    message["headers"] = _apply_asgi_security_headers(
                        list(message.get("headers") or ()), is_api=True
                    )
                await send(message)

            await self.app(scope, receive, api_send)
            return

        import secrets as _secrets
        nonce = _secrets.token_urlsafe(16)
        state = scope.setdefault("state", {})
        if isinstance(state, dict):
            state["csp_nonce"] = nonce

        async def html_send(message):
            if message["type"] == "http.response.start":
                message = dict(message)
                message["headers"] = _apply_asgi_security_headers(
                    list(message.get("headers") or ()), is_api=False, nonce=nonce
                )
            await send(message)

        qs = scope.get("query_string", b"").decode("latin-1")

        def _with_qs(target_url: str) -> str:
            return f"{target_url}?{qs}" if qs else target_url

        # Role & entry point redirects (preserving query string)
        if path in ("/login", "/login/", "/index", "/index/", "/index.html"):
            from fastapi.responses import RedirectResponse
            resp = RedirectResponse(url=_with_qs("/"), status_code=302 if path in ("/login", "/login/", "/index", "/index/") else 301)
            await resp(scope, receive, html_send)
            return

        if path in ("/admin", "/admin/", "/admin/index", "/admin/index.html"):
            from fastapi.responses import RedirectResponse
            resp = RedirectResponse(url=_with_qs("/admin/dashboard"), status_code=302)
            await resp(scope, receive, html_send)
            return

        if path in ("/staff", "/staff/", "/staff/index", "/staff/index.html"):
            from fastapi.responses import RedirectResponse
            resp = RedirectResponse(url=_with_qs("/staff/patients"), status_code=302)
            await resp(scope, receive, html_send)
            return

        if path == "/":
            file_path = FRONTEND_DIR / "index.html"
            if file_path.is_file():
                resp = _render_html_with_nonce(file_path, nonce, status_code=200)
                await resp(scope, receive, html_send)
                return

        if path in ("/404", "/404.html"):
            file_path = FRONTEND_DIR / "404.html"
            if file_path.is_file():
                resp = _render_html_with_nonce(
                    file_path, nonce, status_code=404 if path != "/404.html" else 200
                )
                await resp(scope, receive, html_send)
                return

        if path in ("/offline", "/offline.html"):
            file_path = FRONTEND_DIR / "offline.html"
            if file_path.is_file():
                resp = _render_html_with_nonce(file_path, nonce, status_code=200)
                await resp(scope, receive, html_send)
                return

        frontend_root = FRONTEND_DIR.resolve()
        last_segment = path.rstrip("/").split("/")[-1]
        if path != "/" and path.endswith("/") and "." not in last_segment:
            clean_rel = path.strip("/")
            cand = (FRONTEND_DIR / f"{clean_rel}.html").resolve()
            if cand.is_relative_to(frontend_root) and cand.is_file():
                from fastapi.responses import RedirectResponse
                resp = RedirectResponse(url=_with_qs(f"/{clean_rel}"), status_code=301)
                await resp(scope, receive, html_send)
                return

        if not path.endswith("/") and "." not in last_segment:
            rel_path = path.lstrip("/")
            file_path = (FRONTEND_DIR / f"{rel_path}.html").resolve()
            if file_path.is_relative_to(frontend_root) and file_path.is_file():
                resp = _render_html_with_nonce(file_path, nonce, status_code=200)
                await resp(scope, receive, html_send)
                return

        if path.endswith(".html"):
            rel_html = path.lstrip("/")
            html_file = (FRONTEND_DIR / rel_html).resolve()
            if html_file.is_relative_to(frontend_root) and html_file.is_file():
                clean_path = "/" + path[:-5].lstrip("/")
                if clean_path.endswith("/index"):
                    clean_path = clean_path[:-5] or "/"
                from fastapi.responses import RedirectResponse
                resp = RedirectResponse(url=_with_qs(clean_path), status_code=301)
                await resp(scope, receive, html_send)
                return

        await self.app(scope, receive, html_send)


app.add_middleware(_SecurityAndCleanURLMiddleware)


# ── Exception handlers ────────────────────────────────────────────────────────
# pyrefly: ignore [bad-argument-type]
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
# pyrefly: ignore [bad-argument-type]
app.add_exception_handler(RequestValidationError, validation_exception_handler)
# pyrefly: ignore [bad-argument-type]
app.add_exception_handler(ValueError, value_error_handler)
# pyrefly: ignore [bad-argument-type]
app.add_exception_handler(PermissionError, permission_error_handler)
app.add_exception_handler(TimeoutError, timeout_exception_handler)
app.add_exception_handler(Exception, generic_exception_handler)

# ── API routers ───────────────────────────────────────────────────────────────
API_PREFIX = "/api/v1"
app.include_router(auth_router.router, prefix=API_PREFIX)
app.include_router(staff_router.router, prefix=API_PREFIX)
app.include_router(patient_router.router, prefix=API_PREFIX)
app.include_router(test_router.router, prefix=API_PREFIX)
app.include_router(report_router.router, prefix=API_PREFIX)
app.include_router(finance_router.router, prefix=API_PREFIX)
app.include_router(security_router.router, prefix=API_PREFIX)
app.include_router(copilot_router.router, prefix=API_PREFIX)
app.include_router(whatsapp_router.router, prefix=API_PREFIX)
app.include_router(offline_patient_router.router, prefix=API_PREFIX)
app.include_router(vault_router.router, prefix=API_PREFIX)
app.include_router(corporate_billing_router.router, prefix=API_PREFIX)
app.include_router(payment_router.router)



# ── Health check ──────────────────────────────────────────────────────────────
@app.get("/health")
async def health(check_db: bool = False):
    if check_db:
        from starlette.concurrency import run_in_threadpool
        from sqlalchemy import text
        from backend.app.core.db import SessionLocal

        def _ping():
            db = SessionLocal()
            try:
                db.execute(text("SELECT 1"))
                return None
            except Exception as e:
                return str(e) if not settings.is_production else "Database unreachable"
            finally:
                db.close()

        err = await run_in_threadpool(_ping)
        if err is not None:
            return JSONResponse(
                status_code=503,
                content={"status": "error", "service": "PATHLAB Management System", "database": "disconnected", "detail": err}
            )
        return {"status": "ok", "service": "PATHLAB Management System", "database": "connected"}
    return {"status": "ok", "service": "PATHLAB Management System"}


# ── Exception Handlers ────────────────────────────────────────────────────────
import logging
from sqlalchemy.exc import OperationalError, InterfaceError

from backend.app.core.log_filter import SensitiveDataRedactingFilter

logger = logging.getLogger("app")
logging.getLogger().addFilter(SensitiveDataRedactingFilter())
for _h in logging.getLogger().handlers:
    _h.addFilter(SensitiveDataRedactingFilter())

@app.exception_handler(OperationalError)
async def db_operational_exception_handler(request: Request, exc: OperationalError):
    logger.error(f"Database operational error on {request.method} {request.url}: {exc}")
    return JSONResponse(
        status_code=503,
        content={"detail": "Database is temporarily unreachable. Please try again in a few seconds."}
    )

@app.exception_handler(InterfaceError)
async def db_interface_exception_handler(request: Request, exc: InterfaceError):
    logger.error(f"Database interface error on {request.method} {request.url}: {exc}")
    return JSONResponse(
        status_code=503,
        content={"detail": "Database connection interface error. Please try again in a few seconds."}
    )


# ── Settings API (lab config) ─────────────────────────────────────────────────
from backend.app.core.lab_settings import (
    load_persisted_lab_settings as _load_persisted_lab_settings,
    save_persisted_lab_settings as _save_persisted_lab_settings,
    get_effective_lab_settings as _get_effective_lab_settings,
)


@app.get("/api/v1/settings/lab")
async def get_lab_settings(response: Response, current_user=Depends(aget_current_user_stateless)):
    """Authenticated users (Admin & Staff): returns lab configuration without acquiring a DB session."""
    response.headers["Cache-Control"] = "private, max-age=300"
    return _get_effective_lab_settings()


@app.get("/api/v1/settings/lab/public")
async def get_lab_settings_public(response: Response):
    """Public endpoint: returns lab display details and reCAPTCHA config for public/login pages."""
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    eff = _get_effective_lab_settings()
    return {
        "recaptcha_site_key": eff["recaptcha_site_key"],
        "recaptcha_enabled": eff["recaptcha_enabled"],
        "lab_name": eff["lab_name"],
        "lab_address": eff["lab_address"],
        "lab_phone": eff["lab_phone"],
        "lab_gstin": eff["lab_gstin"],
        "report_footer": eff["report_footer"],
    }


from pydantic import BaseModel as PydanticBaseModel


class LabSettingsPatchSchema(PydanticBaseModel):
    lab_name: Optional[str] = None
    lab_address: Optional[str] = None
    lab_phone: Optional[str] = None
    lab_upi_vpa: Optional[str] = None
    lab_gstin: Optional[str] = None
    report_footer: Optional[str] = None
    email_notifications_enabled: Optional[bool] = None


@app.patch("/api/v1/settings/lab")
def patch_lab_settings(
    payload: LabSettingsPatchSchema,
    current_user=Depends(require_admin_stateless),
):
    update = payload.model_dump(exclude_none=True)
    if "email_notifications_enabled" in update:
        from backend.app.services import notification_service
        notification_service.EMAIL_NOTIFICATIONS_ENABLED = update["email_notifications_enabled"]
    
    current_overlay = _load_persisted_lab_settings()
    current_overlay.update(update)
    _save_persisted_lab_settings(current_overlay)
    
    return _get_effective_lab_settings()


class DeleteOtpRequestSchema(PydanticBaseModel):
    password: str


@app.post("/api/v1/settings/delete-request-otp")
@limiter.limit("5/minute")
def delete_request_otp(
    payload: DeleteOtpRequestSchema,
    request: Request,
    current_user=Depends(require_admin),
):
    from backend.app.core.db import SessionLocal, set_db_rls_context
    from backend.app.core.security import verify_password
    from backend.app.dependencies import get_client_ip
    from backend.app.repositories import user_repo
    from backend.app.services import auth_service
    from fastapi import HTTPException

    db = SessionLocal()
    try:
        set_db_rls_context(db, current_user)
        db_user = user_repo.get_by_id(db, current_user.id)
        is_valid, _ = verify_password(payload.password, db_user.password_hash if db_user else "")
        if not is_valid:
            raise HTTPException(status_code=400, detail="Incorrect account password")

        ip = get_client_ip(request)
        auth_service.request_otp(db, current_user.email, "delete_verify", ip)
    finally:
        db.close()
    return {"message": "OTP has been sent to your registered email address"}


class DeleteEverythingSchema(PydanticBaseModel):
    password: str
    otp: str
    dry_run: bool = False


@app.post("/api/v1/settings/delete-everything")
@limiter.limit("5/minute")
def delete_everything(
    payload: DeleteEverythingSchema,
    request: Request,
    current_user=Depends(require_admin),
):
    from backend.app.core.db import SessionLocal, set_db_rls_context
    from backend.app.core.security import verify_password
    from backend.app.dependencies import get_client_ip
    from backend.app.repositories import user_repo
    from backend.app.services import auth_service, pdf_generator, audit_service
    from fastapi.responses import StreamingResponse, JSONResponse
    from fastapi import HTTPException
    import io
    import os
    import logging

    clean_logger = logging.getLogger("akriti.cleanup")

    db = SessionLocal()
    try:
        set_db_rls_context(db, current_user)
        # 1. Verify Password against fresh DB user (current_user may come from Redis session cache without password_hash)
        db_user = user_repo.get_by_id(db, current_user.id)
        is_valid, _ = verify_password(payload.password, db_user.password_hash if db_user else "")
        if not is_valid:
            raise HTTPException(status_code=400, detail="Incorrect account password")

        # 2. Verify OTP
        ip = get_client_ip(request)
        ua = request.headers.get("user-agent")
        try:
            auth_service.verify_otp_code(db, current_user.email, payload.otp, "delete_verify", ip, ua)
        except HTTPException:
            raise
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

        # 3. Query patients from defined cleanup window (past 15 days)
        from backend.app.models.patient import Patient
        from backend.app.models.patient_test import PatientTest
        from backend.app.models.patient_test_result import PatientTestResult
        from backend.app.models.report import Report
        from backend.app.models.patient_status_history import PatientStatusHistory
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import and_

        cutoff = datetime.now(timezone.utc) - timedelta(days=15)
        patients = db.query(Patient).filter(
            and_(
                Patient.created_at >= cutoff,
                Patient.deleted_at.is_(None)
            )
        ).order_by(Patient.created_at.desc()).all()

        patient_ids = [p.id for p in patients]

        # Find reports strictly belonging to these patients
        reports = db.query(Report).filter(Report.patient_id.in_(patient_ids)).all() if patient_ids else []

        # Collect exact file paths belonging ONLY to these target reports
        target_files = [str(r.file_path) for r in reports if r.file_path]
        target_local_files = [f for f in target_files if not f.startswith("s3:")]
        target_s3_files = [f for f in target_files if f.startswith("s3:")]

        # Dry run preview mode
        if payload.dry_run:
            return {
                "status": "dry_run",
                "affected_patients_count": len(patients),
                "affected_reports_count": len(reports),
                "local_files_to_delete_count": len(target_local_files),
                "s3_files_to_delete_count": len(target_s3_files),
                "files_to_delete_count": len(target_files),
                "message": f"Dry run: {len(patients)} patients and {len(reports)} reports would be deleted."
            }

        # 4. Generate complete backup PDF of affected patients
        try:
            pdf_bytes = pdf_generator.generate_patients_pdf(patients)
        except Exception as e:
            clean_logger.error(f"Failed to generate backup PDF for delete_everything: {e}")
            raise HTTPException(status_code=500, detail="Failed to generate verified backup PDF")

        # 5. Database operations executed atomically
        if patient_ids:
            # Delete dependent relations cleanly
            db.query(PatientTestResult).filter(PatientTestResult.patient_id.in_(patient_ids)).delete(synchronize_session=False)
            db.query(Report).filter(Report.patient_id.in_(patient_ids)).delete(synchronize_session=False)
            db.query(PatientTest).filter(PatientTest.patient_id.in_(patient_ids)).delete(synchronize_session=False)
            db.query(PatientStatusHistory).filter(PatientStatusHistory.patient_id.in_(patient_ids)).delete(synchronize_session=False)
            db.query(Patient).filter(Patient.id.in_(patient_ids)).delete(synchronize_session=False)

        audit_service.log(
            db, "admin.delete_everything",
            actor_user_id=current_user.id,
            entity_type="system",
            entity_id=current_user.id,
            after={
                "deleted_patients_count": len(patient_ids),
                "deleted_reports_count": len(reports),
                "files_cleaned": len(target_files)
            }
        )
        # Commit database transaction before any file deletion
        db.commit()

        # 6. Post-commit file cleanup: Delete ONLY verified linked files via storage adapter
        from backend.app.core.storage import delete_file_object
        for f in target_files:
            try:
                delete_file_object(f)
            except Exception as f_err:
                clean_logger.warning(f"Scoped file deletion notice for {f}: {f_err}")

    except Exception as e:
        db.rollback()
        if isinstance(e, HTTPException):
            raise e
        clean_logger.error(f"Database cleanup failed in delete_everything: {e}")
        raise HTTPException(status_code=500, detail="Database cleanup failed")
    finally:
        db.close()

    # Return PDF as attachment download
    return StreamingResponse(
        io.BytesIO(pdf_bytes),
        media_type="application/pdf",
        headers={"Content-Disposition": "attachment; filename=patient_backup_15days.pdf"}
    )


# ── Catch-all for unmatched API routes ───────────────────────────────────────
@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"], include_in_schema=False)
async def api_catch_all_not_found(request: Request, path: str):
    import uuid
    req_id = str(uuid.uuid4())
    detail_msg = f"API endpoint not found: /api/{path}"
    return JSONResponse(
        status_code=404,
        content={
            "success": False,
            "detail": detail_msg,
            "message": detail_msg,
            "error": {
                "code": "RESOURCE_NOT_FOUND",
                "message": detail_msg,
                "request_id": req_id
            }
        }
    )


# ── Static frontend (served at /) ─────────────────────────────────────────────
if FRONTEND_DIR.exists():
    # Serve specific subdirectories
    for sub in ["assets", "admin", "staff"]:
        sub_dir = FRONTEND_DIR / sub
        if sub_dir.exists():
            app.mount(f"/{sub}", StaticFiles(directory=str(sub_dir)), name=sub)

    # Serve root-level HTML pages and service worker
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=False), name="frontend")
else:
    @app.get("/")
    def root():
        return {"message": "Frontend not built yet. API is running at /api/v1/"}


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "localhost")
    port = int(os.getenv("PORT", 8000))
    print(f"Starting PATHLAB Server on http://{host}:{port}")
    uvicorn.run("backend.app.main:app", host=host, port=port, reload=True, server_header=False)
