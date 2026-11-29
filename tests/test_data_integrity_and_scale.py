"""
Integration & unit tests for data integrity, concurrency safety, and 50M-scale query behavior:
- 20-thread concurrent yearly_patient_counters & yearly_staff_counters (zero duplicates, zero DDL)
- Concurrent duplicate mobile registration race + admin-only force_duplicate + reason + audit log
- Durable PostgreSQL idempotency_records on POST /patients & PATCH /patients/{id} (including Redis cache miss + 409 mismatch)
- Keyset cursor pagination, no q=3 truncation, and deep OFFSET > 10000 rejection
- Exact Decimal arithmetic across patient billing, finance P&L, and corporate billing SQL aggregates
- Transactional audit_outbox + hash chain verify_chain + dead-letter retention
- Durable PostgreSQL background_jobs SKIP LOCKED execution & dead-letter transition
- Report storage upload executes outside Patient FOR UPDATE row lock + compensating delete on DB rollback
- Copilot history returns last N messages in chronological order
"""
from __future__ import annotations

import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.app.core.db import SessionLocal
from backend.app.main import app
from backend.app.models.copilot_message import CopilotMessage
from backend.app.models.corporate_billing import CorporateCompany, CorporateInvoice, InvoiceStatusEnum
from backend.app.models.patient import CollectionTypeEnum, GenderEnum, Patient
from backend.app.models.reliability import AuditOutbox, BackgroundJob
from backend.app.models.user import RoleEnum, ViewScopeEnum
from backend.app.repositories import patient_repo
from backend.app.schemas.patient import PatientCreate
from backend.app.services import (
    audit_service,
    background_jobs,
    corporate_billing_service,
    patient_service,
    report_service,
    staff_service,
)
from tests.conftest import login_and_get_csrf, make_doctor, make_test_item, make_user


def _minimal_pdf_bytes() -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Akriti Diagnostic Report")
    out = doc.tobytes()
    doc.close()
    return out


def test_atomic_patient_and_staff_counters_20_threads(db_session):
    """20 concurrent threads generate unique sequential patient & staff codes without DDL or deadlocks."""
    year = 2026
    n_threads = 20

    def _run_batch(gen_fn):
        barrier = threading.Barrier(n_threads)
        codes: list[str] = []
        errors: list[str] = []
        lock = threading.Lock()

        def worker():
            with SessionLocal() as s:
                barrier.wait(timeout=5)
                try:
                    code = gen_fn(s, year)
                    s.commit()
                    with lock:
                        codes.append(code)
                except Exception as exc:
                    s.rollback()
                    with lock:
                        errors.append(f"{type(exc).__name__}: {exc}")

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        return codes, errors

    pat_codes, pat_errs = _run_batch(patient_repo.generate_patient_code)
    assert pat_errs == [], f"Patient counter concurrency errors: {pat_errs}"
    assert len(pat_codes) == n_threads
    assert len(set(pat_codes)) == n_threads
    assert all(c.startswith("PAT26") for c in pat_codes)

    staff_codes, staff_errs = _run_batch(staff_service.generate_staff_code)
    assert staff_errs == [], f"Staff counter concurrency errors: {staff_errs}"
    assert len(staff_codes) == n_threads
    assert len(set(staff_codes)) == n_threads
    assert all(c.startswith("STAFF26") for c in staff_codes)


def test_concurrent_duplicate_mobile_race_and_admin_override_audit(db_session):
    """5 concurrent registrations for same mobile admit 1; non-admin force_duplicate rejected; admin override audited."""
    staff, staff_pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    admin, admin_pw = make_user(db_session, role=RoleEnum.admin, view_scope=ViewScopeEnum.all)
    test_item = make_test_item(db_session, price=Decimal("500.00"))
    doc = make_doctor(db_session, commission_pct=Decimal("10.00"))

    mobile = f"90000{uuid.uuid4().int % 100000:05d}"
    barrier = threading.Barrier(5)
    outcomes: list[int] = []
    lock = threading.Lock()

    def worker():
        with SessionLocal() as s:
            payload = PatientCreate(
                name="Concurrent Dup Test",
                age=30,
                gender="male",
                mobile=mobile,
                doctor_id=doc.id,
                test_ids=[test_item.id],
                sample_date=date.today(),
                amount_paid=500.0,
                payment_mode="cash",
                force_duplicate=False,
            )
            barrier.wait(timeout=5)
            try:
                patient_service.create_patient(
                    s,
                    payload,
                    staff.id,
                    SimpleNamespace(add_task=lambda *a, **k: None),
                )
                with lock:
                    outcomes.append(201)
            except Exception as exc:
                s.rollback()
                with lock:
                    outcomes.append(getattr(exc, "status_code", 500))

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert outcomes.count(201) == 1, f"Expected strictly 1 winner in concurrent duplicate race, got {outcomes}"
    assert outcomes.count(409) == 4, f"Expected 4 duplicate 409 rejections, got {outcomes}"

    override_payload = {
        "name": "Duplicate Override Patient",
        "age": 31,
        "gender": "male",
        "mobile": mobile,
        "doctor_id": str(doc.id),
        "test_ids": [str(test_item.id)],
        "sample_date": str(date.today()),
        "amount_paid": 500.0,
        "payment_mode": "cash",
        "force_duplicate": True,
        "duplicate_override_reason": "Valid clinical repeat sample",
    }

    # Staff cannot use force_duplicate -> 403
    with TestClient(app) as c_staff:
        csrf_s = login_and_get_csrf(c_staff, staff.email, staff_pw)
        r_staff = c_staff.post("/api/v1/patients", json=override_payload, headers={"X-CSRF-Token": csrf_s})
        assert r_staff.status_code == 403

    # Admin without valid reason -> 400
    with TestClient(app) as c_admin:
        csrf_a = login_and_get_csrf(c_admin, admin.email, admin_pw)
        bad_override = {**override_payload, "duplicate_override_reason": "no"}
        r_bad = c_admin.post("/api/v1/patients", json=bad_override, headers={"X-CSRF-Token": csrf_a})
        assert r_bad.status_code == 400

        r_ok = c_admin.post("/api/v1/patients", json=override_payload, headers={"X-CSRF-Token": csrf_a})
        assert r_ok.status_code == 201

    audit_service.flush_audit_outbox_batch(200)
    db_session.expire_all()
    logs = (
        db_session.execute(
            text("SELECT action, after_value FROM audit_logs WHERE action = 'patient.duplicate_override' ORDER BY id DESC LIMIT 1")
        )
        .fetchall()
    )
    assert len(logs) == 1
    assert "Valid clinical repeat sample" in str(logs[0].after_value)


def test_durable_postgresql_idempotency_post_and_patch(db_session, test_redis):
    """POST & PATCH idempotency survive Redis eviction via PostgreSQL idempotency_records and enforce 409 hash mismatch."""
    admin, pw = make_user(db_session, role=RoleEnum.admin, view_scope=ViewScopeEnum.all)
    t = make_test_item(db_session, price=Decimal("600.00"))
    doc = make_doctor(db_session)

    mobile = f"90000{uuid.uuid4().int % 100000:05d}"
    idem_post = f"idem-post-{uuid.uuid4().hex}"
    idem_patch = f"idem-patch-{uuid.uuid4().hex}"
    payload = {
        "name": "Idempotent Original",
        "age": 40,
        "gender": "female",
        "mobile": mobile,
        "doctor_id": str(doc.id),
        "test_ids": [str(t.id)],
        "amount_paid": 600.0,
        "payment_mode": "cash",
    }

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, admin.email, pw)

        r1 = c.post("/api/v1/patients", json=payload, headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_post})
        assert r1.status_code == 201
        created_id = r1.json()["id"]

        # Evict Redis idempotency cache to prove durable PostgreSQL idempotency_records replays cleanly
        for k in test_redis.scan_iter(match="idemp:*"):
            test_redis.delete(k)

        r2 = c.post("/api/v1/patients", json=payload, headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_post})
        assert r2.status_code == 201
        assert r2.json()["id"] == created_id

        # Same Idempotency-Key with modified payload -> 409 Conflict
        mutated = {**payload, "name": "Different Patient Name"}
        r_conflict = c.post("/api/v1/patients", json=mutated, headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_post})
        assert r_conflict.status_code == 409

        # PATCH idempotency + conflict
        p_body = {"processing_note": "Fast Track Verification"}
        p1 = c.patch(
            f"/api/v1/patients/{created_id}",
            json=p_body,
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_patch},
        )
        assert p1.status_code == 200
        for k in test_redis.scan_iter(match="idemp:*"):
            test_redis.delete(k)

        p2 = c.patch(
            f"/api/v1/patients/{created_id}",
            json=p_body,
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_patch},
        )
        assert p2.status_code == 200
        assert p2.json()["processing_note"] == "Fast Track Verification"

        p_conflict = c.patch(
            f"/api/v1/patients/{created_id}",
            json={"processing_note": "Tampered Different Note"},
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": idem_patch},
        )
        assert p_conflict.status_code == 409


def test_keyset_cursor_pagination_search_and_deep_offset_block(db_session):
    """Cursor keyset walks patients without duplicates; q search allows full page_size; OFFSET > 10000 is rejected."""
    admin, pw = make_user(db_session, role=RoleEnum.admin, view_scope=ViewScopeEnum.all)
    tag = uuid.uuid4().hex[:6].upper()
    base_dt = datetime(2026, 6, 1, 10, 0, 0, tzinfo=timezone.utc)

    for i in range(5):
        p = Patient(
            id=uuid.uuid4(),
            patient_code=f"PAT26KS{tag[:3]}{i:02d}",
            name=f"CursorTag{tag} Patient {i}",
            age=25 + i,
            gender=GenderEnum.male,
            mobile=f"90000{i:05d}",
            collected_by=admin.id,
            collection_type=CollectionTypeEnum.self_center,
            estimated_report_date=date(2026, 6, 3),
            total_amount=Decimal("0.00"),
            created_at=base_dt + timedelta(seconds=i),
        )
        db_session.add(p)
    db_session.commit()

    with TestClient(app) as c:
        login_and_get_csrf(c, admin.email, pw)

        # Deep OFFSET rejection
        r_deep = c.get("/api/v1/patients?page=600&page_size=20")
        assert r_deep.status_code == 400

        # Search q= must NOT be truncated to 3 when page_size=10
        r_search = c.get(f"/api/v1/patients?q=CursorTag{tag}&page_size=10")
        assert r_search.status_code == 200
        assert len(r_search.json()["items"]) == 5

        # Keyset cursor traversal page_size=2 across all 5 matching patients
        collected_ids: list[str] = []
        cursor = None
        for _ in range(4):
            url = f"/api/v1/patients?q=CursorTag{tag}&page_size=2"
            if cursor:
                url += f"&cursor={cursor}"
            r_page = c.get(url)
            assert r_page.status_code == 200
            data = r_page.json()
            collected_ids.extend(item["id"] for item in data["items"])
            cursor = data.get("next_cursor")
            if not data.get("has_more"):
                break

        assert len(collected_ids) == 5
        assert len(set(collected_ids)) == 5


def test_decimal_precision_patient_finance_and_corporate_billing(db_session):
    """Exact Decimal ROUND_HALF_UP arithmetic across corporate line items, patient billing, and SQL aggregates."""
    admin, _ = make_user(db_session, role=RoleEnum.admin, view_scope=ViewScopeEnum.all)
    fin = corporate_billing_service.calculate_invoice_financials(
        [
            {
                "service_name": "Panel Alpha",
                "quantity": Decimal("3.00"),
                "rate": Decimal("333.33"),
                "discount_type": "percentage",
                "discount_value": Decimal("12.50"),
                "tax_rate": Decimal("18.00"),
            }
        ],
        tax_type="gst_split",
        additional_charges=Decimal("25.50"),
        custom_round_off=Decimal("0.00"),
    )
    # 3 * 333.33 = 999.99; 12.5% of 999.99 = 124.99875 -> 125.00; taxable = 874.99; 9% CGST = 78.75, 9% SGST = 78.75
    assert fin["subtotal"] == Decimal("999.99")
    assert fin["discount"] == Decimal("125.00")
    assert fin["taxable_amount"] == Decimal("874.99")
    assert fin["cgst"] == Decimal("78.75")
    assert fin["sgst"] == Decimal("78.75")
    assert fin["grand_total"] == Decimal("1057.99")

    # Corporate dashboard SQL aggregates return exact Decimal matches
    comp = CorporateCompany(
        id=uuid.uuid4(),
        company_name=f"Precision Corp {uuid.uuid4().hex[:6]}",
        contact_person="QA Lead",
        email="corp-qa@akritidiag.in",
        phone="enc_phone",
        address_line1="enc_addr",
        city="Godda",
        state="Jharkhand",
        pin="814133",
        customer_code=f"CUST{uuid.uuid4().hex[:6].upper()}",
        created_by=admin.id,
    )
    db_session.add(comp)
    db_session.flush()

    inv = CorporateInvoice(
        id=uuid.uuid4(),
        invoice_number=f"ADC/TEST/{uuid.uuid4().hex[:8].upper()}",
        company_id=comp.id,
        invoice_date=date.today(),
        due_date=date.today() + timedelta(days=30),
        subtotal=Decimal("1000.00"),
        discount=Decimal("100.00"),
        taxable_amount=Decimal("900.00"),
        tax_type="gst_split",
        cgst=Decimal("81.00"),
        sgst=Decimal("81.00"),
        igst=Decimal("0.00"),
        additional_charges=Decimal("0.00"),
        round_off=Decimal("0.00"),
        grand_total=Decimal("1062.00"),
        paid_amount=Decimal("400.00"),
        outstanding_amount=Decimal("662.00"),
        status=InvoiceStatusEnum.partially_paid.value,
        created_by=admin.id,
    )
    db_session.add(inv)
    db_session.commit()

    stats = corporate_billing_service.get_corporate_dashboard_stats(db_session)
    assert isinstance(stats["total_billed"], Decimal)
    assert stats["total_billed"] >= Decimal("1062.00")
    assert stats["total_outstanding"] >= Decimal("662.00")

    # Patient doctor commission exact Decimal
    t = make_test_item(db_session, price=Decimal("333.35"))
    doc = make_doctor(db_session, commission_pct=Decimal("15.00"))
    p_out = patient_service.create_patient(
        db_session,
        PatientCreate(
            name="Decimal Commission Patient",
            age=33,
            gender="male",
            mobile=f"90000{uuid.uuid4().int % 100000:05d}",
            doctor_id=doc.id,
            test_ids=[t.id],
            amount_paid=300.05,
            discount_amount=33.30,
            payment_mode="cash",
        ),
        admin.id,
        SimpleNamespace(add_task=lambda *a, **k: None),
    )
    # net = 300.05; 15% of 300.05 = 45.0075 -> 45.01
    row = db_session.query(Patient).filter(Patient.id == uuid.UUID(p_out["id"])).one()
    assert row.referred_doctor_commission_amount == Decimal("45.01")


def test_transactional_audit_outbox_hash_chain_and_dead_letter(db_session):
    """Audit outbox respects transaction rollback, flushes to valid hash chain, and retains failed items in dead_letter."""
    admin, _ = make_user(db_session, role=RoleEnum.admin)
    action_rb = f"test.rollback.{uuid.uuid4().hex[:8]}"
    audit_service.log(db_session, action_rb, actor_user_id=admin.id, entity_type="patient", entity_id=admin.id)
    db_session.flush()
    assert db_session.query(AuditOutbox).filter(AuditOutbox.action == action_rb).count() == 1
    db_session.rollback()
    assert db_session.query(AuditOutbox).filter(AuditOutbox.action == action_rb).count() == 0

    action_ok = f"test.commit.{uuid.uuid4().hex[:8]}"
    audit_service.log(
        db_session,
        action_ok,
        actor_user_id=admin.id,
        entity_type="patient",
        entity_id=admin.id,
        after={"password": "must-be-redacted", "note": "visible"},
    )
    db_session.commit()

    processed = audit_service.flush_audit_outbox_batch(200)
    assert processed >= 1
    db_session.expire_all()
    out_row = db_session.query(AuditOutbox).filter(AuditOutbox.action == action_ok).one()
    assert out_row.status == "processed"
    assert out_row.after_value["password"] == "[REDACTED]"

    chain_ok, bad_id = audit_service.verify_chain(db_session)
    assert chain_ok is True, f"Audit hash chain broken at id={bad_id}"

    # Dead-letter transition on persistent flush failure
    bad_action = f"test.deadletter.{uuid.uuid4().hex[:8]}"
    bad_out = AuditOutbox(
        action=bad_action,
        entity_type="test",
        status="pending",
        attempts=9,
        max_attempts=10,
        next_retry_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    db_session.add(bad_out)
    db_session.commit()

    with patch("backend.app.repositories.audit_repo.insert_log", side_effect=RuntimeError("simulated ledger failure")):
        audit_service.flush_audit_outbox_batch(200)

    db_session.expire_all()
    dead = db_session.query(AuditOutbox).filter(AuditOutbox.id == bad_out.id).one()
    assert dead.status == "dead_letter"
    assert "simulated ledger failure" in (dead.last_error or "")


def test_durable_background_job_queue_and_dead_letter(db_session):
    """background_jobs claims via SKIP LOCKED, respects idempotency_key, and transitions repeated failures to dead_letter."""
    seen: list[str] = []
    background_jobs.register_job_handler("qa.echo", lambda p: seen.append(p["msg"]))

    def _always_fail(_p):
        raise RuntimeError("smtp gateway timeout")

    background_jobs.register_job_handler("qa.fail", _always_fail)

    key = f"job-{uuid.uuid4().hex[:8]}"
    j1 = background_jobs.enqueue_job(db_session, "qa.echo", {"msg": "hello-world"}, idempotency_key=key)
    j1_dup = background_jobs.enqueue_job(db_session, "qa.echo", {"msg": "hello-world"}, idempotency_key=key)
    j_fail = background_jobs.enqueue_job(db_session, "qa.fail", {"x": 1}, max_attempts=1)
    db_session.commit()
    assert j1.id == j1_dup.id

    ran = background_jobs.process_pending_jobs(50)
    assert ran >= 2
    assert "hello-world" in seen

    db_session.expire_all()
    done_job = db_session.query(BackgroundJob).filter(BackgroundJob.id == j1.id).one()
    dead_job = db_session.query(BackgroundJob).filter(BackgroundJob.id == j_fail.id).one()
    assert done_job.status == "completed"
    assert dead_job.status == "dead_letter"
    assert "smtp gateway timeout" in (dead_job.last_error or "")


def test_report_upload_storage_outside_row_lock_and_compensating_cleanup(db_session):
    """Quarantine staging and storage upload run WITHOUT holding Patient FOR UPDATE lock; DB failure triggers delete."""
    staff, _ = make_user(db_session, role=RoleEnum.staff)
    pat = Patient(
        id=uuid.uuid4(),
        patient_code=f"PAT26RPT{uuid.uuid4().hex[:5].upper()}",
        name="Report Lock Patient",
        age=28,
        gender=GenderEnum.female,
        mobile="9000077777",
        collected_by=staff.id,
        collection_type=CollectionTypeEnum.self_center,
        estimated_report_date=date.today(),
        total_amount=Decimal("0.00"),
    )
    db_session.add(pat)
    db_session.commit()

    lock_check_passed = False
    mem_store: dict[str, bytes] = {}
    uploaded_keys: list[str] = []
    deleted_keys: list[str] = []

    def fake_upload(file_bytes, filename, content_type="application/pdf", folder="reports"):
        nonlocal lock_check_passed
        key = f"s3:{folder}/{filename}"
        mem_store[key] = file_bytes
        if folder == "reports":
            uploaded_keys.append(key)
            # Prove Patient row is NOT locked during canonical storage promotion I/O
            with SessionLocal() as probe_s:
                probe_s.execute(
                    text("SELECT id FROM patients WHERE id = :pid FOR UPDATE NOWAIT"),
                    {"pid": pat.id},
                )
                lock_check_passed = True
                probe_s.rollback()
        return key

    def fake_download(storage_path):
        return mem_store[storage_path]

    def fake_delete(file_path):
        deleted_keys.append(file_path)
        mem_store.pop(file_path, None)
        return True

    pdf_bytes = _minimal_pdf_bytes()
    bg = SimpleNamespace(add_task=lambda *a, **k: None)

    with (
        patch("backend.app.core.storage.upload_file_bytes", side_effect=fake_upload),
        patch("backend.app.core.storage.download_file_bytes", side_effect=fake_download),
        patch("backend.app.core.storage.delete_file_object", side_effect=fake_delete),
        patch("backend.app.services.audit_service.log", side_effect=RuntimeError("db write crash")),
    ):
        with pytest.raises(RuntimeError, match="db write crash"):
            report_service.upload_report(db_session, pat.id, pdf_bytes, "lab.pdf", staff.id, bg)

    assert lock_check_passed is True, "Patient FOR UPDATE lock was unexpectedly held during storage upload"
    assert len(uploaded_keys) == 1
    assert any(uploaded_keys[0] in dk for dk in deleted_keys), f"Compensating delete missing: {deleted_keys}"


def test_copilot_conversations_desc_order_slice(db_session):
    """GET /copilot/conversations?limit=5 returns the most recent 5 messages in chronological order."""
    admin, pw = make_user(db_session, role=RoleEnum.admin)
    base = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)
    for idx in range(8):
        db_session.add(
            CopilotMessage(
                id=uuid.uuid4(),
                user_id=admin.id,
                role="user" if idx % 2 == 0 else "assistant",
                content=f"msg-{idx}",
                created_at=base + timedelta(seconds=idx),
            )
        )
    db_session.commit()

    with TestClient(app) as c:
        login_and_get_csrf(c, admin.email, pw)
        resp = c.get("/api/v1/copilot/conversations?limit=5")
        assert resp.status_code == 200
        contents = [m["content"] for m in resp.json()]
        assert contents == ["msg-3", "msg-4", "msg-5", "msg-6", "msg-7"]
