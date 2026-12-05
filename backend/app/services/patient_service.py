"""Patient service — Patient ID generation, create/update, payment logic."""
from datetime import date, datetime, timezone, timedelta
from typing import Optional, List
from zoneinfo import ZoneInfo
import uuid

IST = ZoneInfo("Asia/Kolkata")

from sqlalchemy.orm import Session

from backend.app.repositories import patient_repo, test_repo
from backend.app.services import audit_service
from backend.app.schemas.patient import PatientCreate, PatientUpdate
from backend.app.models.patient import PatientStatusEnum

def _check_duplicates(
    db: Session,
    mobile: str,
    sample_date: date,
    test_ids: List[uuid.UUID],
    exclude_patient_id: Optional[uuid.UUID] = None,
    force_duplicate: bool = False,
    actor_user_id: Optional[uuid.UUID] = None,
    duplicate_override_reason: Optional[str] = None,
):
    import hashlib
    from sqlalchemy import text
    from backend.app.models.patient import Patient
    from backend.app.models.patient_test import PatientTest
    from backend.app.models.test import Test
    from backend.app.models.user import User, RoleEnum
    from fastapi import HTTPException

    def _validate_force_override():
        if not force_duplicate:
            return
        caller = db.query(User).filter(User.id == actor_user_id).first() if actor_user_id else None
        caller_role = getattr(getattr(caller, "role", None), "value", getattr(caller, "role", None))
        if caller_role not in (RoleEnum.admin.value, RoleEnum.staff.value, RoleEnum.admin, RoleEnum.staff):
            raise HTTPException(
                status_code=403,
                detail="Only active clinic staff or administrators can override duplicate patient warnings",
            )
        clean_reason = (duplicate_override_reason or "").strip()
        if len(clean_reason) < 5:
            raise HTTPException(
                status_code=400,
                detail="duplicate_override_reason (min 5 characters) is required when force_duplicate=true",
            )

    # Scoped per-mobile transaction advisory lock serializes concurrent registrations for same phone only
    try:
        norm_mobile = str(mobile or "").strip()
        mobile_lock_id = int(hashlib.sha256(norm_mobile.encode("utf-8")).hexdigest()[:12], 16) % 2147483647
        db.execute(text("SELECT pg_advisory_xact_lock(:lk)"), {"lk": mobile_lock_id})
    except Exception:
        pass

    # 1. Single-query duplicate detection: same mobile within 5 hours (+ same-day tests check)
    time_threshold = datetime.now(timezone.utc) - timedelta(hours=5)
    recent_query = db.query(Patient).filter(
        Patient.mobile == mobile,
        Patient.created_at >= time_threshold,
        Patient.deleted_at.is_(None)
    )
    if exclude_patient_id:
        recent_query = recent_query.filter(Patient.id != exclude_patient_id)

    recent_rows = recent_query.order_by(Patient.created_at.desc()).all()
    recent_patient = recent_rows[0] if recent_rows else None
    if recent_patient:
        if not force_duplicate:
            existing_info = {
                "id": str(recent_patient.id),
                "name": recent_patient.name,
                "mobile": recent_patient.mobile,
                "created_at": recent_patient.created_at.isoformat() if recent_patient.created_at else None
            }
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "DUPLICATE_PATIENT",
                    "message": f"Patient with mobile {mobile} was already registered recently as {recent_patient.name}.",
                    "existing_patient": existing_info
                }
            )
        _validate_force_override()
        audit_service.log(
            db,
            "patient.duplicate_override",
            actor_user_id=actor_user_id,
            entity_type="patient",
            entity_id=recent_patient.id,
            after={
                "mobile": mobile,
                "reason": (duplicate_override_reason or "").strip(),
                "sample_date": str(sample_date),
                "conflicting_patient_id": str(recent_patient.id),
            },
        )

    # 2. Same day, same tests check across ENTIRE day (not limited to 5-hour window)
    day_query = db.query(Patient).filter(
        Patient.mobile == mobile,
        Patient.sample_date == sample_date,
        Patient.deleted_at.is_(None),
    )
    if exclude_patient_id:
        day_query = day_query.filter(Patient.id != exclude_patient_id)
    existing_patients = day_query.all()
    if existing_patients:
        existing_patient_ids = [p.id for p in existing_patients]
        duplicates = db.query(PatientTest).filter(
            PatientTest.patient_id.in_(existing_patient_ids),
            PatientTest.test_id.in_(test_ids)
        ).all()
        if duplicates:
            dup_test_ids = [d.test_id for d in duplicates]
            dup_tests = db.query(Test).filter(Test.id.in_(dup_test_ids)).all()
            dup_names = ", ".join([str(t.name) for t in dup_tests])
            if not force_duplicate:
                raise ValueError(f"Patient with mobile {mobile} has already booked test(s) ({dup_names}) on this day")
            _validate_force_override()
            audit_service.log(
                db,
                "patient.duplicate_override",
                actor_user_id=actor_user_id,
                entity_type="patient",
                after={
                    "mobile": mobile,
                    "reason": (duplicate_override_reason or "").strip(),
                    "sample_date": str(sample_date),
                    "overlapping_tests": dup_names,
                },
            )


def create_patient(db: Session, payload: PatientCreate, current_user_id: uuid.UUID,
                   background_tasks, idempotency_key: Optional[str] = None) -> dict:
    """FR-4.1, FR-4.2 — Create patient with sequence-based ID generation."""

    # Server-recompute total from current test prices — never trust client total
    price_map = test_repo.get_current_prices(db, payload.test_ids)
    if len(price_map) != len(payload.test_ids):
        missing = [str(tid) for tid in payload.test_ids if str(tid) not in price_map]
        raise ValueError(f"Tests not found: {missing}")

    # Check same-day same-test duplicates for the patient (by contact number)
    today_ist = datetime.now(IST).date()
    sample_date = payload.sample_date or today_ist
    _check_duplicates(
        db,
        payload.mobile,
        sample_date,
        payload.test_ids,
        force_duplicate=payload.force_duplicate,
        actor_user_id=current_user_id,
        duplicate_override_reason=getattr(payload, "duplicate_override_reason", None),
    )

    from decimal import Decimal, ROUND_HALF_UP

    total_amount = sum((Decimal(str(v)) for v in price_map.values()), Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    amount_paid = Decimal(str(payload.amount_paid or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    discount_amount = Decimal(str(payload.discount_amount or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    if discount_amount < 0:
        raise ValueError("Discount amount cannot be negative")
    if discount_amount > total_amount:
        raise ValueError("Discount cannot exceed total amount")

    effective_total = total_amount - discount_amount
    if amount_paid > effective_total:
        raise ValueError("Amount paid cannot exceed total after discount")

    if sample_date > today_ist:
        raise ValueError("sample_date cannot be in the future")

    estimated_report_date = payload.estimated_report_date or (sample_date + timedelta(days=1))

    commission_pct = Decimal(0)
    commission_amount = Decimal(0)
    if payload.doctor_id:
        from backend.app.models.doctor import Doctor
        doc = db.query(Doctor).filter(Doctor.id == payload.doctor_id, Doctor.is_active == True).first()
        if not doc:
            raise ValueError("Selected referring doctor does not exist or is inactive.")
        commission_pct = Decimal(str(doc.commission_pct))
        commission_amount = round(effective_total * (commission_pct / Decimal(100)), 2)

    # Enforce gateway / late-payment / Cash-conflict safety BEFORE acquiring sequential counter lock
    verified_payment_attempt = None
    reg_draft_id = getattr(payload, "registration_draft_id", None)
    req_payment_attempt_id = getattr(payload, "payment_attempt_id", None)
    if reg_draft_id is not None or req_payment_attempt_id is not None or (
        amount_paid > 0 and payload.payment_mode == "qr"
    ):
        from backend.app.config import settings as _cfg
        from backend.app.models.user import User as _User
        from backend.app.models.payment import PaymentAttempt as _PaymentAttempt, resolve_clinic_id as _resolve_clinic_id
        from backend.app.services import payment_service as _pay_svc
        from fastapi import HTTPException as _HTTPExc

        caller_user = db.query(_User).filter(_User.id == current_user_id).first()
        clinic_id = _resolve_clinic_id(caller_user)

        if reg_draft_id:
            _pay_svc._acquire_draft_lock(db, clinic_id, reg_draft_id)

        if amount_paid > 0 and payload.payment_mode == "cash" and reg_draft_id:
            draft_attempts = (
                db.query(_PaymentAttempt)
                .filter(
                    _PaymentAttempt.clinic_id == clinic_id,
                    _PaymentAttempt.registration_draft_id == reg_draft_id,
                )
                .order_by(_PaymentAttempt.created_at.desc())
                .with_for_update()
                .all()
            )
            reconciled_any = False
            for att in draft_attempts:
                if att.status in ("CREATED", "PENDING") and _cfg.cashfree_configured:
                    _pay_svc._reconcile_locked_attempt(db, att, actor_user_id=current_user_id)
                    reconciled_any = True
            success_att = next((a for a in draft_attempts if a.status == "SUCCESS" and not a.overpayment_flag), None)
            if success_att is not None:
                if reconciled_any:
                    db.commit()
                raise _HTTPExc(
                    status_code=409,
                    detail={
                        "code": "UPI_ALREADY_PAID",
                        "message": "A Cashfree UPI payment has already succeeded for this registration. Finalize with the verified UPI payment instead of Cash.",
                        "payment_attempt_id": str(success_att.id),
                    },
                )
            active_att = next((a for a in draft_attempts if a.status in ("CREATED", "PENDING")), None)
            if active_att is not None:
                if reconciled_any:
                    db.commit()
                raise _HTTPExc(
                    status_code=409,
                    detail={
                        "code": "ACTIVE_UPI_PENDING",
                        "message": "An active Cashfree UPI QR order is still pending. Verify payment status or cancel the pending UPI QR before saving as Cash.",
                        "payment_attempt_id": str(active_att.id),
                    },
                )

        if req_payment_attempt_id is None and reg_draft_id is not None and payload.payment_mode == "qr":
            draft_attempts = (
                db.query(_PaymentAttempt)
                .filter(
                    _PaymentAttempt.clinic_id == clinic_id,
                    _PaymentAttempt.registration_draft_id == reg_draft_id,
                )
                .order_by(_PaymentAttempt.created_at.desc())
                .with_for_update()
                .all()
            )
            for att in draft_attempts:
                if att.status in ("CREATED", "PENDING") and _cfg.cashfree_configured:
                    _pay_svc._reconcile_locked_attempt(db, att, actor_user_id=current_user_id)
            auto_success = next(
                (a for a in draft_attempts if a.status == "SUCCESS" and not a.overpayment_flag and a.patient_id is None),
                None,
            )
            if auto_success is not None:
                req_payment_attempt_id = auto_success.id

        if req_payment_attempt_id is not None:
            verified_payment_attempt = (
                db.query(_PaymentAttempt)
                .filter(_PaymentAttempt.id == req_payment_attempt_id)
                .with_for_update()
                .first()
            )
            if not verified_payment_attempt:
                raise _HTTPExc(status_code=404, detail="Referenced Cashfree payment attempt was not found")
            if verified_payment_attempt.clinic_id != clinic_id:
                raise _HTTPExc(status_code=403, detail="Cross-clinic payment attempt rejected")
            _pay_svc._authorize_attempt_access(verified_payment_attempt, caller_user, db=db)
            if verified_payment_attempt.status in ("CREATED", "PENDING") and _cfg.cashfree_configured:
                _pay_svc._reconcile_locked_attempt(db, verified_payment_attempt, actor_user_id=current_user_id)
            if verified_payment_attempt.status != "SUCCESS":
                raise _HTTPExc(
                    status_code=402,
                    detail=f"Cashfree UPI payment is not verified as SUCCESS (current status: {verified_payment_attempt.status}).",
                )
            if payload.payment_mode != "qr":
                raise _HTTPExc(status_code=400, detail="payment_mode must be 'qr' when finalizing a Cashfree UPI payment")
            if Decimal(str(verified_payment_attempt.amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != amount_paid:
                raise _HTTPExc(
                    status_code=400,
                    detail="Paid amount does not match the verified Cashfree payment amount.",
                )
            if verified_payment_attempt.patient_id is not None:
                raise _HTTPExc(
                    status_code=409,
                    detail="This Cashfree payment has already been linked to a registered patient.",
                )
            if verified_payment_attempt.overpayment_flag:
                raise _HTTPExc(
                    status_code=409,
                    detail="Cashfree overpayment attempt requires administrator review before linking.",
                )
        elif amount_paid > 0 and payload.payment_mode == "qr" and (reg_draft_id is not None or _cfg.cashfree_configured):
            raise _HTTPExc(
                status_code=400,
                detail="Verified Cashfree UPI payment is required before registering with QR / UPI mode.",
            )

    # Generate sequential Patient ID ONLY after all validations pass, right before DB insertion
    year = date.today().year
    patient_code = patient_repo.generate_patient_code(db, year)

    patient = patient_repo.create_patient(
        db,
        patient_code=patient_code,
        name=payload.name,
        age=payload.age,
        gender=payload.gender,
        mobile=payload.mobile,
        doctor_id=payload.doctor_id,
        collected_by=current_user_id,
        collection_type=payload.collection_type,
        sample_date=sample_date,
        estimated_report_date=estimated_report_date,
        total_amount=float(total_amount),
        discount_amount=float(discount_amount),
        amount_paid=float(amount_paid),
        payment_mode=payload.payment_mode if amount_paid > 0 else None,
        payment_attempt_id=verified_payment_attempt.id if verified_payment_attempt is not None else None,
        referred_doctor_commission_pct=float(commission_pct),
        referred_doctor_commission_amount=float(commission_amount),
    )
    if verified_payment_attempt is not None:
        verified_payment_attempt.patient_id = patient.id
        verified_payment_attempt.invoice_ref = patient_code
        db.flush()
        from backend.app.services import offline_patient_service as _off_svc
        _off_svc.resolve_paid_cached_registrations(
            db,
            current_user_id,
            patient,
            verified_payment_attempt.id,
            reg_draft_id or verified_payment_attempt.registration_draft_id,
        )

    # Insert patient_tests with price snapshot
    for test_id in payload.test_ids:
        # pyrefly: ignore [bad-argument-type]
        patient_repo.add_patient_test(db, patient.id, test_id, price_map[str(test_id)])

    from backend.app.models.patient_status_history import PatientStatusHistory
    initial_history = PatientStatusHistory(
        patient_id=patient.id,
        status="sample_collected",
        updated_by=current_user_id,
    )
    db.add(initial_history)

    audit_service.log(
        db, "patient.create",
        actor_user_id=current_user_id,
        entity_type="patient",
        # pyrefly: ignore [bad-argument-type]
        entity_id=patient.id,
        after={"patient_code": patient_code, "name": payload.name, "total": total_amount},
    )

    from backend.app.services import notification_service
    tot_amt = float(total_amount)
    disc_amt = float(discount_amount)
    net_payable = max(0.0, tot_amt - disc_amt)
    paid_amt = float(getattr(patient, "amount_paid", None) or getattr(payload, "amount_paid", None) or 0)
    due_amt = float(patient.amount_due) if hasattr(patient, "amount_due") else max(0.0, net_payable - paid_amt)
    reg_date_str = patient.sample_date.strftime("%d %b %Y") if patient.sample_date else date.today().strftime("%d %b %Y")

    pm_val = getattr(patient.payment_mode, "value", patient.payment_mode) or getattr(payload, "payment_mode", None) or ""
    reg_notify_ctx = {
        "patient_name": patient.name,
        "patient_code": patient_code,
        "mobile": patient.mobile,
        "age": patient.age,
        "gender": patient.gender.value if hasattr(patient.gender, 'value') else str(patient.gender),
        "total_amount": tot_amt,
        "discount_amount": disc_amt,
        "final_amount": net_payable,
        "net_amount": net_payable,
        "amount_paid": paid_amt,
        "paid_amount": paid_amt,
        "due_amount": due_amt,
        "registered_date": reg_date_str,
        "payment_mode": str(pm_val),
        "cf_payment_id": getattr(verified_payment_attempt, "cf_payment_id", None) if verified_payment_attempt is not None else None,
        "cashfree_order_id": getattr(verified_payment_attempt, "cashfree_order_id", None) if verified_payment_attempt is not None else None,
        "bank_reference": getattr(verified_payment_attempt, "bank_reference", None) if verified_payment_attempt is not None else None,
    }
    enqueued_reg_job = False
    if background_tasks:
        background_tasks.add_task(
            notification_service.notify,
            "patient_registered",
            patient.mobile,
            reg_notify_ctx,
        )
    elif patient.mobile:
        from backend.app.services import background_jobs
        background_jobs.enqueue_job(
            db,
            "notify_generic",
            {
                "event_type": "patient_registered",
                "recipient": patient.mobile,
                "context": reg_notify_ctx,
            },
            idempotency_key=f"notify_patient_registered:{patient.id}",
        )
        enqueued_reg_job = True

    db.flush()
    if idempotency_key:
        from backend.app.models.cached_patient_registration import CachedPatientRegistration
        cached_row = (
            db.query(CachedPatientRegistration)
            .filter(
                CachedPatientRegistration.idempotency_key == idempotency_key,
                CachedPatientRegistration.owner_id == current_user_id,
                CachedPatientRegistration.status != "SUCCESS",
            )
            .with_for_update()
            .first()
        )
        if cached_row:
            cached_row.status = "SUCCESS"
            cached_row.permanent_patient_id = patient.id
            cached_row.permanent_patient_code = patient_code
            cached_row.synced_at = datetime.now(timezone.utc)
            cached_row.failure_reason = None
            cached_row.error_details = None
            cached_row.claim_token = None
            cached_row.lease_expires_at = None

    response_payload = _patient_to_dict(db, patient)
    db.commit()
    try:
        from backend.app.core import scale_cache
        scale_cache.invalidate_namespace("finance")
    except Exception:
        pass
    if enqueued_reg_job:
        try:
            from backend.app.services import background_jobs
            background_jobs.notify_jobs_worker()
        except Exception:
            pass
    try:
        from backend.app.core import copilot_cache
        copilot_cache.invalidate_patient_sync(patient_code)
    except Exception:
        pass
    return response_payload


def update_patient(db: Session, patient_id: uuid.UUID, payload: PatientUpdate,
                   current_user_id: uuid.UUID, background_tasks = None) -> dict:
    """FR-4.1 — Edit patient. Recomputes total if tests changed."""
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise ValueError("Patient not found")
    curr_status_early = patient.status.value if hasattr(patient.status, "value") else str(patient.status or "")
    if curr_status_early == "cancelled":
        raise ValueError("Order is cancelled and refunded. Patient record cannot be modified.")
    if curr_status_early == "report_ready":
        raise ValueError("Patient clinical and billing details cannot be modified after the report is finalized.")

    before = _patient_to_dict(db, patient)
    update_data = payload.model_dump(exclude_none=True)

    new_mobile = payload.mobile or patient.mobile
    new_sample_date = payload.sample_date or patient.sample_date
    new_test_ids = payload.test_ids if payload.test_ids is not None else [t.test_id for t in (patient.patient_tests or [])]

    if payload.mobile is not None or payload.sample_date is not None or payload.test_ids is not None:
        _check_duplicates(
            db,
            new_mobile,
            new_sample_date,
            new_test_ids,
            exclude_patient_id=patient.id,
            force_duplicate=payload.force_duplicate,
            actor_user_id=current_user_id,
            duplicate_override_reason=getattr(payload, "duplicate_override_reason", None),
        )

    # Remove non-column override fields from update_data so it doesn't try to save them to DB
    update_data.pop("force_duplicate", None)
    update_data.pop("duplicate_override_reason", None)

    from backend.app.models.user import User, RoleEnum
    from fastapi import HTTPException

    # Strip immutable system fields to prevent mass-assignment
    for immutable_key in ("id", "patient_code", "collected_by", "created_at", "referred_doctor_commission_pct", "referred_doctor_commission_amount"):
        update_data.pop(immutable_key, None)

    # Resolve user role for financial and workflow authorization checks
    caller = db.query(User).filter(User.id == current_user_id).first()
    is_admin = bool(caller and getattr(caller.role, "value", caller.role) in (RoleEnum.admin, "admin"))

    # Financial operations privilege separation:
    # Non-administrators cannot modify discount_amount or amount_paid on existing records
    if "discount_amount" in update_data:
        old_discount = float(patient.discount_amount or 0)
        new_discount = float(update_data["discount_amount"])
        if abs(old_discount - new_discount) > 0.001 and not is_admin:
            raise HTTPException(
                status_code=403,
                detail="Modifying discount on existing patient records requires administrator authorization."
            )

    if "amount_paid" in update_data:
        old_paid = float(patient.amount_paid or 0)
        new_paid = float(update_data["amount_paid"])
        if abs(old_paid - new_paid) > 0.001 and not is_admin:
            raise HTTPException(
                status_code=403,
                detail="Directly altering amount_paid on existing patient records requires administrator authorization."
            )

    # Workflow state & payment-mode protection:
    # Diagnostic release status ('report_ready', 'partial_release') must go through the report release pipeline.
    # Non-administrators cannot cancel paid/Cashfree-linked orders or alter payment_mode after payment.
    def _has_paid_or_cashfree_link() -> bool:
        if float(patient.amount_paid or 0) > 0:
            return True
        from backend.app.models.payment import PaymentAttempt as _PaymentAttempt
        return bool(
            db.query(_PaymentAttempt.id)
            .filter(
                _PaymentAttempt.patient_id == patient.id,
                _PaymentAttempt.status.in_(
                    ("CREATED", "PENDING", "SUCCESS", "REFUND_PENDING", "REFUNDED", "REQUIRES_REVIEW")
                ),
            )
            .first()
        )

    if "payment_mode" in update_data and not is_admin:
        curr_mode = patient.payment_mode.value if hasattr(patient.payment_mode, "value") else str(patient.payment_mode or "")
        new_mode = update_data["payment_mode"].value if hasattr(update_data["payment_mode"], "value") else str(update_data["payment_mode"] or "")
        if new_mode != curr_mode and _has_paid_or_cashfree_link():
            raise HTTPException(
                status_code=403,
                detail="Modifying payment_mode on a paid or Cashfree-linked patient requires administrator authorization.",
            )

    if "status" in update_data:
        requested_status = update_data["status"]
        if requested_status in ("report_ready", "partial_release"):
            raise HTTPException(
                status_code=400,
                detail=f"Status transition to '{requested_status}' must be executed through the diagnostic report release workflow."
            )
        if requested_status == "cancelled" and not is_admin and _has_paid_or_cashfree_link():
            raise HTTPException(
                status_code=403,
                detail="Cancelling a paid or Cashfree-linked patient requires administrator authorization.",
            )

    # If tests changed, recompute total
    from decimal import Decimal
    
    if "test_ids" in update_data:
        dedup_ids = list(dict.fromkeys(update_data["test_ids"] or []))
        if not dedup_ids:
            raise ValueError("At least one test is required")
        price_map = test_repo.get_current_prices(db, dedup_ids)
        missing_ids = [str(tid) for tid in dedup_ids if str(tid) not in price_map]
        if missing_ids:
            raise ValueError(f"Unknown or inactive test ID(s): {', '.join(missing_ids)}")
        total_amount = Decimal(sum(price_map.values()))
        patient_repo.delete_patient_tests(db, patient_id)
        for test_id in dedup_ids:
            patient_repo.add_patient_test(db, patient_id, test_id, price_map[str(test_id)])
        update_data.pop("test_ids")
        update_data["total_amount"] = float(total_amount)

    # Validate payment
    discount_amount = Decimal(str(update_data.get("discount_amount", patient.discount_amount or 0)))
    amount_paid = Decimal(str(update_data.get("amount_paid", patient.amount_paid or 0)))
    total = Decimal(str(update_data.get("total_amount", patient.total_amount or 0)))
    if discount_amount < 0:
        raise ValueError("Discount amount cannot be negative")
    if discount_amount > total:
        raise ValueError("Discount cannot exceed total amount")
    if amount_paid > (total - discount_amount):
        raise ValueError("Amount paid cannot exceed total after discount")

    # Recompute doctor commission if doctor_id, total_amount, or discount_amount changed
    if "doctor_id" in update_data or "total_amount" in update_data or "discount_amount" in update_data:
        new_doc_id = update_data.get("doctor_id") if "doctor_id" in update_data else patient.doctor_id
        new_total = update_data.get("total_amount") if "total_amount" in update_data else patient.total_amount
        new_discount = update_data.get("discount_amount") if "discount_amount" in update_data else patient.discount_amount
        
        commission_pct = Decimal(0)
        commission_amount = Decimal(0)
        if new_doc_id:
            from backend.app.models.doctor import Doctor
            doc = db.query(Doctor).filter(Doctor.id == new_doc_id, Doctor.is_active == True).first()
            if not doc and "doctor_id" in update_data:
                raise ValueError("Selected referring doctor does not exist or is inactive.")
            if doc:
                commission_pct = Decimal(str(doc.commission_pct))
                effective_total = Decimal(str(new_total or 0)) - Decimal(str(new_discount or 0))
                commission_amount = round(effective_total * (commission_pct / Decimal(100)), 2)
        
        update_data["referred_doctor_commission_pct"] = float(commission_pct)
        update_data["referred_doctor_commission_amount"] = float(commission_amount)

    new_status = update_data.get("status")
    if new_status and new_status != patient.status:
        curr_status = patient.status.value if hasattr(patient.status, "value") else str(patient.status or "")
        if curr_status == "cancelled":
            raise ValueError("Order is cancelled and refunded. Patient status cannot be modified.")
        if patient.status == PatientStatusEnum.report_ready or str(patient.status) == "report_ready":
            raise ValueError("Status cannot be modified once the report is released (report_ready).")
        extra_info = {}
        if new_status == "sent_to_franchise":
            extra_info = {
                "franchise_name": update_data.get("franchise_name", patient.franchise_name),
                "franchise_other": update_data.get("franchise_other", patient.franchise_other),
                "sample_sent_date": str(update_data.get("sample_sent_date", patient.sample_sent_date)) if update_data.get("sample_sent_date", patient.sample_sent_date) else None,
                "sample_sent_time": update_data.get("sample_sent_time", patient.sample_sent_time),
                "courier_name": update_data.get("courier_name", patient.courier_name),
                "tracking_id": update_data.get("tracking_id", patient.tracking_id),
                "remarks": update_data.get("franchise_remarks", patient.franchise_remarks),
            }
        from backend.app.models.patient_status_history import PatientStatusHistory
        status_history_entry = PatientStatusHistory(
            patient_id=patient_id,
            status=new_status,
            updated_by=current_user_id,
            extra_info=extra_info
        )
        db.add(status_history_entry)

        from backend.app.services import notification_service
        enqueued_status_job = False
        if new_status not in ["report_ready", "partial_release"] and patient.mobile:
            status_ctx = {
                "patient_name": patient.name,
                "patient_code": patient.patient_code,
                "status": new_status,
            }
            if background_tasks:
                background_tasks.add_task(
                    notification_service.notify,
                    "status_update",
                    patient.mobile,
                    status_ctx,
                )
            else:
                from backend.app.services import background_jobs
                background_jobs.enqueue_job(
                    db,
                    "notify_generic",
                    {
                        "event_type": "status_update",
                        "recipient": patient.mobile,
                        "context": status_ctx,
                    },
                    idempotency_key=f"notify_status_update:{patient.id}:{new_status}",
                )
                enqueued_status_job = True
    else:
        enqueued_status_job = False

    patient_repo.update_patient(db, patient_id, **update_data)
    audit_service.log(
        db, "patient.edit",
        actor_user_id=current_user_id,
        entity_type="patient",
        entity_id=patient_id,
        before=before,
        after=update_data,
    )
    db.commit()
    try:
        from backend.app.core import scale_cache
        scale_cache.invalidate_namespace("finance")
    except Exception:
        pass
    if enqueued_status_job:
        try:
            from backend.app.services import background_jobs
            background_jobs.notify_jobs_worker()
        except Exception:
            pass

    patient = patient_repo.get_by_id(db, patient_id)
    if patient and patient.patient_code:
        try:
            from backend.app.core import copilot_cache
            copilot_cache.invalidate_patient_sync(str(patient.patient_code))
        except Exception:
            pass
    return _patient_to_dict(db, patient, include_history=True)


def get_patient(db: Session, patient_id: uuid.UUID) -> dict:
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise ValueError("Patient not found")
    return _patient_to_dict(db, patient, include_history=True)


def list_patients(db: Session, current_user, **kwargs) -> dict:
    """FR-6.1 — view_scope enforcement + 50M-scale keyset cursor pagination."""
    from backend.app.models.user import RoleEnum, ViewScopeEnum

    # Server-side scope enforcement — fail-closed unless explicitly admin or view_scope == 'all'
    role_val = getattr(current_user.role, "value", current_user.role)
    scope_val = getattr(current_user.view_scope, "value", current_user.view_scope)
    if role_val != "admin" and scope_val != "all":
        kwargs["collected_by"] = current_user.id

    page = kwargs.pop("page", 1)
    page_size = min(kwargs.pop("page_size", 20), 100)

    items, total, next_cursor, has_more, total_is_estimated = patient_repo.list_patients(
        db, page=page, page_size=page_size, **kwargs
    )
    total_pages = max(1, (total + page_size - 1) // page_size)

    return {
        "items": [_patient_to_dict(db, p) for p in items],
        "total": total,
        "total_is_estimated": total_is_estimated,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def export_patients_csv(db: Session, date_from: Optional[date], date_to: Optional[date]):
    from fastapi.responses import StreamingResponse
    import io
    import csv
    from sqlalchemy import or_, and_
    from backend.app.models.patient import Patient

    query = db.query(Patient).filter(Patient.deleted_at.is_(None))
    if date_from and date_to:
        start_dt = datetime.combine(date_from, datetime.min.time())
        end_dt = datetime.combine(date_to, datetime.max.time())
        query = query.filter(
            or_(
                and_(Patient.sample_date >= date_from, Patient.sample_date <= date_to),
                and_(Patient.created_at >= start_dt, Patient.created_at <= end_dt)
            )
        )
        query = query.order_by(Patient.created_at.desc())
    else:
        query = query.order_by(Patient.created_at.desc()).limit(20)

    def iter_csv():
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(['Patient ID', 'Name', 'Date', 'Total Bill', 'Discount', 'Net Paid', 'Due', 'Status', 'Payment Mode'])
        yield output.getvalue()
        output.seek(0)
        output.truncate(0)

        from backend.app.core.security import sanitize_csv_cell
        # yield_per prevents loading all rows into memory simultaneously
        for p in query.yield_per(1000):
            # pyrefly: ignore [bad-argument-type]
            disc = float(p.discount_amount or 0)
            # pyrefly: ignore [bad-argument-type]
            net_paid = float(p.amount_paid or 0)
            due = float(p.amount_due or 0)
            date_val = p.sample_date or (p.created_at.date() if p.created_at else None)
            date_str = date_val.strftime('%Y-%m-%d') if date_val else ''
            
            writer.writerow([
                sanitize_csv_cell(p.patient_code or ''),
                sanitize_csv_cell(p.name or ''),
                sanitize_csv_cell(date_str),
                float(p.total_amount or 0),
                disc,
                net_paid,
                due,
                sanitize_csv_cell(p.status.value if hasattr(p.status, 'value') else str(p.status) if p.status else ''),
                sanitize_csv_cell(p.payment_mode or '')
            ])
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)

    filename = f"patients_{date_from or 'all'}_to_{date_to or 'all'}.csv"
    headers = {
        'Content-Disposition': f'attachment; filename="{filename}"'
    }
    return StreamingResponse(iter_csv(), media_type="text/csv", headers=headers)


def generate_qr_payload(db: Session, patient_id: uuid.UUID) -> str:
    """FR-4.3 — local UPI deep-link, no external API."""
    from urllib.parse import quote
    from backend.app.config import settings
    patient = patient_repo.get_by_id(db, patient_id)
    if not patient:
        raise ValueError("Patient not found")
    status_val = getattr(patient.status, "value", patient.status)
    if status_val == "cancelled":
        raise ValueError("Cannot generate payment QR for a cancelled patient.")

    total = float(patient.total_amount or 0)
    discount = float(patient.discount_amount or 0)
    paid = float(patient.amount_paid or 0)
    net_payable = max(0.0, total - discount)
    due = max(0.0, net_payable - paid)
    if due <= 0:
        raise ValueError("Patient dues are already settled.")

    from backend.app.core.lab_settings import get_effective_lab_settings
    eff = get_effective_lab_settings()
    vpa = str(eff.get("lab_upi_vpa") or settings.LAB_UPI_VPA or "").strip()
    lab_name = str(eff.get("lab_name") or settings.LAB_NAME or "").strip()
    return (
        f"upi://pay?pa={quote(vpa, safe='@._-')}&pn={quote(lab_name, safe='')}"
        f"&am={due:.2f}&cu=INR&tn={quote(str(patient.patient_code or ''), safe='')}"
    )


def _patient_to_dict(db: Session, patient, include_history: bool = False) -> dict:
    """Convert Patient ORM object to dict for API response."""
    tests = []
    for pt in (patient.patient_tests or []):
        test_obj = pt.test
        price = float(pt.price_at_booking)
        tests.append({
            "id": str(pt.test_id),           # test UUID
            "test_id": str(pt.test_id),      # alias used by setSelectedTests()
            "name": test_obj.name if test_obj else "Unknown",
            "price": price,                  # alias expected by frontend
            "price_at_booking": price,       # kept for schema compatibility
        })

    status_str = patient.status.value if hasattr(patient.status, 'value') else str(patient.status)
    report_released_at = None
    if status_str == "report_ready" and patient.reports:
        latest_report = max(patient.reports, key=lambda r: r.uploaded_at)
        if latest_report.uploaded_at:
            report_released_at = latest_report.uploaded_at.isoformat()

    history_list = None
    if include_history:
        histories = patient.status_history or []
        history_list = []
        for h in histories:
            history_list.append({
                "id": str(h.id),
                "status": h.status,
                "updated_at": h.updated_at.isoformat(),
                "updater_name": h.updater.name if h.updater else "Unknown",
                "updater_role": h.updater.role.value if h.updater and hasattr(h.updater.role, 'value') else str(h.updater.role) if h.updater else "Unknown",
                "extra_info": h.extra_info,
            })

    return {
        "id": str(patient.id),
        "patient_code": patient.patient_code,
        "name": patient.name,
        "age": patient.age,
        "gender": patient.gender,
        "mobile": patient.mobile,
        "doctor_id": str(patient.doctor_id) if patient.doctor_id else None,
        "doctor_name": patient.doctor.name if patient.doctor else None,
        "collection_type": patient.collection_type,
        "sample_date": str(patient.sample_date) if patient.sample_date else None,
        "estimated_report_date": str(patient.estimated_report_date),
        "report_released_at": report_released_at,
        "total_amount": float(patient.total_amount or 0),
        "discount_amount": float(patient.discount_amount or 0),
        "amount_paid": float(patient.amount_paid or 0),
        "amount_due": float(patient.amount_due or 0),
        "payment_mode": patient.payment_mode,
        "payment_attempt_id": str(patient.payment_attempt_id) if getattr(patient, "payment_attempt_id", None) else None,
        "payment_status": patient.payment_status,
        "refunded_amount": float(getattr(patient, "refunded_amount", None) or 0.0),
        "refund_status": getattr(patient, "refund_status", None),
        "refund_reason": getattr(patient, "refund_reason", None),
        "refunded_at": patient.refunded_at.isoformat() if getattr(patient, "refunded_at", None) else None,
        "referred_doctor_commission_pct": float(patient.referred_doctor_commission_pct or 0.0),
        "referred_doctor_commission_amount": float(patient.referred_doctor_commission_amount or 0.0),
        "status": patient.status.value if hasattr(patient.status, 'value') else str(patient.status),
        "processing_note": patient.processing_note,
        "created_at": patient.created_at.isoformat() if patient.created_at else None,
        "updated_at": patient.updated_at.isoformat() if patient.updated_at else None,
        "tests": tests,
        "collected_by_name": patient.collector.name if patient.collector else None,
        
        # Franchise Fields
        "franchise_name": patient.franchise_name,
        "franchise_other": patient.franchise_other,
        "sample_sent_date": str(patient.sample_sent_date) if patient.sample_sent_date else None,
        "sample_sent_time": patient.sample_sent_time,
        "courier_name": patient.courier_name,
        "tracking_id": patient.tracking_id,
        "franchise_remarks": patient.franchise_remarks,
        "status_history": history_list,
    }
