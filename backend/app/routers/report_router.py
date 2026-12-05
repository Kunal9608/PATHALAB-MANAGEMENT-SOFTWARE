"""Report router."""
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, BackgroundTasks, Form, Query, Body, Request
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from pathlib import Path
from typing import Optional, Any, List, Dict
import uuid
import os
import logging

from backend.app.core.db import get_db
from backend.app.dependencies import get_current_user, check_patient_access, get_client_ip
from backend.app.services import report_service, audit_service
from starlette.concurrency import run_in_threadpool

logger = logging.getLogger("akriti.reports")
router = APIRouter(prefix="/reports", tags=["reports"])


@router.post("/{patient_id}", status_code=201)
def upload_report(
    patient_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    reason: Optional[str] = Form(None),
    force: bool = Query(False),
    partial_release: bool = Query(False),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    FR-7.1 — Universal Secure Patient Diagnostic Report Upload.
    Enforces:
    1. Role gate (Admin/Staff only)
    2. Patient relation & ownership authorization (anti-IDOR)
    3. Stream bounded read (DoS defense)
    4. Universal multi-layer file security pipeline (magic bytes, exploit inspection, anti-malware)
    5. Conversion of clinical images to strictly validated PDF
    6. Quarantine staging & atomic promotion with exact SHA-256 verification
    """
    from backend.app.models.user import RoleEnum
    if current_user.role not in (RoleEnum.admin, RoleEnum.staff):
        raise HTTPException(
            status_code=403,
            detail="Only laboratory staff and administrators are authorized to upload diagnostic reports"
        )

    # 1. Authorize patient access before processing file
    from backend.app.repositories import patient_repo
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "upload report")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    filename_lower = (file.filename or "").lower()
    image_exts = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif")
    allowed_extensions = (".pdf",) + image_exts
    max_report_size = 3 * 1024 * 1024  # 3MB limit for report uploads

    # 2. Read file bytes synchronously with strict streaming bound
    from backend.app.core.upload_security import (
        read_sync_file_bounded,
        execute_secure_upload_pipeline,
        validate_pdf_structure
    )
    try:
        file_bytes = read_sync_file_bounded(file.file, max_size=max_report_size)
        pipeline_result = execute_secure_upload_pipeline(
            file_bytes=file_bytes,
            original_filename=file.filename,
            allowed_extensions=allowed_extensions,
            max_size=max_report_size,
            context="patient_report"
        )
        sanitized_filename = pipeline_result.sanitized_filename
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # 3. Convert any image format to PDF and validate structural integrity of generated PDF
    if any(sanitized_filename.lower().endswith(ext) for ext in image_exts):
        from PIL import Image
        import io

        def _convert_to_pdf(f_bytes):
            img = Image.open(io.BytesIO(f_bytes))
            try:
                img.seek(0)
            except (EOFError, AttributeError):
                pass
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")

            # Compress to ensure PDF stays under 2.5MB
            max_dim = 1200
            if img.width > max_dim or img.height > max_dim:
                img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

            pdf_io = io.BytesIO()
            img.save(pdf_io, format="PDF", resolution=72.0)
            output_bytes = pdf_io.getvalue()

            if len(output_bytes) > 2.5 * 1024 * 1024:
                img.thumbnail((800, 800), Image.Resampling.LANCZOS)
                pdf_io = io.BytesIO()
                img.save(pdf_io, format="PDF", resolution=72.0)
                output_bytes = pdf_io.getvalue()

            return output_bytes

        try:
            file_bytes = _convert_to_pdf(file_bytes)
            # Validate output PDF structure
            validate_pdf_structure(file_bytes)
            base_name = os.path.splitext(sanitized_filename)[0]
            sanitized_filename = f"{base_name}.pdf"
        except Exception as e:
            raise HTTPException(
                status_code=400,
                detail=f"Failed to convert image to PDF safely: {str(e)}"
            )

    try:
        return report_service.upload_report(
            db, patient_id, file_bytes, sanitized_filename, current_user.id, background_tasks,
            reason=reason, force=force, partial_release=partial_release
        )
    except ValueError as e:
        msg = str(e)
        if msg.startswith("DUPLICATE_REPORT:"):
            raise HTTPException(status_code=409, detail=msg.split(":", 1)[1])
        raise HTTPException(status_code=400, detail=msg)




@router.get("/{patient_id}")
def list_reports(patient_id: uuid.UUID, current_user=Depends(get_current_user),
                 db: Session = Depends(get_db)):
    from backend.app.repositories import patient_repo
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    return report_service.get_patient_reports(db, patient_id)


@router.get("/download/{report_id}")
def download_report(report_id: uuid.UUID,
                    request: Request = None,
                    action: str = Query("view"),
                    current_user=Depends(get_current_user),
                    db: Session = Depends(get_db)):
    from backend.app.models.report import Report
    from backend.app.repositories import patient_repo

    report = db.query(Report).filter(Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    
    # Enforce patient authorization immediately to prevent IDOR / BOLA
    patient = patient_repo.get_by_id(db, report.patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "view, print, or download report")
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    # Immutable Audit Log: track who (staff/admin), when, and which patient's report was viewed/printed/downloaded
    client_ip = get_client_ip(request) if request else "127.0.0.1"
    log_action = "report.download" if action == "download" else ("report.print" if action == "print" else "report.view")
    audit_service.log(
        db,
        action=log_action,
        actor_user_id=current_user.id,
        entity_type="report",
        entity_id=report.id,
        after={
            "action": action,
            "patient_id": str(patient.id),
            "patient_code": patient.patient_code,
            "patient_name": patient.name,
            "report_id": str(report.id),
            "filename": report.original_filename or "report.pdf",
            "actor_name": getattr(current_user, "name", None),
            "actor_email": getattr(current_user, "email", None),
            "actor_role": current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
        },
        ip_address=client_ip
    )
    db.commit()
    from fastapi.responses import Response, FileResponse
    
    disposition = "attachment" if action == "download" else "inline"
    raw_name = (report.original_filename or "report.pdf").replace('"', "").replace("\r", "").replace("\n", "")
    filename = os.path.basename(raw_name.replace("\\", "/")) or "report.pdf"
    
    headers = {
        "Content-Disposition": f"{disposition}; filename=\"{filename}\"",
        "Content-Type": "application/pdf",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none';",
        "X-Frame-Options": "DENY",
        "Cache-Control": "private, no-cache, no-store, must-revalidate",
        "Pragma": "no-cache",
    }

    from backend.app.core.storage import download_file_bytes
    try:
        content_bytes = download_file_bytes(report.file_path)
        return Response(content=content_bytes, media_type="application/pdf", headers=headers)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Report file not found")
    except Exception as e:
        logger.error(f"Error retrieving report file: {e}")
        raise HTTPException(status_code=500, detail="Error retrieving report file")



@router.post("/{report_id}/log-action")
def log_report_action(
    report_id: uuid.UUID,
    request: Request = None,
    payload: Dict[str, Any] = Body(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Explicitly audit log a client-side action (e.g. 'print', 'download') on a report."""
    from backend.app.models.report import Report
    from backend.app.repositories import patient_repo

    report = db.query(Report).filter(Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    patient = patient_repo.get_by_id(db, report.patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "view, print, or download report")
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    action_type = str(payload.get("action", "print") or "print").lower().strip()
    if action_type not in ("view", "print", "download"):
        raise HTTPException(status_code=400, detail="Invalid report action")
    log_action = f"report.{action_type}"
    client_ip = get_client_ip(request) if request else "127.0.0.1"
    audit_service.log(
        db,
        action=log_action,
        actor_user_id=current_user.id,
        entity_type="report",
        entity_id=report.id,
        after={
            "action": action_type,
            "patient_id": str(patient.id),
            "patient_code": patient.patient_code,
            "patient_name": patient.name,
            "report_id": str(report.id),
            "filename": report.original_filename or "report.pdf",
            "actor_name": getattr(current_user, "name", None),
            "actor_email": getattr(current_user, "email", None),
            "actor_role": current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
        },
        ip_address=client_ip
    )
    db.commit()
    return {"status": "ok", "action": log_action}


from backend.app.core.limiter import limiter


@router.get("/verify/{report_id}")
@limiter.limit("20/minute")
def verify_report(request: Request, report_id: uuid.UUID, h: Optional[str] = Query(None, description="Verification hash token"), db: Session = Depends(get_db)):
    """Public verification endpoint — rate limited, requires hash token."""
    return report_service.verify_report(db, report_id, h)


@router.get("/{patient_id}/test-parameters")
def get_patient_booked_test_parameters(
    patient_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Fetch all test parameter definitions for tests booked by this patient."""
    from backend.app.repositories import patient_repo, test_parameter_repo
    from backend.app.schemas.test_parameter import TestParameterResponse
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "upload report")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    grouped_params = []
    for pt in patient.patient_tests:
        test_obj = pt.test
        if not test_obj:
            continue
        params = test_parameter_repo.get_by_test_id(db, test_obj.id)
        grouped_params.append({
            "test_id": str(test_obj.id),
            "test_name": test_obj.name,
            "test_code": getattr(test_obj, "test_code", None) or "",
            "parameters": [TestParameterResponse.model_validate(p) for p in params]
        })
    return grouped_params


@router.get("/{patient_id}/test-results")
def get_patient_test_results(
    patient_id: uuid.UUID,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_user),
):
    """Fetch previously saved structured test results for this patient."""
    from backend.app.repositories import patient_repo, test_parameter_repo
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "upload report")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    results = test_parameter_repo.get_patient_test_results(db, patient_id)
    return [
        {
            "id": str(r.id),
            "patient_id": str(r.patient_id),
            "test_id": str(r.test_id),
            "parameter_id": str(r.parameter_id),
            "entered_value": r.entered_value,
            "is_abnormal": r.is_abnormal,
            "interpretation_note": r.interpretation_note,
            "entered_by": str(r.entered_by),
            "entered_at": r.entered_at.isoformat() if r.entered_at else None,
        }
        for r in results
    ]


@router.post("/{patient_id}/test-attachment/{test_id}")
async def upload_test_attachment(
    patient_id: uuid.UUID,
    test_id: uuid.UUID,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Upload an image or PDF attachment (e.g., X-Ray, USG, ECG scan) for a specific test during result entry.
    Enforces role authorization, patient access, quarantine staging, and exact-object promotion.
    """
    from backend.app.models.user import RoleEnum
    if current_user.role not in (RoleEnum.admin, RoleEnum.staff):
        raise HTTPException(
            status_code=403,
            detail="Only laboratory staff and administrators are authorized to upload test attachments"
        )

    from backend.app.repositories import patient_repo
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "upload report")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Verify test_id belongs to patient's booked tests then release DB connection BEFORE async file/S3 I/O
    booked_test_ids = {pt.test_id for pt in (patient.patient_tests or [])}
    if test_id not in booked_test_ids:
        raise HTTPException(status_code=400, detail="Test ID is not booked for this patient.")
    patient_code = patient.patient_code
    db.close()

    from backend.app.core.upload_security import (
        read_upload_file_bounded,
        execute_secure_upload_pipeline,
        stage_file_in_quarantine,
        promote_quarantined_file,
        cleanup_quarantined_file
    )
    max_att_size = 15 * 1024 * 1024  # 15MB limit
    allowed_att_extensions = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tiff", ".tif")

    try:
        file_bytes = await read_upload_file_bounded(file, max_size=max_att_size)
        pipeline_result = await run_in_threadpool(
            execute_secure_upload_pipeline,
            file_bytes=file_bytes,
            original_filename=file.filename or "attachment",
            allowed_extensions=allowed_att_extensions,
            max_size=max_att_size,
            context="test_attachment",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    upload_id = uuid.uuid4().hex
    quarantine_path = await run_in_threadpool(
        stage_file_in_quarantine, file_bytes, upload_id=upload_id, context="attachments"
    )

    safe_name = report_service.generate_safe_filename(
        pipeline_result.sanitized_filename,
        f"{patient_code}_{test_id.hex[:8]}"
    )

    try:
        db_file_path = await run_in_threadpool(
            promote_quarantined_file,
            quarantine_path=quarantine_path,
            target_folder="attachments",
            target_filename=safe_name,
            expected_sha256=pipeline_result.sha256_hash,
            content_type=pipeline_result.detected_mime,
        )
    except Exception as e:
        await run_in_threadpool(cleanup_quarantined_file, quarantine_path)
        logger.error(f"Failed to process and promote test attachment: {e}")
        raise HTTPException(status_code=500, detail="Failed to safely store attachment")

    return {
        "status": "success",
        "attachment_path": db_file_path,
        "filename": pipeline_result.sanitized_filename
    }


@router.post("/{patient_id}/entry")
def submit_report_entry(
    patient_id: uuid.UUID,
    payload: Any = Body(...),
    partial_release: bool = Query(False),
    background_tasks: BackgroundTasks = None,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """FR-2.2 (§2.4) — Submit structured test results and queue automated PDF generation."""
    from backend.app.repositories import patient_repo
    from backend.app.services import test_parameter_service
    from backend.app.schemas.report_entry import ReportEntrySubmit

    if background_tasks is None:
        from fastapi import BackgroundTasks
        background_tasks = BackgroundTasks()

    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "upload report")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Parse payload
    if isinstance(payload, dict):
        submit_data = ReportEntrySubmit.model_validate(payload)
    else:
        submit_data = payload

    try:
        return test_parameter_service.submit_report_entry(
            db, patient_id, submit_data, current_user.id, background_tasks, partial_release=partial_release, letterhead_mode=submit_data.letterhead_mode
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{report_id}/send-whatsapp")
def send_report_whatsapp(
    report_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Release and deliver the official PDF report to the patient via WhatsApp."""
    from backend.app.models.report import Report
    from backend.app.repositories import patient_repo
    from backend.app.services import notification_service
    from backend.app.config import settings

    report = db.query(Report).filter(Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    patient = patient_repo.get_by_id(db, report.patient_id)
    if not patient:
        raise HTTPException(status_code=404, detail="Patient not found")
    check_patient_access(current_user, patient)
    try:
        report_service.assert_patient_not_cancelled(patient, "view, print, or download report")
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    if not patient.mobile:
        raise HTTPException(status_code=400, detail="Patient has no registered mobile number")

    file_bytes = None
    is_auto_report = getattr(report, "source", "manual") == "auto"
    if is_auto_report:
        # For auto-generated digital reports, render official PDF with complete pathology lab header/letterhead
        try:
            from backend.app.services.report_service import generate_patient_report_pdf_bytes
            file_bytes = generate_patient_report_pdf_bytes(db, patient.id, letterhead_mode=True)
        except Exception as e:
            logger.warning(f"On-the-fly letterhead PDF generation skipped/failed ({e}), falling back to stored report.")

    if not file_bytes:
        from backend.app.core.storage import download_file_bytes
        try:
            file_bytes = download_file_bytes(report.file_path)
        except Exception as e:
            if not is_auto_report:
                try:
                    from backend.app.services.report_service import generate_patient_report_pdf_bytes
                    file_bytes = generate_patient_report_pdf_bytes(db, patient.id, letterhead_mode=True)
                except Exception:
                    file_bytes = None
            if not file_bytes:
                raise HTTPException(status_code=404, detail="Report file could not be retrieved")

    if not file_bytes:
        raise HTTPException(status_code=400, detail="Unable to retrieve report document bytes")

    filename = report.original_filename or f"Report_{patient.patient_code}.pdf"

    background_tasks.add_task(
        notification_service.notify,
        "report_released",
        patient.mobile,
        {
            "patient_name": patient.name,
            "patient_code": patient.patient_code,
            "attachment_bytes": file_bytes,
            "attachment_name": filename,
            "mobile": patient.mobile,
            "idempotency_key": f"report_manual:{report.id}:{uuid.uuid4().hex[:8]}",
        }
    )

    audit_service.log(
        db,
        action="report.release_whatsapp",
        actor_user_id=current_user.id,
        entity_type="report",
        entity_id=report.id,
        after={
            "patient_id": str(patient.id),
            "patient_code": patient.patient_code,
            "mobile": patient.mobile,
            "report_id": str(report.id),
            "filename": filename
        }
    )
    db.commit()

    return {
        "success": True,
        "message": f"Report PDF dispatched to patient WhatsApp (+91 {patient.mobile}) successfully."
    }

