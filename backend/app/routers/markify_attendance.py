"""
Markify Biometric Face Recognition Attendance Proxy Router.
Proxies PathLab OS attendance & staff face enrollment requests to the Markify service
using API key authentication configured in root .env (MARKIFY_BASE_URL / MARKIFY_API_KEY).
"""
import logging
import os
import uuid
from typing import Optional

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, Response
from sqlalchemy.orm import Session

from backend.app.config import settings
from backend.app.core.db import get_db
from backend.app.core.limiter import limiter
from backend.app.dependencies import get_current_user, require_admin
from backend.app.repositories import user_repo
from backend.app.services import audit_service

logger = logging.getLogger("markify_attendance")

router = APIRouter(prefix="/api/pathlab-attendance", tags=["PathLab Biometric Attendance"])

_PLACEHOLDER_KEYS = {"", "mk_live_your_generated_key", "your_api_key"}
_MAX_IMAGE_CHARS = 5_000_000  # ~3.7 MB decoded image cap to prevent memory DoS


def _validate_face_image(image: object) -> str:
    if not isinstance(image, str) or not image.strip():
        raise HTTPException(status_code=422, detail="Face image capture is required.")
    val = image.strip()
    if len(val) > _MAX_IMAGE_CHARS:
        raise HTTPException(status_code=413, detail="Face image payload exceeds maximum allowed size (5 MB).")
    if val.startswith("data:") and not val.lower().startswith(("data:image/jpeg;base64,", "data:image/jpg;base64,", "data:image/png;base64,", "data:image/webp;base64,")):
        raise HTTPException(status_code=422, detail="Unsupported image format. Use JPEG, PNG, or WebP.")
    return val


def _read_env_fallback(key: str) -> Optional[str]:
    """Read fresh value from root .env when not explicitly overridden in process env."""
    try:
        from dotenv import dotenv_values
        from pathlib import Path as _Path
        env_path = _Path(__file__).resolve().parents[3] / ".env"
        if env_path.is_file():
            vals = dotenv_values(str(env_path))
            if key in vals and vals[key] is not None:
                return str(vals[key])
    except Exception:
        pass
    return None


def _get_base_urls() -> list[str]:
    raw = os.environ["MARKIFY_BASE_URL"] if "MARKIFY_BASE_URL" in os.environ else (
        _read_env_fallback("MARKIFY_BASE_URL")
        or settings.MARKIFY_BASE_URL
        or "http://localhost:3001,http://localhost:3000"
    )
    urls = [u.strip().rstrip("/") for u in str(raw).split(",") if u.strip()]
    if not urls:
        urls = ["http://localhost:3001", "http://localhost:3000"]

    # Inside Docker containers, host services run on host.docker.internal rather than loopback
    if os.path.exists("/.dockerenv"):
        expanded: list[str] = []
        for u in urls:
            if "localhost" in u or "127.0.0.1" in u:
                docker_u = u.replace("localhost", "host.docker.internal").replace("127.0.0.1", "host.docker.internal")
                if docker_u not in expanded:
                    expanded.append(docker_u)
            if u not in expanded:
                expanded.append(u)
        return expanded
    return urls


def _get_base_url() -> str:
    return _get_base_urls()[0]


def _get_api_key() -> str:
    raw = os.environ["MARKIFY_API_KEY"] if "MARKIFY_API_KEY" in os.environ else (
        _read_env_fallback("MARKIFY_API_KEY")
        or settings.MARKIFY_API_KEY
        or ""
    )
    return str(raw).strip()


def _headers() -> dict:
    api_key = _get_api_key()
    if not api_key or api_key.lower() in _PLACEHOLDER_KEYS:
        raise HTTPException(
            status_code=503,
            detail="MARKIFY_API_KEY is not configured in PathLab .env. Add a valid key from Markify API Keys.",
        )
    return {
        "X-API-Key": api_key,
        "Content-Type": "application/json",
    }


async def _proxy_json(
    method: str,
    endpoint: str,
    json_body: Optional[dict] = None,
    params: Optional[dict] = None,
    timeout: float = 25.0,
) -> Response:
    base_urls = _get_base_urls()
    headers = _headers()
    last_exc: Optional[Exception] = None
    async with httpx.AsyncClient(timeout=timeout) as client:
        for base_url in base_urls:
            url = f"{base_url}{endpoint}"
            try:
                resp = await client.request(
                    method,
                    url,
                    headers=headers,
                    json=json_body,
                    params=params,
                )
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type="application/json",
                )
            except httpx.RequestError as exc:
                last_exc = exc
                logger.warning("Markify endpoint %s unreachable: %s", url, exc)
                continue

    raise HTTPException(
        status_code=503,
        detail=f"Markify biometric service unreachable at {', '.join(base_urls)}. Ensure Markify is running. ({last_exc})",
    )


async def _proxy_binary(
    endpoint: str,
    media_type: str,
    filename: str,
    params: Optional[dict] = None,
    timeout: float = 30.0,
) -> Response:
    base_urls = _get_base_urls()
    headers = _headers()
    async with httpx.AsyncClient(timeout=timeout) as client:
        for base_url in base_urls:
            url = f"{base_url}{endpoint}"
            try:
                resp = await client.get(url, headers=headers, params=params)
                if resp.status_code >= 400:
                    return Response(
                        content=resp.content,
                        status_code=resp.status_code,
                        media_type="application/json",
                    )
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=media_type,
                    headers={"Content-Disposition": f"attachment; filename={filename}"},
                )
            except httpx.RequestError as exc:
                logger.warning("Markify export request failed at %s: %s", url, exc)
                continue

    raise HTTPException(
        status_code=503,
        detail=f"Markify biometric service unreachable at {', '.join(base_urls)}.",
    )


# 1. Check Markify API Key & Connection Status
@router.get("/health")
async def check_markify_connection(admin=Depends(require_admin)):
    return await _proxy_json("GET", "/api/v1/health", timeout=10.0)


# 2. Face Capture -> Mark Attendance (Authenticated Kiosk / Staff)
@router.post("/mark")
@limiter.limit("30/minute")
async def mark_attendance(
    request: Request,
    data: dict = Body(...),
    current_user=Depends(get_current_user),
):
    img = _validate_face_image(data.get("image"))
    return await _proxy_json("POST", "/api/v1/mark", json_body={"image": img})


# 3. Verify Face Before Staff Registration (Admin only)
@router.post("/staff/verify-face")
@router.post("/staff/verify_face")
async def verify_staff_face(
    data: dict = Body(...),
    admin=Depends(require_admin),
):
    img = _validate_face_image(data.get("image"))
    return await _proxy_json("POST", "/api/v1/staff/verify_face", json_body={"image": img})


# 3b. Verify Staff Details Before Registration (Admin only)
@router.post("/staff/verify-details")
async def verify_staff_details(
    data: dict = Body(...),
    admin=Depends(require_admin),
):
    return await _proxy_json("POST", "/api/v1/staff/verify_details", json_body=data)


# 4. Register PathLab Staff in Markify & Sync face_registered in PathLab DB (Admin only)
@router.post("/staff")
async def register_staff(
    data: dict = Body(...),
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    payload = dict(data or {})
    payload["image"] = _validate_face_image(payload.get("image"))
    pathlab_staff_id = payload.pop("pathlab_staff_id", None)

    resp = await _proxy_json("POST", "/api/v1/staff", json_body=payload)

    if resp.status_code < 400 and pathlab_staff_id:
        try:
            target_uuid = uuid.UUID(str(pathlab_staff_id))
            staff_obj = user_repo.get_by_id(db, target_uuid)
            if staff_obj:
                user_repo.update_user(db, target_uuid, face_registered=True)
                audit_service.log(
                    db,
                    "staff.face_enroll",
                    actor_user_id=admin.id,
                    entity_type="user",
                    entity_id=target_uuid,
                    after={"face_registered": True, "employee_code": payload.get("employee_code")},
                )
                db.commit()
        except Exception as sync_err:
            logger.warning("Registered face in Markify, but failed to sync PathLab face_registered flag: %s", sync_err)

    return resp


# 4b. Staff Self-Service Face Verification & Enrollment (After First-Login Password Reset)
@router.post("/me/verify-face")
@limiter.limit("20/minute")
async def self_verify_face(
    request: Request,
    data: dict = Body(...),
    current_user=Depends(get_current_user),
):
    img = _validate_face_image(data.get("image"))
    return await _proxy_json("POST", "/api/v1/staff/verify_face", json_body={"image": img})


@router.post("/me/register-face")
@limiter.limit("10/minute")
async def self_register_face(
    request: Request,
    data: dict = Body(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    import json
    import re
    from datetime import date, datetime
    from backend.app.core.security import normalize_aadhar, hash_aadhar, legacy_hash_aadhar
    from backend.app.services import staff_service

    if getattr(current_user, "face_registered", False):
        raise HTTPException(status_code=409, detail="Biometric face is already registered for your account.")

    image = _validate_face_image((data or {}).get("image"))

    raw_aadhaar = str((data or {}).get("aadhaar") or (data or {}).get("aadhar") or "").strip()
    try:
        cleaned_aadhaar = normalize_aadhar(raw_aadhaar) if raw_aadhaar else ""
    except ValueError:
        cleaned_aadhaar = ""
    if not re.match(r"^\d{12}$", cleaned_aadhaar):
        raise HTTPException(status_code=422, detail="Please enter your valid 12-digit Aadhaar number.")

    stored_aadhar = getattr(current_user, "aadhar_encrypted", None)
    if stored_aadhar:
        if hash_aadhar(cleaned_aadhaar) != stored_aadhar and legacy_hash_aadhar(cleaned_aadhaar) != stored_aadhar:
            raise HTTPException(status_code=400, detail="Aadhaar number does not match your registered staff profile.")

    dob_val = getattr(current_user, "dob", None)
    dob_str = dob_val.isoformat() if dob_val else str((data or {}).get("dob") or "").strip()
    if not dob_str:
        raise HTTPException(status_code=422, detail="Date of birth is required for biometric registration.")
    try:
        dob_iso = date.fromisoformat(dob_str[:10]).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail="Date of birth must be in YYYY-MM-DD format.")

    contact = getattr(current_user, "mobile", None) or str((data or {}).get("contact") or "").strip()
    if not contact:
        raise HTTPException(status_code=422, detail="Mobile number is required for biometric registration.")

    emp_code = getattr(current_user, "staff_code", None)
    if not emp_code:
        emp_code = staff_service.generate_staff_code(db, datetime.now().year)
        user_repo.update_user(db, current_user.id, staff_code=emp_code)
        db.commit()

    scope_val = getattr(current_user.view_scope, "value", str(getattr(current_user, "view_scope", "own")))
    markify_payload = {
        "name": current_user.name,
        "employee_code": emp_code,
        "dob": dob_iso,
        "role": "SENIOR_STAFF" if scope_val == "all" else "STAFF",
        "aadhaar": cleaned_aadhaar,
        "contact": contact,
        "email": current_user.email,
        "salary": 0,
        "image": image,
    }

    resp = await _proxy_json("POST", "/api/v1/staff", json_body=markify_payload)
    if resp.status_code >= 400:
        return resp

    updates = {"face_registered": True}
    if not stored_aadhar:
        updates["aadhar_encrypted"] = hash_aadhar(cleaned_aadhaar)
        updates["aadhar_last4"] = cleaned_aadhaar[-4:]

    user_repo.update_user(db, current_user.id, **updates)
    audit_service.log(
        db,
        "staff.self_face_enroll",
        actor_user_id=current_user.id,
        entity_type="user",
        entity_id=current_user.id,
        after={"face_registered": True, "employee_code": emp_code},
    )
    db.commit()

    try:
        body = json.loads(resp.body.decode("utf-8")) if getattr(resp, "body", None) else {}
    except Exception:
        body = {}
    body["face_registered"] = True
    body["employee_code"] = emp_code
    return Response(content=json.dumps(body), status_code=resp.status_code, media_type="application/json")


# 5. List All Biometric Enrolled PathLab Staff (Admin only)
@router.get("/staff")
async def list_staff(admin=Depends(require_admin)):
    return await _proxy_json("GET", "/api/v1/staff")


# 6. Update / Delete PathLab Staff in Markify (Admin only)
@router.put("/staff/{staff_id}")
async def update_staff(
    staff_id: int = Path(..., ge=1),
    data: dict = Body(...),
    admin=Depends(require_admin),
):
    return await _proxy_json("PUT", f"/api/v1/staff/{staff_id}", json_body=data)


@router.delete("/staff/{staff_id}")
async def delete_staff(
    staff_id: int = Path(..., ge=1),
    emp_code: Optional[str] = Query(None),
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    resp = await _proxy_json("DELETE", f"/api/v1/staff/{staff_id}")
    if resp.status_code < 400 and emp_code:
        try:
            from backend.app.models.user import User
            u = db.query(User).filter(User.staff_code == emp_code).first()
            if u:
                user_repo.update_user(db, u.id, face_registered=False)
                audit_service.log(
                    db,
                    "staff.face_unenroll",
                    actor_user_id=admin.id,
                    entity_type="user",
                    entity_id=u.id,
                    after={"face_registered": False, "employee_code": emp_code},
                )
                db.commit()
        except Exception as sync_err:
            logger.warning("Failed to sync face_registered=False for %s: %s", emp_code, sync_err)
    return resp


# 7. Real-Time Attendance Records (Admin only)
@router.get("/records")
async def get_attendance_records(
    date: Optional[str] = Query(None),
    emp_id: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    limit: Optional[int] = Query(None, ge=1, le=1000),
    admin=Depends(require_admin),
):
    params = {
        k: v
        for k, v in {"date": date, "emp_id": emp_id, "start": start, "end": end, "limit": limit}.items()
        if v is not None and v != ""
    }
    return await _proxy_json("GET", "/api/v1/attendance", params=params)


# 8. Real-Time Dashboard Stats + Live Activity + Trend + Analytics (Admin only)
@router.get("/dashboard")
async def get_dashboard_stats(admin=Depends(require_admin)):
    return await _proxy_json("GET", "/api/v1/reports/dashboard")


@router.get("/activity")
async def get_recent_activity(
    limit: int = Query(10, ge=1, le=50),
    admin=Depends(require_admin),
):
    return await _proxy_json("GET", "/api/v1/reports/activity", params={"limit": limit})


@router.get("/trend")
async def get_7day_trend(admin=Depends(require_admin)):
    return await _proxy_json("GET", "/api/v1/reports/trend")


@router.get("/analytics")
async def get_analytics(admin=Depends(require_admin)):
    return await _proxy_json("GET", "/api/v1/reports/analytics")


# 9. Export CSV / PDF directly from Markify (Admin only)
@router.get("/export/csv")
async def export_csv(
    date: Optional[str] = Query(None),
    admin=Depends(require_admin),
):
    params = {"date": date} if date else None
    return await _proxy_binary(
        "/api/v1/reports/csv",
        media_type="text/csv",
        filename="pathlab_attendance.csv",
        params=params,
    )


@router.get("/export/pdf")
async def export_pdf(
    date: Optional[str] = Query(None),
    emp_id: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    end: Optional[str] = Query(None),
    admin=Depends(require_admin),
):
    params = {
        k: v
        for k, v in {"date": date, "emp_id": emp_id, "start": start, "end": end}.items()
        if v is not None and v != ""
    }
    return await _proxy_binary(
        "/api/v1/reports/pdf",
        media_type="application/pdf",
        filename="pathlab_attendance.pdf",
        params=params or None,
    )
