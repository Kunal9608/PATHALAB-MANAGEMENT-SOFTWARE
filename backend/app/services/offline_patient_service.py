"""Offline patient service — durable queue, state machine, idempotency, independent processing, and user isolation."""
import uuid
import json
import logging
import re
from datetime import datetime, timezone, timedelta, date
from typing import Optional, Dict, Any, List

from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import or_, and_, desc

from backend.app.models.cached_patient_registration import CachedPatientRegistration
from backend.app.models.patient import Patient
from backend.app.models.user import User
from backend.app.schemas.patient import PatientCreate
from backend.app.services import patient_service, audit_service
from backend.app.core.redis_client import get_redis

logger = logging.getLogger("akriti.offline_sync")

MAX_RETRIES = 5
_SAFE_TEMP_REF_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
_MAX_OFFLINE_PAYLOAD_BYTES = 32 * 1024
_ALLOWED_OFFLINE_PATIENT_FIELDS = frozenset({
    "name", "mobile", "age", "age_unit", "gender", "address", "email",
    "doctor_id", "test_ids", "sample_date", "sample_time", "total_amount",
    "discount_amount", "amount_paid", "payment_mode", "payment_attempt_id",
    "registration_draft_id", "force_duplicate", "duplicate_override_reason",
    "notes", "franchise_name", "franchise_other",
})


def generate_temp_ref_id() -> str:
    """Generate a clean, unambiguous temporary reference ID for offline registrations."""
    now_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    random_suffix = uuid.uuid4().hex[:6].upper()
    return f"TMP-{now_str}-{random_suffix}"


def sanitize_error_message(exc: Exception) -> str:
    """
    Sanitize internal exceptions to prevent exposing raw SQL, stack traces,
    passwords, tokens, or sensitive patient data in the UI.
    Categorizes into safe, actionable diagnostic reasons.
    """
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            if detail.get("code") == "DUPLICATE_PATIENT":
                return detail.get("message") or "Duplicate patient detected: A registration with this mobile number already exists."
            return detail.get("message") or str(detail)
        return str(detail)

    err_str = str(exc)
    err_lower = err_str.lower()

    if "could not connect" in err_lower or "connection refused" in err_lower or "operationalerror" in err_lower:
        return "Database connection temporarily unavailable. Safe to retry."
    if "duplicate" in err_lower or "unique constraint" in err_lower:
        return "Duplicate patient record detected. Please verify patient identity."
    if "foreign key" in err_lower or "tests not found" in err_lower:
        return "Validation failure: Referenced test or doctor record is invalid or inactive."
    if "valueerror" in err_lower or "discount" in err_lower or "amount" in err_lower or "age" in err_lower:
        # Extract clean value error message if possible
        clean_msg = err_str.replace("ValueError:", "").strip()
        return f"Validation failure: {clean_msg}"
    if "redis" in err_lower:
        return "Queue storage error: Redis unavailable. Saved to durable offline fallback."

    return "Server rejected registration request. Safe to retry."


def enqueue_offline_patient(
    db: Session,
    patient_data: Dict[str, Any],
    current_user: User,
    idempotency_key: Optional[str] = None,
    temp_ref_id: Optional[str] = None,
) -> CachedPatientRegistration:
    """
    Store registration in durable PostgreSQL table with an immutable, server-derived owner.
    Guarantees no data loss even if Redis is completely unavailable or offline.
    """
    if not idempotency_key:
        idempotency_key = f"idem-{uuid.uuid4()}"
    if not temp_ref_id:
        temp_ref_id = generate_temp_ref_id()
    elif not _SAFE_TEMP_REF_RE.fullmatch(str(temp_ref_id)):
        raise HTTPException(status_code=400, detail="Invalid temp_ref_id format")

    if not isinstance(patient_data, dict):
        raise HTTPException(status_code=400, detail="Invalid patient_data payload")
    sanitized_data = {k: v for k, v in patient_data.items() if k in _ALLOWED_OFFLINE_PATIENT_FIELDS}
    if len(json.dumps(sanitized_data, default=str)) > _MAX_OFFLINE_PAYLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Offline patient payload too large")
    patient_data = sanitized_data

    # Check for existing registration with same idempotency key
    existing = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.idempotency_key == idempotency_key
    ).first()

    if existing:
        # Strict ownership verification on existing record
        if existing.owner_id != current_user.id:
            raise HTTPException(status_code=403, detail="Idempotency key belongs to another user")
        return existing

    # Deduplicate interrupted/unsaved drafts sharing the same payment_attempt_id or registration_draft_id
    incoming_att_id = str(patient_data.get("payment_attempt_id") or "").strip()
    incoming_draft_id = str(patient_data.get("registration_draft_id") or "").strip()
    if incoming_att_id or incoming_draft_id:
        active_own = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.owner_id == current_user.id,
                CachedPatientRegistration.status.in_(("PENDING", "SYNCING", "FAILED")),
            )
            .order_by(desc(CachedPatientRegistration.created_at))
            .limit(50)
            .all()
        )
        for cand in active_own:
            pdata = dict(cand.patient_data or {})
            cand_att = str(pdata.get("payment_attempt_id") or "").strip()
            cand_draft = str(pdata.get("registration_draft_id") or "").strip()
            if (incoming_att_id and cand_att == incoming_att_id) or (
                incoming_draft_id and cand_draft == incoming_draft_id
            ):
                # Merge richer details without overwriting real inputs with fallback placeholders
                merged = dict(pdata)
                for k, v in patient_data.items():
                    if k == "name" and str(v or "").startswith("Paid Patient (") and merged.get("name"):
                        continue
                    if v is not None and v != "" and v != []:
                        merged[k] = v
                cand.patient_data = merged
                cand.last_attempt_at = datetime.now(timezone.utc)
                db.commit()
                db.refresh(cand)
                return cand

    # Create new cached registration
    cached_record = CachedPatientRegistration(
        temp_ref_id=temp_ref_id,
        idempotency_key=idempotency_key,
        owner_id=current_user.id,
        owner_role=current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role),
        patient_data=patient_data,
        status="PENDING",
        retry_count=0,
    )
    db.add(cached_record)
    db.commit()
    db.refresh(cached_record)

    # Optional Redis queue notification (user-scoped)
    try:
        r = get_redis()
        if r:
            user_queue_key = f"queue:patient_sync:{current_user.id}"
            r.rpush(user_queue_key, str(cached_record.id))
            r.expire(user_queue_key, 86400)
    except Exception as e:
        logger.debug(f"Redis queue notification skipped ({e}); durable PostgreSQL record safely preserved.")

    return cached_record


def mark_as_failed(
    db: Session,
    record: CachedPatientRegistration,
    current_user: User,
    failure_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Preserve an enqueued registration directly in FAILED state for user recovery
    (e.g. online payment succeeded, but user navigated away or network dropped before save).
    """
    if record.owner_id != current_user.id:
        raise HTTPException(status_code=404, detail="Failed cached record not found")

    if record.status == "SUCCESS" and record.permanent_patient_id:
        patient = db.query(Patient).filter(Patient.id == record.permanent_patient_id).first()
        if patient:
            return {
                "status": "SUCCESS",
                "patient_id": str(patient.id),
                "patient_code": patient.patient_code,
                "temp_ref_id": record.temp_ref_id,
                "message": "Patient already synchronized.",
            }

    reason_text = (failure_reason or "Online payment succeeded, but patient registration was not completed.").strip()[:500]
    record.status = "FAILED"
    record.failure_reason = reason_text
    record.last_attempt_at = datetime.now(timezone.utc)

    audit_service.log(
        db, "offline_patient.paid_unsaved_captured",
        actor_user_id=current_user.id,
        entity_type="offline_registration",
        entity_id=record.id,
        after={"temp_ref_id": record.temp_ref_id, "reason": reason_text},
    )
    db.commit()

    return {
        "status": "FAILED",
        "id": str(record.id),
        "temp_ref_id": record.temp_ref_id,
        "failure_reason": record.failure_reason,
    }


def process_single_registration(
    db: Session,
    record: CachedPatientRegistration,
    current_user: User,
) -> Dict[str, Any]:
    """
    Synchronizes a single cached registration independently into PostgreSQL.
    If Patient A succeeds, Patient B fails, Patient C will proceed independently.
    Handles idempotent recovery if PostgreSQL previously committed before a network drop.
    """
    # Verify owner identity
    if record.owner_id != current_user.id:
        raise HTTPException(status_code=404, detail="Failed cached record not found")

    # If already SUCCESS, return committed patient details
    if record.status == "SUCCESS" and record.permanent_patient_id:
        patient = db.query(Patient).filter(Patient.id == record.permanent_patient_id).first()
        if patient:
            return {
                "status": "SUCCESS",
                "patient_id": str(patient.id),
                "patient_code": patient.patient_code,
                "temp_ref_id": record.temp_ref_id,
                "message": "Patient already synchronized.",
            }

    # Atomically claim PENDING / FAILED (or expired SYNCING lease) with fencing claim_token
    now_claim = datetime.now(timezone.utc)
    lease_until = now_claim + timedelta(seconds=90)
    claim_tok = uuid.uuid4().hex
    claimed_row = (
        db.query(CachedPatientRegistration)
        .filter(
            CachedPatientRegistration.id == record.id,
            CachedPatientRegistration.owner_id == current_user.id,
            or_(
                CachedPatientRegistration.status.in_(("PENDING", "FAILED")),
                and_(
                    CachedPatientRegistration.status == "SYNCING",
                    CachedPatientRegistration.lease_expires_at.isnot(None),
                    CachedPatientRegistration.lease_expires_at <= now_claim,
                ),
            ),
        )
        .update(
            {
                "status": "SYNCING",
                "claim_token": claim_tok,
                "lease_expires_at": lease_until,
                "last_attempt_at": now_claim,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    if not claimed_row:
        db.expire_all()
        fresh = db.query(CachedPatientRegistration).filter(CachedPatientRegistration.id == record.id).first()
        if fresh and fresh.status == "SUCCESS" and fresh.permanent_patient_id:
            patient = db.query(Patient).filter(Patient.id == fresh.permanent_patient_id).first()
            if patient:
                return {
                    "status": "SUCCESS",
                    "patient_id": str(patient.id),
                    "patient_code": patient.patient_code,
                    "temp_ref_id": fresh.temp_ref_id,
                    "message": "Patient already synchronized.",
                }
        raise HTTPException(status_code=409, detail="Retry is already in progress for this record.")

    db.refresh(record)
    raw_data = dict(record.patient_data)
    try:
        # Convert date fields if needed
        if "sample_date" in raw_data and isinstance(raw_data["sample_date"], str):
            raw_data["sample_date"] = date.fromisoformat(raw_data["sample_date"])
        if "test_ids" in raw_data and raw_data["test_ids"]:
            raw_data["test_ids"] = [uuid.UUID(str(tid)) for tid in raw_data["test_ids"]]
        if "doctor_id" in raw_data and raw_data["doctor_id"]:
            raw_data["doctor_id"] = uuid.UUID(str(raw_data["doctor_id"]))
        if "payment_attempt_id" in raw_data and not raw_data["payment_attempt_id"]:
            raw_data["payment_attempt_id"] = None
        if raw_data.get("payment_mode") == "upi":
            raw_data["payment_mode"] = "qr"

        # Check for idempotent recovery: did this exact cached record already commit in PostgreSQL earlier?
        if record.permanent_patient_id:
            committed_existing = db.query(Patient).filter(Patient.id == record.permanent_patient_id).first()
            if committed_existing:
                record.status = "SUCCESS"
                record.permanent_patient_code = committed_existing.patient_code
                record.synced_at = datetime.now(timezone.utc)
                record.failure_reason = None
                record.error_details = None

                audit_service.log(
                    db, "offline_patient.idempotent_recovery",
                    actor_user_id=current_user.id,
                    entity_type="patient",
                    entity_id=committed_existing.id,
                    after={"temp_ref_id": record.temp_ref_id, "patient_code": committed_existing.patient_code},
                )
                db.commit()

                return {
                    "status": "SUCCESS",
                    "patient_id": str(committed_existing.id),
                    "patient_code": committed_existing.patient_code,
                    "temp_ref_id": record.temp_ref_id,
                    "recovered": True,
                }

        # Validate with PatientCreate schema
        pydantic_payload = PatientCreate(**raw_data)

        from backend.app.services import idempotency_service
        req_hash = idempotency_service.compute_request_hash(
            pydantic_payload.model_dump(mode="json"), endpoint="POST:/offline-patients/sync"
        )
        # Create patient atomically with durable idempotency + CachedPatientRegistration.SUCCESS
        result = idempotency_service.with_idempotency(
            record.idempotency_key,
            str(current_user.id),
            lambda: patient_service.create_patient(
                db,
                pydantic_payload,
                current_user.id,
                background_tasks=None,
                idempotency_key=record.idempotency_key,
            ),
            db=db,
            operation="POST:/offline-patients/sync",
            request_hash=req_hash,
        )

        patient_code = result.get("patient_code")
        patient_id = uuid.UUID(result["id"]) if isinstance(result.get("id"), str) else result.get("id")

        # Mark SUCCESS in queue table atomically if not already finalized inside create_patient commit
        db.expire(record)
        if record.status != "SUCCESS" or record.claim_token is not None:
            record.status = "SUCCESS"
            record.permanent_patient_id = patient_id
            record.permanent_patient_code = patient_code
            record.synced_at = datetime.now(timezone.utc)
            record.failure_reason = None
            record.error_details = None
            record.claim_token = None
            record.lease_expires_at = None
        audit_service.log(
            db, "offline_patient.sync_success",
            actor_user_id=current_user.id,
            entity_type="patient",
            entity_id=patient_id,
            after={"temp_ref_id": record.temp_ref_id, "patient_code": patient_code},
        )
        db.commit()

        return {
            "status": "SUCCESS",
            "patient_id": str(patient_id),
            "patient_code": patient_code,
            "temp_ref_id": record.temp_ref_id,
        }

    except Exception as exc:
        db.rollback()
        sanitized_msg = sanitize_error_message(exc)
        logger.warning(f"Offline sync failed for record {record.id} ({record.temp_ref_id}): {exc}")

        # Fencing check: only revert to FAILED if this worker still holds claim_tok
        now_fail = datetime.now(timezone.utc)
        rec_locked = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.id == record.id,
                CachedPatientRegistration.claim_token == claim_tok,
            )
            .with_for_update()
            .first()
        )
        if rec_locked:
            rec_locked.status = "FAILED"
            rec_locked.failure_reason = sanitized_msg
            rec_locked.error_details = str(exc)[:500]
            rec_locked.retry_count = (rec_locked.retry_count or 0) + 1
            rec_locked.last_attempt_at = now_fail
            rec_locked.claim_token = None
            rec_locked.lease_expires_at = None

        audit_service.log(
            db, "offline_patient.sync_failed",
            actor_user_id=current_user.id,
            entity_type="offline_registration",
            entity_id=record.id,
            after={"temp_ref_id": record.temp_ref_id, "reason": sanitized_msg, "retries": rec_locked.retry_count if rec_locked else record.retry_count},
        )
        db.commit()

        is_dup_conflict = (
            isinstance(exc, HTTPException)
            and exc.status_code == 409
            and isinstance(exc.detail, dict)
            and exc.detail.get("code") == "DUPLICATE_PATIENT"
        ) or (
            isinstance(exc, ValueError)
            and ("already booked test" in str(exc).lower() or "duplicate" in str(exc).lower())
        )

        return {
            "status": "CONFLICT" if is_dup_conflict else "FAILED",
            **({
                "code": "DUPLICATE_PATIENT",
                "existing_patient": exc.detail.get("existing_patient") if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {},
            } if is_dup_conflict else {}),
            "temp_ref_id": record.temp_ref_id,
            "failure_reason": sanitized_msg,
            "retry_count": record.retry_count,
        }


def retry_failed_registration(
    db: Session,
    record_id_or_ref: str,
    current_user: User,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Retries a selected failed cached registration.
    Enforces that only the creator/owner can retry it.
    Prevents concurrent duplicate retry attempts.
    """
    query = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.owner_id == current_user.id
    )

    # Try UUID match or active non-completed temp_ref_id match (avoids temp_ref_id collision)
    try:
        rec_uuid = uuid.UUID(record_id_or_ref)
        record = query.filter(
            or_(
                CachedPatientRegistration.id == rec_uuid,
                and_(
                    CachedPatientRegistration.temp_ref_id == record_id_or_ref,
                    CachedPatientRegistration.status.in_(("FAILED", "PENDING", "SYNCING")),
                ),
            )
        ).order_by(CachedPatientRegistration.created_at.desc()).with_for_update().first()
    except ValueError:
        record = query.filter(
            CachedPatientRegistration.temp_ref_id == record_id_or_ref,
            CachedPatientRegistration.status.in_(("FAILED", "PENDING", "SYNCING")),
        ).order_by(CachedPatientRegistration.created_at.desc()).with_for_update().first()
    if not record:
        try:
            rec_uuid = uuid.UUID(record_id_or_ref)
            record = query.filter(or_(CachedPatientRegistration.id == rec_uuid, CachedPatientRegistration.temp_ref_id == record_id_or_ref)).order_by(CachedPatientRegistration.created_at.desc()).with_for_update().first()
        except ValueError:
            record = query.filter(CachedPatientRegistration.temp_ref_id == record_id_or_ref).order_by(CachedPatientRegistration.created_at.desc()).with_for_update().first()

    if not record:
        raise HTTPException(status_code=404, detail="Failed cached record not found")

    if payload:
        p_data = dict(record.patient_data or {})
        if "patient_data" in payload and isinstance(payload["patient_data"], dict):
            p_data.update(payload["patient_data"])
        for k in ("name", "mobile", "age", "gender", "doctor_id", "test_ids", "sample_date", "total_amount", "discount_amount", "amount_paid", "payment_mode", "payment_attempt_id", "registration_draft_id"):
            if k in payload:
                p_data[k] = payload[k]
        has_explicit_force = bool(
            payload.get("force_duplicate")
            or (isinstance(payload.get("patient_data"), dict) and payload["patient_data"].get("force_duplicate"))
        )
        if has_explicit_force:
            p_data["force_duplicate"] = True
            reason_val = payload.get("duplicate_override_reason") or (
                payload["patient_data"].get("duplicate_override_reason")
                if isinstance(payload.get("patient_data"), dict)
                else ""
            )
            p_data["duplicate_override_reason"] = str(reason_val or "").strip()
        elif "patient_data" in payload or "force_duplicate" in payload:
            # Clear stale force_duplicate flag when saving edited details or retrying normally
            p_data.pop("force_duplicate", None)
            p_data.pop("duplicate_override_reason", None)
        record.patient_data = p_data
        db.commit()

    if record.status == "SYNCING":
        now_chk = datetime.now(timezone.utc)
        stale_threshold = now_chk - timedelta(seconds=60)
        lease_expired = (
            (record.lease_expires_at is not None and record.lease_expires_at <= now_chk)
            or (record.lease_expires_at is None and record.last_attempt_at and record.last_attempt_at < stale_threshold)
        )
        if lease_expired:
            record.status = "FAILED"
            record.claim_token = None
            record.lease_expires_at = None
            db.commit()
        else:
            raise HTTPException(status_code=409, detail="Retry is already in progress for this record.")

    if record.status == "SUCCESS":
        return {
            "status": "SUCCESS",
            "patient_id": str(record.permanent_patient_id) if record.permanent_patient_id else None,
            "patient_code": record.permanent_patient_code,
            "temp_ref_id": record.temp_ref_id,
            "message": "Patient is already synchronized.",
        }

    # Execute retry
    return process_single_registration(db, record, current_user)


def update_failed_registration(
    db: Session,
    record_id_or_ref: str,
    patient_data: Dict[str, Any],
    current_user: User,
) -> Dict[str, Any]:
    """Edit & Fix patient data for a failed cached registration owned by current_user."""
    query = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.owner_id == current_user.id
    )
    try:
        rec_uuid = uuid.UUID(record_id_or_ref)
        record = query.filter(or_(CachedPatientRegistration.id == rec_uuid, CachedPatientRegistration.temp_ref_id == record_id_or_ref)).with_for_update().first()
    except ValueError:
        record = query.filter(CachedPatientRegistration.temp_ref_id == record_id_or_ref).with_for_update().first()

    if not record:
        raise HTTPException(status_code=404, detail="Failed cached record not found")

    if record.status == "SUCCESS":
        raise HTTPException(status_code=400, detail="Cannot edit a patient that has already synchronized.")
    if record.status == "SYNCING":
        now_chk = datetime.now(timezone.utc)
        lease_active = (
            (record.lease_expires_at is not None and record.lease_expires_at > now_chk)
            or (record.lease_expires_at is None and record.last_attempt_at and record.last_attempt_at >= now_chk - timedelta(seconds=60))
        )
        if lease_active:
            raise HTTPException(status_code=409, detail="Record is actively synchronizing. Please wait a moment before editing.")

    if not isinstance(patient_data, dict):
        raise HTTPException(status_code=400, detail="Invalid patient_data payload")
    filtered_updates = {k: v for k, v in patient_data.items() if k in _ALLOWED_OFFLINE_PATIENT_FIELDS}

    p_data = dict(record.patient_data or {})
    p_data.update(filtered_updates)
    if len(json.dumps(p_data, default=str)) > _MAX_OFFLINE_PAYLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Offline patient payload too large")
    if not p_data.get("force_duplicate"):
        p_data.pop("force_duplicate", None)
        p_data.pop("duplicate_override_reason", None)
    elif not filtered_updates.get("force_duplicate"):
        # Editing patient details clears prior force-save flags so normal validation runs cleanly
        p_data.pop("force_duplicate", None)
        p_data.pop("duplicate_override_reason", None)
    record.patient_data = p_data
    record.failure_reason = None
    record.error_details = None
    record.status = "FAILED"
    record.claim_token = None
    record.lease_expires_at = None

    audit_service.log(
        db, "offline_patient.edit_and_fix",
        actor_user_id=current_user.id,
        entity_type="offline_registration",
        entity_id=record.id,
        after={"temp_ref_id": record.temp_ref_id},
    )
    db.commit()
    db.refresh(record)

    return {
        "status": "UPDATED",
        "temp_ref_id": record.temp_ref_id,
        "patient_data": record.patient_data,
    }


def delete_failed_registration(
    db: Session,
    record_id_or_ref: str,
    current_user: User,
) -> Dict[str, Any]:
    """Discard a failed cached registration owned by the current user."""
    query = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.owner_id == current_user.id
    )
    try:
        rec_uuid = uuid.UUID(record_id_or_ref)
        record = query.filter(or_(CachedPatientRegistration.id == rec_uuid, CachedPatientRegistration.temp_ref_id == record_id_or_ref)).with_for_update().first()
    except ValueError:
        record = query.filter(CachedPatientRegistration.temp_ref_id == record_id_or_ref).with_for_update().first()

    if not record:
        raise HTTPException(status_code=404, detail="Failed cached record not found")

    if record.status == "SYNCING":
        now_chk = datetime.now(timezone.utc)
        lease_active = (
            (record.lease_expires_at is not None and record.lease_expires_at > now_chk)
            or (record.lease_expires_at is None and record.last_attempt_at and record.last_attempt_at >= now_chk - timedelta(seconds=60))
        )
        if lease_active:
            raise HTTPException(status_code=409, detail="Record is actively synchronizing. Please wait a moment before deleting.")

    if record.status == "SUCCESS" and record.permanent_patient_id:
        raise HTTPException(status_code=400, detail="Cannot delete a patient registration that has already synchronized.")

    temp_ref_id = record.temp_ref_id
    rec_id = record.id
    audit_service.log(
        db, "offline_patient.delete",
        actor_user_id=current_user.id,
        entity_type="offline_registration",
        entity_id=rec_id,
        after={"temp_ref_id": temp_ref_id},
    )
    db.delete(record)
    db.commit()
    return {"status": "DELETED", "temp_ref_id": temp_ref_id}


def list_failed_registrations(
    db: Session,
    current_user: User,
    q: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    """
    Returns FAILED records ONLY for the authenticated user.
    Admin sees only their own failed records.
    Staff sees only their own failed records.
    Pending, Syncing, and Success records are strictly excluded.
    """
    query = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.owner_id == current_user.id,
        CachedPatientRegistration.status == "FAILED"
    )

    if q and q.strip():
        esc_q = q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        search_term = f"%{esc_q}%"
        query = query.filter(
            or_(
                CachedPatientRegistration.temp_ref_id.ilike(search_term, escape="\\"),
                CachedPatientRegistration.patient_data["name"].astext.ilike(search_term, escape="\\"),
                CachedPatientRegistration.patient_data["mobile"].astext.ilike(search_term, escape="\\"),
            )
        )

    total = query.count()
    items = query.order_by(desc(CachedPatientRegistration.created_at)).offset((page - 1) * page_size).limit(page_size).all()

    formatted_items = []
    for item in items:
        p_data = item.patient_data or {}
        formatted_items.append({
            "id": str(item.id),
            "temp_ref_id": item.temp_ref_id,
            "patient_name": p_data.get("name", "Unknown Patient"),
            "mobile": p_data.get("mobile", ""),
            "age": p_data.get("age"),
            "gender": p_data.get("gender"),
            "created_at": item.created_at.isoformat() if item.created_at else None,
            "last_attempt_at": item.last_attempt_at.isoformat() if item.last_attempt_at else None,
            "failure_reason": item.failure_reason or "Unknown error",
            "retry_count": item.retry_count,
            "permanent_patient_id": str(item.permanent_patient_id) if item.permanent_patient_id else None,
            "permanent_patient_code": item.permanent_patient_code,
            "status": "FAILED",
            "patient_data": p_data,
        })

    return {
        "items": formatted_items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def get_failed_registration(
    db: Session,
    record_id_or_ref: str,
    current_user: User,
) -> Dict[str, Any]:
    """Retrieve details for a single failed cached record owned by current_user."""
    query = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.owner_id == current_user.id,
        CachedPatientRegistration.status == "FAILED"
    )

    try:
        rec_uuid = uuid.UUID(record_id_or_ref)
        record = query.filter(or_(CachedPatientRegistration.id == rec_uuid, CachedPatientRegistration.temp_ref_id == record_id_or_ref)).first()
    except ValueError:
        record = query.filter(CachedPatientRegistration.temp_ref_id == record_id_or_ref).first()

    if not record:
        raise HTTPException(status_code=404, detail="Failed cached record not found")

    p_data = record.patient_data or {}
    return {
        "id": str(record.id),
        "temp_ref_id": record.temp_ref_id,
        "idempotency_key": record.idempotency_key,
        "patient_name": p_data.get("name", "Unknown Patient"),
        "mobile": p_data.get("mobile", ""),
        "age": p_data.get("age"),
        "gender": p_data.get("gender"),
        "doctor_id": str(p_data.get("doctor_id")) if p_data.get("doctor_id") else None,
        "sample_date": str(p_data.get("sample_date")) if p_data.get("sample_date") else None,
        "test_ids": p_data.get("test_ids", []),
        "total_amount": p_data.get("total_amount"),
        "discount_amount": p_data.get("discount_amount"),
        "amount_paid": p_data.get("amount_paid"),
        "payment_mode": p_data.get("payment_mode"),
        "created_at": record.created_at.isoformat() if record.created_at else None,
        "last_attempt_at": record.last_attempt_at.isoformat() if record.last_attempt_at else None,
        "failure_reason": record.failure_reason,
        "retry_count": record.retry_count,
        "permanent_patient_id": str(record.permanent_patient_id) if record.permanent_patient_id else None,
        "permanent_patient_code": record.permanent_patient_code,
        "status": "FAILED",
    }


def recover_stale_syncing_jobs(db: Session, max_age_seconds: int = 60, owner_user_id: Optional[uuid.UUID] = None) -> int:
    """
    Recovers jobs stuck in 'SYNCING' state due to worker or server crash.
    Transitions them back to 'FAILED' with a clear diagnostic so they can be retried safely.
    If owner_user_id is provided, only recovers records owned by that user.
    """
    now = datetime.now(timezone.utc)
    threshold = now - timedelta(seconds=max_age_seconds)
    query = db.query(CachedPatientRegistration).filter(
        CachedPatientRegistration.status == "SYNCING",
        or_(
            and_(
                CachedPatientRegistration.lease_expires_at.isnot(None),
                CachedPatientRegistration.lease_expires_at <= now,
            ),
            and_(
                CachedPatientRegistration.lease_expires_at.is_(None),
                CachedPatientRegistration.last_attempt_at < threshold,
            ),
        ),
    )
    if owner_user_id:
        query = query.filter(CachedPatientRegistration.owner_id == owner_user_id)

    try:
        stale_jobs = query.with_for_update(skip_locked=True).limit(100).all()
    except Exception as exc:
        logger.warning("Stale offline registration recovery skipped (fail-closed): %s", exc)
        db.rollback()
        return 0

    recovered_count = 0
    for job in stale_jobs:
        job.status = "FAILED"
        job.claim_token = None
        job.lease_expires_at = None
        job.failure_reason = "Synchronization was interrupted by a connection drop or worker restart. Ready to retry."
        recovered_count += 1

    if recovered_count > 0:
        db.commit()
        logger.info(f"Recovered {recovered_count} stale SYNCING offline registration jobs.")

    return recovered_count


def resolve_paid_cached_registrations(
    db: Session,
    owner_user_id: uuid.UUID,
    patient: Patient,
    payment_attempt_id: Optional[uuid.UUID],
    registration_draft_id: Optional[str],
) -> int:
    """
    Auto-mark matching FAILED/PENDING cached registrations as SUCCESS once the patient
    is permanently created with the verified online payment (prevents duplicate failed rows).
    """
    att_str = str(payment_attempt_id) if payment_attempt_id else ""
    draft_str = (registration_draft_id or "").strip()
    if not att_str and not draft_str:
        return 0

    candidates = (
        db.query(CachedPatientRegistration)
        .filter(
            CachedPatientRegistration.owner_id == owner_user_id,
            CachedPatientRegistration.status.in_(("FAILED", "PENDING", "SYNCING")),
        )
        .order_by(desc(CachedPatientRegistration.created_at))
        .limit(100)
        .all()
    )
    now = datetime.now(timezone.utc)
    resolved = 0
    for rec in candidates:
        pdata = rec.patient_data or {}
        rec_att = str(pdata.get("payment_attempt_id") or "").strip()
        rec_draft = str(pdata.get("registration_draft_id") or "").strip()
        if (att_str and (rec_att == att_str or rec.idempotency_key == f"paid-unsaved-{att_str}")) or (
            draft_str and rec_draft == draft_str
        ):
            rec.status = "SUCCESS"
            rec.permanent_patient_id = patient.id
            rec.permanent_patient_code = patient.patient_code
            rec.synced_at = now
            rec.failure_reason = None
            rec.error_details = None
            rec.claim_token = None
            rec.lease_expires_at = None
            resolved += 1
    if resolved > 0:
        db.flush()
    return resolved


def list_recoverable_paid_registrations(
    db: Session,
    current_user: User,
    *,
    reconcile: bool = True,
) -> Dict[str, Any]:
    """
    Return owner-scoped patient registrations where online Cashfree UPI payment succeeded,
    but patient creation failed or was interrupted (Back / Refresh / Offline / Crash).
    Surfaces directly on Add Patient so staff/admin can recover or retry in one click.
    """
    from backend.app.config import settings as _cfg
    from backend.app.models.payment import PaymentAttempt
    from backend.app.services import payment_service as _pay_svc

    recover_stale_syncing_jobs(db, max_age_seconds=60, owner_user_id=current_user.id)

    # Optionally reconcile up to 3 recent unlinked pending attempts for this user
    if reconcile and _cfg.cashfree_configured:
        pending_atts = (
            db.query(PaymentAttempt)
            .filter(
                PaymentAttempt.cashier_user_id == current_user.id,
                PaymentAttempt.patient_id.is_(None),
                PaymentAttempt.status.in_(("CREATED", "PENDING")),
                PaymentAttempt.invoice_ref.like("INV-DRAFT-%"),
            )
            .order_by(desc(PaymentAttempt.created_at))
            .limit(3)
            .all()
        )
        reconciled_any = False
        for att in pending_atts:
            try:
                _pay_svc._reconcile_locked_attempt(db, att, actor_user_id=current_user.id)
                reconciled_any = True
            except Exception:
                pass
        if reconciled_any:
            db.commit()

    unlinked_paid = (
        db.query(PaymentAttempt)
        .filter(
            PaymentAttempt.cashier_user_id == current_user.id,
            PaymentAttempt.patient_id.is_(None),
            PaymentAttempt.overpayment_flag.is_(False),
            PaymentAttempt.status == "SUCCESS",
            PaymentAttempt.invoice_ref.like("INV-DRAFT-%"),
        )
        .order_by(desc(PaymentAttempt.paid_at), desc(PaymentAttempt.created_at))
        .limit(20)
        .all()
    )
    by_att_id = {str(a.id): a for a in unlinked_paid}
    by_draft_id = {a.registration_draft_id: a for a in unlinked_paid if a.registration_draft_id}

    failed_rows = (
        db.query(CachedPatientRegistration)
        .filter(
            CachedPatientRegistration.owner_id == current_user.id,
            CachedPatientRegistration.status == "FAILED",
        )
        .order_by(desc(CachedPatientRegistration.created_at))
        .limit(20)
        .all()
    )

    items: List[Dict[str, Any]] = []
    seen_att_ids = set()

    for rec in failed_rows:
        pdata = dict(rec.patient_data or {})
        rec_att_id = str(pdata.get("payment_attempt_id") or "").strip()
        rec_draft_id = str(pdata.get("registration_draft_id") or "").strip()

        matched_att = by_att_id.get(rec_att_id) or by_draft_id.get(rec_draft_id)
        if not matched_att:
            # Skip non-paid failed rows or rows whose PaymentAttempt is already linked to a Patient
            continue

        seen_att_ids.add(str(matched_att.id))
        if not pdata.get("payment_attempt_id"):
            pdata["payment_attempt_id"] = str(matched_att.id)
        if not pdata.get("registration_draft_id") and matched_att.registration_draft_id:
            pdata["registration_draft_id"] = matched_att.registration_draft_id
        pdata["payment_mode"] = "qr"
        pdata["amount_paid"] = float(matched_att.amount)

        items.append({
            "source": "failed_registration",
            "recover_id": str(rec.id),
            "temp_ref_id": rec.temp_ref_id,
            "is_local": False,
            "payment_attempt_id": str(matched_att.id),
            "registration_draft_id": matched_att.registration_draft_id,
            "cashfree_order_id": matched_att.cashfree_order_id,
            "bank_reference": matched_att.bank_reference,
            "paid_amount": float(matched_att.amount),
            "paid_at": matched_att.paid_at.isoformat() if matched_att.paid_at else None,
            "patient_name": pdata.get("name") or "Paid Patient (Incomplete)",
            "mobile": pdata.get("mobile") or "",
            "failure_reason": rec.failure_reason or "Online payment succeeded, but registration failed before saving.",
            "patient_data": pdata,
        })

    # Fallback: include any unlinked SUCCESS PaymentAttempt that has no CachedPatientRegistration row
    for att in unlinked_paid:
        if str(att.id) in seen_att_ids:
            continue
        reg_meta = dict(att.registration_payload or {})
        items.append({
            "source": "unlinked_payment",
            "recover_id": None,
            "temp_ref_id": att.cashfree_order_id,
            "is_local": False,
            "payment_attempt_id": str(att.id),
            "registration_draft_id": att.registration_draft_id,
            "cashfree_order_id": att.cashfree_order_id,
            "bank_reference": att.bank_reference,
            "paid_amount": float(att.amount),
            "paid_at": att.paid_at.isoformat() if att.paid_at else None,
            "patient_name": "Paid Online Patient (Unsaved)",
            "mobile": "",
            "failure_reason": "Online UPI payment succeeded on Cashfree, but the patient form was closed/reloaded before saving.",
            "patient_data": {
                "test_ids": reg_meta.get("test_ids") or [],
                "total_amount": float(reg_meta.get("total_amount") or att.amount),
                "discount_amount": float(reg_meta.get("discount_amount") or 0),
                "amount_paid": float(att.amount),
                "payment_mode": "qr",
                "registration_draft_id": att.registration_draft_id,
                "payment_attempt_id": str(att.id),
            },
        })

    return {"items": items, "total": len(items)}
