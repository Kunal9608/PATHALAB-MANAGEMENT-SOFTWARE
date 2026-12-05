"""Report service — upload, digital signature, verification hash."""
import hashlib
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy.orm import Session, joinedload

from backend.app.models.report import Report
from backend.app.models.patient import Patient, PatientStatusEnum
from backend.app.repositories import patient_repo
from backend.app.services import audit_service, notification_service

REPORTS_DIR = Path("uploads/reports")
REPORTS_DIR.mkdir(parents=True, exist_ok=True)


def assert_patient_not_cancelled(patient: Patient, action: str = "enter results or release reports") -> None:
    """Block any result entry, report upload, download, or release when a patient order is cancelled."""
    status_val = patient.status.value if hasattr(patient.status, "value") else str(patient.status or "")
    if status_val == "cancelled":
        reason = getattr(patient, "refund_reason", None)
        reason_note = f" ({reason})" if reason else ""
        raise ValueError(
            f"Cannot {action}: patient order is cancelled & refunded{reason_note}."
        )


def generate_safe_filename(original_filename: str, prefix: str) -> str:
    import re
    import os
    import uuid
    orig_base, orig_ext = os.path.splitext(original_filename)
    sanitized_base = re.sub(r'[^a-zA-Z0-9_-]', '_', orig_base)
    return f"{prefix}_{uuid.uuid4().hex[:8]}_{sanitized_base}{orig_ext}"


def upload_report(db: Session, patient_id: uuid.UUID, file_bytes: bytes,
                  filename: str, uploader_id: uuid.UUID, background_tasks,
                  reason: Optional[str] = None, force: bool = False, source: str = "manual",
                  partial_release: bool = False) -> dict:
    """
    FR-7.1 — Upload report PDF with storage/quarantine I/O executed OUTSIDE row lock.
    Acquires short patient row lock only for version allocation & transactional state updates.
    """
    from backend.app.core.upload_security import (
        stage_file_in_quarantine,
        promote_quarantined_file,
        cleanup_quarantined_file,
    )
    from backend.app.core.storage import delete_file_object
    from backend.app.services import background_jobs

    # 1. Unlocked pre-checks + SHA-256 verification before external storage I/O
    patient_preview = db.query(Patient).filter(Patient.id == patient_id, Patient.deleted_at.is_(None)).first()
    if not patient_preview:
        raise ValueError("Patient not found")
    assert_patient_not_cancelled(patient_preview, "upload report")

    verification_hash = hashlib.sha256(file_bytes).hexdigest()

    if not force:
        existing = db.query(Report).options(joinedload(Report.uploader)).filter(
            Report.patient_id == patient_id,
            Report.verification_hash == verification_hash
        ).first()
        if existing:
            uploader_name = existing.uploader.name if existing.uploader else "Unknown"
            raise ValueError(f"DUPLICATE_REPORT:An identical report was already uploaded as Version {existing.version} by {uploader_name}.")

    # Release any implicit read transaction before quarantine & S3 object promotion
    db.rollback()

    # 2. Private Quarantine Staging + Canonical Promotion OUTSIDE any database lock!
    upload_id = uuid.uuid4().hex
    quarantine_path = stage_file_in_quarantine(file_bytes, upload_id=upload_id, context="reports")
    safe_filename = generate_safe_filename(filename, f"{patient_preview.patient_code}_{upload_id[:6]}")
    db_file_path = None

    try:
        db_file_path = promote_quarantined_file(
            quarantine_path=quarantine_path,
            target_folder="reports",
            target_filename=safe_filename,
            expected_sha256=verification_hash,
            content_type="application/pdf"
        )
    except Exception:
        cleanup_quarantined_file(quarantine_path)
        raise

    # 3. Short transactional lock ONLY for database version numbering, insert & durable notification job
    try:
        patient_q = db.query(Patient).filter(Patient.id == patient_id, Patient.deleted_at.is_(None))
        try:
            patient = patient_q.with_for_update().first()
        except Exception:
            patient = patient_q.first()
        if not patient:
            raise ValueError("Patient not found")
        assert_patient_not_cancelled(patient, "upload report")

        if not force:
            existing_locked = db.query(Report).options(joinedload(Report.uploader)).filter(
                Report.patient_id == patient_id,
                Report.verification_hash == verification_hash
            ).first()
            if existing_locked:
                uploader_name = existing_locked.uploader.name if existing_locked.uploader else "Unknown"
                raise ValueError(
                    f"DUPLICATE_REPORT:An identical report was already uploaded as Version {existing_locked.version} by {uploader_name}."
                )

        db.query(Report).filter(Report.patient_id == patient_id).update({"is_latest": False})
        max_ver = (
            db.query(Report.version)
            .filter(Report.patient_id == patient_id)
            .order_by(Report.version.desc())
            .limit(1)
            .scalar()
            or 0
        )
        version = int(max_ver) + 1

        report = Report(
            patient_id=patient_id,
            file_path=db_file_path,
            original_filename=filename,
            signed=False,
            verification_hash=verification_hash,
            version=version,
            source=source,
            uploaded_by=uploader_id,
            is_latest=True,
        )
        db.add(report)
        db.flush()

        if partial_release and patient.status == PatientStatusEnum.report_ready:
            target_status = PatientStatusEnum.report_ready
        else:
            target_status = PatientStatusEnum.partial_release if partial_release else PatientStatusEnum.report_ready
        patient_repo.update_patient(db, patient_id, status=target_status)

        from backend.app.models.patient_status_history import PatientStatusHistory
        history = PatientStatusHistory(
            patient_id=patient_id,
            status=target_status.value if hasattr(target_status, 'value') else str(target_status),
            updated_by=uploader_id,
            extra_info={"version": version, "filename": filename, "reason": reason}
        )
        db.add(history)

        audit_service.log(db, "report.upload", actor_user_id=uploader_id,
                          entity_type="report", entity_id=report.id,
                          after={"patient_code": patient.patient_code, "version": version})

        from backend.app.config import settings
        recipient = settings.MAIL_FROM or settings.MAIL_USERNAME or "lab@akriti.com"
        attachment_name = f"report_{patient.patient_code}.pdf"
        reg_date_str = (
            patient.sample_date.strftime("%d %b %Y") if patient.sample_date
            else (patient.created_at.strftime("%d %b %Y") if getattr(patient, "created_at", None) else "")
        )
        background_jobs.enqueue_job(
            db,
            "notify_report_ready",
            {
                "recipient": recipient,
                "patient_name": patient.name,
                "patient_code": patient.patient_code,
                "age": patient.age,
                "registered_date": reg_date_str,
                "due_amount": float(getattr(patient, "amount_due", 0) or 0),
                "file_path": db_file_path,
                "attachment_name": attachment_name,
                "mobile": patient.mobile,
                "report_id": str(report.id),
            },
            idempotency_key=f"notify_report_ready:{report.id}",
        )

        db.commit()
        background_jobs.notify_jobs_worker()
    except Exception as exc:
        db.rollback()
        cleanup_quarantined_file(quarantine_path)
        if db_file_path:
            delete_file_object(db_file_path)
        raise exc

    try:
        from backend.app.core import copilot_cache
        copilot_cache.invalidate_patient_sync(str(patient.patient_code))
    except Exception:
        pass

    if background_tasks is not None:
        background_tasks.add_task(background_jobs.process_pending_jobs, 5)

    return {
        "id": str(report.id),
        "patient_code": patient.patient_code,
        "version": version,
        "verification_hash": verification_hash,
        "uploaded_at": report.uploaded_at.isoformat(),
    }


def get_patient_reports(db: Session, patient_id: uuid.UUID) -> list:
    reports = (
        db.query(Report)
        .options(joinedload(Report.uploader))
        .filter(Report.patient_id == patient_id)
        .order_by(Report.version.desc())
        .all()
    )
    return [
        {
            "id": str(r.id),
            "version": r.version,
            "filename": r.original_filename,
            "signed": r.signed,
            "verification_hash": r.verification_hash,
            "is_latest": r.is_latest,
            "source": getattr(r, "source", "manual") or "manual",
            "uploaded_at": r.uploaded_at.isoformat() if r.uploaded_at else None,
            "uploaded_by_name": r.uploader.name if r.uploader else "Unknown",
        }
        for r in reports
    ]


def verify_report(db: Session, report_id: uuid.UUID, short_hash: Optional[str] = None) -> dict:
    """Public verification endpoint — requires exact full hash or high-entropy verification token."""
    import hmac
    if not short_hash or len(short_hash.strip()) < 16:
        return {
            "verified": False,
            "message": "Verification requires a valid 16+ character hash token"
        }

    clean_token = short_hash.strip().lower()
    report = db.query(Report).filter(Report.id == report_id).first()
    if not report or not report.verification_hash:
        return {"verified": False, "message": "Report record or verification hash not found"}

    expected_hash = report.verification_hash.lower()
    matches = False
    if len(clean_token) == len(expected_hash):
        matches = hmac.compare_digest(clean_token, expected_hash)
    elif len(clean_token) >= 32 and expected_hash.startswith(clean_token):
        matches = hmac.compare_digest(clean_token, expected_hash[:len(clean_token)])

    if not matches:
        return {"verified": False, "message": "Invalid verification token — authenticity cannot be confirmed"}

    from backend.app.core.lab_settings import get_effective_lab_settings
    lab_name = get_effective_lab_settings().get("lab_name") or "PATHLAB"
    return {
        "verified": True,
        "report_version": report.version,
        "issued_on": report.uploaded_at.strftime("%d %B %Y") if report.uploaded_at else "Unknown",
        "message": f"Verified authentic — officially issued by {lab_name}",
    }


def generate_and_save_structured_report(db: Session, patient_id: uuid.UUID, uploader_id: uuid.UUID, test_notes_map: Optional[dict] = None, partial_release: bool = False, letterhead_mode: bool = False) -> dict:
    """Generate official PDF from entered patient_test_results and save as new version with source='auto'."""
    from backend.app.models.patient_test_result import PatientTestResult
    from backend.app.services.structured_report_pdf import generate_structured_report_pdf

    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise ValueError("Patient not found")
    assert_patient_not_cancelled(patient, "generate structured report")

    if not test_notes_map:
        test_notes_map = {}

    from collections import defaultdict
    
    # Eagerly load all test results and their parameters in a single query (fixes N+1)
    all_results = db.query(PatientTestResult).options(
        joinedload(PatientTestResult.parameter)
    ).filter(
        PatientTestResult.patient_id == patient_id
    ).all()
    
    results_by_test = defaultdict(list)
    for r in all_results:
        results_by_test[r.test_id].append(r)

    booked_tests_data = []
    for pt in patient.patient_tests:
        test_obj = pt.test
        if not test_obj:
            continue

        results = results_by_test.get(test_obj.id, [])
        if not results:
            continue

        params_list = []
        fallback_notes = []
        for r in results:
            param = r.parameter
            if not param:
                continue
            if getattr(r, "interpretation_note", None):
                n_txt = str(r.interpretation_note).strip()
                if n_txt and n_txt not in fallback_notes:
                    fallback_notes.append(n_txt)
            ref_str = param.reference_text
            if not ref_str and param.reference_low is not None and param.reference_high is not None:
                ref_str = f"{param.reference_low} - {param.reference_high}"
            params_list.append({
                "name": param.parameter_name,
                "value": r.entered_value,
                "unit": param.unit or "",
                "reference": ref_str or "",
                "is_abnormal": r.is_abnormal,
                "display_order": param.display_order
            })

        if not params_list:
            continue
        params_list.sort(key=lambda x: x["display_order"])
        note_text = (test_notes_map.get(str(test_obj.id)) or "").strip() or " | ".join(fallback_notes)
        booked_tests_data.append({
            "test_name": test_obj.name,
            "interpretation_note": note_text,
            "parameters": params_list
        })

    pdf_bytes = generate_structured_report_pdf(patient, booked_tests_data, letterhead_mode=letterhead_mode)
    filename = f"Report_{patient.patient_code}_Structured.pdf"

    # Use a dummy BackgroundTasks instance that delegates to a background thread
    class DummyBackgroundTasks:
        def add_task(self, func, *args, **kwargs):
            import threading
            def _run():
                try:
                    func(*args, **kwargs)
                except Exception as e:
                    import logging
                    logging.getLogger("akriti.reports").error(f"Failed notification dispatch: {e}")
            threading.Thread(target=_run, daemon=True).start()

    return upload_report(
        db, patient_id, pdf_bytes, filename, uploader_id, DummyBackgroundTasks(),
        reason="Automated structured report generation", force=True, source="auto", partial_release=partial_release
    )


def generate_patient_report_pdf_bytes(db: Session, patient_id: uuid.UUID, letterhead_mode: bool = False) -> bytes:
    """Generate official PDF bytes for patient on-the-fly. If letterhead_mode=True, includes digital lab header (for WhatsApp)."""
    from backend.app.models.patient_test_result import PatientTestResult
    from backend.app.services.structured_report_pdf import generate_structured_report_pdf
    from collections import defaultdict
    from sqlalchemy.orm import joinedload

    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise ValueError("Patient not found")
    assert_patient_not_cancelled(patient, "generate structured report")

    all_results = db.query(PatientTestResult).options(
        joinedload(PatientTestResult.parameter)
    ).filter(
        PatientTestResult.patient_id == patient_id
    ).all()

    results_by_test = defaultdict(list)
    for r in all_results:
        results_by_test[r.test_id].append(r)

    latest_rep = next((r for r in (patient.reports or []) if getattr(r, "is_latest", False)), None)
    ver_hash = (latest_rep.verification_hash or "") if latest_rep else ""

    booked_tests_data = []
    for pt in (patient.patient_tests or []):
        test_obj = pt.test
        if not test_obj:
            continue

        results = results_by_test.get(test_obj.id, [])
        if not results:
            continue
        params_list = []
        notes_list = []
        for r in results:
            param = r.parameter
            if not param:
                continue
            if getattr(r, "interpretation_note", None):
                n_txt = str(r.interpretation_note).strip()
                if n_txt and n_txt not in notes_list:
                    notes_list.append(n_txt)
            ref_str = param.reference_text
            if not ref_str and param.reference_low is not None and param.reference_high is not None:
                ref_str = f"{param.reference_low} - {param.reference_high}"
            params_list.append({
                "name": param.parameter_name,
                "value": r.entered_value,
                "unit": param.unit or "",
                "reference": ref_str or "",
                "is_abnormal": r.is_abnormal,
                "display_order": param.display_order
            })

        if not params_list:
            continue
        params_list.sort(key=lambda x: x["display_order"])
        booked_tests_data.append({
            "test_name": test_obj.name,
            "interpretation_note": " | ".join(notes_list),
            "parameters": params_list
        })

    return generate_structured_report_pdf(
        patient,
        booked_tests_data,
        verification_hash=ver_hash,
        letterhead_mode=letterhead_mode,
    )

