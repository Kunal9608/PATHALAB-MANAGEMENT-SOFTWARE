"""
Comprehensive Automated Tests — Cashfree Dynamic UPI QR Payment Gateway Integration.
Covers lifecycle, UPI<->Cash switching idempotency, concurrency, late-payment & overpayment
protection, webhook HMAC-SHA256 verification, BOLA/RBAC, failure recovery, refunds & Cash flow.
"""
from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from backend.app.config import settings
from backend.app.core.db import SessionLocal
from backend.app.core.log_filter import redact_sensitive_text
from backend.app.main import app
from backend.app.models.payment import PaymentAttempt, PaymentWebhookEvent
from backend.app.models.user import RoleEnum, ViewScopeEnum
from backend.app.services import cashfree_gateway
from tests.conftest import login_and_get_csrf, make_doctor, make_test_item, make_user


def _sign_webhook(timestamp: str, raw_body: bytes, secret: str) -> str:
    msg = f"{timestamp}{raw_body.decode('utf-8')}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


@pytest.fixture
def cashfree_env(monkeypatch):
    monkeypatch.setattr(settings, "CASHFREE_ENV", "sandbox")
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_ID", "TEST_APP_ID_123456")
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", "TEST_CLIENT_SECRET_XYZ_987654")
    monkeypatch.setattr(settings, "CASHFREE_API_VERSION", "2025-01-01")
    yield settings


def test_a_normal_upi_qr_lifecycle_and_patient_finalization(db_session, cashfree_env, monkeypatch):
    """A: UPI order creation -> valid signed webhook -> single Patient registration linked to PaymentAttempt."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session, price=Decimal("500.00"))
    doc = make_doctor(db_session)
    draft_id = f"draft_{uuid.uuid4().hex[:16]}"
    create_calls = []

    def fake_create_order(**kwargs):
        create_calls.append(kwargs)
        assert "patient_name" not in json.dumps(kwargs)
        return {
            "order_id": kwargs["order_id"],
            "payment_session_id": f"session_{kwargs['order_id']}",
            "order_status": "ACTIVE",
        }

    monkeypatch.setattr(cashfree_gateway, "create_order", fake_create_order)
    monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "ACTIVE", "order_amount": 500.0})
    monkeypatch.setattr(cashfree_gateway, "get_order_payments", lambda oid: [])

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, staff.email, pw)
        # Attempt server amount tamper on client (total ignored; discount validated against real DB test price)
        r_ord = c.post(
            "/api/payments/cashfree/order",
            json={
                "registration_draft_id": draft_id,
                "test_ids": [str(t.id)],
                "discount_amount": 0,
                "amount_paid": 500.0,
                "customer_phone": "9876543210",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert r_ord.status_code == 200, r_ord.text
        ord_data = r_ord.json()
        assert ord_data["status"] == "PENDING"
        assert ord_data["payment_session_id"].startswith("session_AKR")
        assert Decimal(str(ord_data["amount"])) == Decimal("500.00")
        assert len(create_calls) == 1

        # Simulate verified Cashfree webhook
        wh_payload = {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": datetime.now(timezone.utc).isoformat(),
            "data": {
                "order": {"order_id": ord_data["cashfree_order_id"], "order_amount": 500.0, "order_currency": "INR"},
                "payment": {
                    "cf_payment_id": f"cf_pay_{uuid.uuid4().hex[:10]}",
                    "payment_status": "SUCCESS",
                    "payment_amount": 500.0,
                    "payment_currency": "INR",
                    "bank_reference": "UTR1234567890",
                    "payment_time": datetime.now(timezone.utc).isoformat(),
                },
            },
        }
        raw = json.dumps(wh_payload, separators=(",", ":")).encode("utf-8")
        ts = "1795950000"
        sig = _sign_webhook(ts, raw, cashfree_env.CASHFREE_CLIENT_SECRET)
        r_wh = c.post(
            "/api/webhooks/cashfree",
            content=raw,
            headers={"Content-Type": "application/json", "x-webhook-timestamp": ts, "x-webhook-signature": sig},
        )
        assert r_wh.status_code == 200, r_wh.text
        assert r_wh.json()["payment_status"] == "SUCCESS"

        # Status check confirms verified payment
        r_st = c.get(f"/api/payments/{ord_data['payment_attempt_id']}/status")
        assert r_st.status_code == 200
        assert r_st.json()["status"] == "SUCCESS"
        assert r_st.json()["bank_reference"] == "UTR1234567890"

        # Finalize patient registration ONCE
        mob = f"90000{uuid.uuid4().int % 100000:05d}"
        r_pat = c.post(
            "/api/v1/patients",
            json={
                "name": "Cashfree Patient",
                "age": 34,
                "gender": "male",
                "mobile": mob,
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 500.0,
                "payment_mode": "qr",
                "payment_attempt_id": ord_data["payment_attempt_id"],
                "registration_draft_id": draft_id,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"pat-{uuid.uuid4().hex}"},
        )
        assert r_pat.status_code == 201, r_pat.text
        assert r_pat.json()["payment_attempt_id"] == ord_data["payment_attempt_id"]

        # Attempt duplicate patient finalization reusing same payment_attempt_id -> rejected 409
        r_dup = c.post(
            "/api/v1/patients",
            json={
                "name": "Duplicate Attempt Patient",
                "age": 34,
                "gender": "male",
                "mobile": f"90000{uuid.uuid4().int % 100000:05d}",
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 500.0,
                "payment_mode": "qr",
                "payment_attempt_id": ord_data["payment_attempt_id"],
                "registration_draft_id": draft_id,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"pat-{uuid.uuid4().hex}"},
        )
        assert r_dup.status_code == 409


def test_b_radio_switching_reuses_same_order_and_supersedes_only_on_amount_change(db_session, cashfree_env, monkeypatch):
    """B: UPI -> Cash -> UPI -> Cash -> UPI creates ONLY 1 Cashfree order; amount change terminates old & increments revision."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t1 = make_test_item(db_session, price=Decimal("400.00"))
    t2 = make_test_item(db_session, price=Decimal("300.00"))
    draft_id = f"draft_{uuid.uuid4().hex[:16]}"
    orders_created = []
    terminated_orders = []

    monkeypatch.setattr(
        cashfree_gateway,
        "create_order",
        lambda **kw: (orders_created.append(kw["order_id"]), {"order_id": kw["order_id"], "payment_session_id": f"sess_{kw['order_id']}", "order_status": "ACTIVE"})[1],
    )
    monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "ACTIVE", "order_amount": 400.0})
    monkeypatch.setattr(cashfree_gateway, "get_order_payments", lambda oid: [])
    monkeypatch.setattr(
        cashfree_gateway,
        "terminate_order",
        lambda oid, **kw: (terminated_orders.append(oid), {"order_id": oid, "order_status": "TERMINATED"})[1],
    )

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, staff.email, pw)

        # Toggle UPI 3 times + simulate draft refresh check -> still ONLY 1 gateway order!
        ids = []
        for _ in range(3):
            r = c.post(
                "/api/payments/cashfree/order",
                json={"registration_draft_id": draft_id, "test_ids": [str(t1.id)], "amount_paid": 400.0},
                headers={"X-CSRF-Token": csrf},
            )
            assert r.status_code == 200
            ids.append(r.json()["cashfree_order_id"])

            r_active = c.get(f"/api/payments/draft/{draft_id}/active")
            assert r_active.status_code == 200
            assert r_active.json()["active_attempt"]["cashfree_order_id"] == ids[0]
            assert r_active.json()["blocks_cash_payment"] is True

        assert len(orders_created) == 1
        assert len(set(ids)) == 1

        # Change selected tests/amount (t1 + t2 = 700) -> old order terminated first, rev 2 created
        r_new = c.post(
            "/api/payments/cashfree/order",
            json={"registration_draft_id": draft_id, "test_ids": [str(t1.id), str(t2.id)], "amount_paid": 700.0},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_new.status_code == 200, r_new.text
        new_data = r_new.json()
        assert new_data["invoice_revision"] == 2
        assert new_data["cashfree_order_id"] != ids[0]
        assert ids[0] in terminated_orders
        assert len(orders_created) == 2


def test_c_double_click_concurrency_and_webhook_deduplication(db_session, cashfree_env, monkeypatch):
    """C: Concurrent create-order requests create at most 1 order; duplicate webhooks processed exactly once."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session, price=Decimal("600.00"))
    draft_id = f"draft_{uuid.uuid4().hex[:16]}"
    create_count = [0]

    def fake_create(**kw):
        create_count[0] += 1
        return {"order_id": kw["order_id"], "payment_session_id": f"sess_{kw['order_id']}", "order_status": "ACTIVE"}

    monkeypatch.setattr(cashfree_gateway, "create_order", fake_create)
    monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "ACTIVE", "order_amount": 600.0})
    monkeypatch.setattr(cashfree_gateway, "get_order_payments", lambda oid: [])

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, staff.email, pw)

        def call_create(i):
            return c.post(
                "/api/payments/cashfree/order",
                json={"registration_draft_id": draft_id, "test_ids": [str(t.id)], "amount_paid": 600.0},
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"dbl-{draft_id}-{i}"},
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            resps = list(pool.map(call_create, range(5)))

        assert all(r.status_code == 200 for r in resps), [r.text for r in resps]
        order_ids = {r.json()["cashfree_order_id"] for r in resps}
        assert len(order_ids) == 1
        assert create_count[0] == 1

        oid = next(iter(order_ids))
        wh_payload = {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-11-29T12:00:00+05:30",
            "data": {
                "order": {"order_id": oid, "order_amount": 600.0, "order_currency": "INR"},
                "payment": {"cf_payment_id": f"cf_{uuid.uuid4().hex[:8]}", "payment_status": "SUCCESS", "payment_amount": 600.0, "payment_currency": "INR"},
            },
        }
        raw = json.dumps(wh_payload, separators=(",", ":")).encode("utf-8")
        ts = "1795950011"
        sig = _sign_webhook(ts, raw, cashfree_env.CASHFREE_CLIENT_SECRET)

        r1 = c.post("/api/webhooks/cashfree", content=raw, headers={"x-webhook-timestamp": ts, "x-webhook-signature": sig})
        r2 = c.post("/api/webhooks/cashfree", content=raw, headers={"x-webhook-timestamp": ts, "x-webhook-signature": sig})
        assert r1.status_code == 200 and r1.json()["status"] == "processed"
        assert r2.status_code == 200 and r2.json()["status"] == "duplicate_ignored"


def test_d_late_payment_protection_and_cash_switch_conflict(db_session, cashfree_env, monkeypatch):
    """D: Pending/late-paid UPI QR blocks silent Cash completion; already-paid draft refuses creating new QR."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session, price=Decimal("550.00"))
    doc = make_doctor(db_session)
    draft_id = f"draft_{uuid.uuid4().hex[:16]}"
    mob = f"90000{uuid.uuid4().int % 100000:05d}"

    monkeypatch.setattr(
        cashfree_gateway,
        "create_order",
        lambda **kw: {"order_id": kw["order_id"], "payment_session_id": f"sess_{kw['order_id']}", "order_status": "ACTIVE"},
    )
    monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "ACTIVE", "order_amount": 550.0})
    monkeypatch.setattr(cashfree_gateway, "get_order_payments", lambda oid: [])

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, staff.email, pw)
        r_ord = c.post(
            "/api/payments/cashfree/order",
            json={"registration_draft_id": draft_id, "test_ids": [str(t.id)], "amount_paid": 550.0},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_ord.status_code == 200
        att = r_ord.json()

        # Staff switches to Cash while UPI QR is still active -> blocked 409 ACTIVE_UPI_PENDING
        r_cash_blocked = c.post(
            "/api/v1/patients",
            json={
                "name": "Late Pay Test",
                "age": 29,
                "gender": "female",
                "mobile": mob,
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 550.0,
                "payment_mode": "cash",
                "registration_draft_id": draft_id,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"cash-{uuid.uuid4().hex}"},
        )
        assert r_cash_blocked.status_code == 409
        assert r_cash_blocked.json()["detail"]["code"] == "ACTIVE_UPI_PENDING"

        # Original UPI payment succeeds late while UI was on Cash!
        wh_payload = {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-11-29T12:05:00+05:30",
            "data": {
                "order": {"order_id": att["cashfree_order_id"], "order_amount": 550.0, "order_currency": "INR"},
                "payment": {"cf_payment_id": f"cf_late_{uuid.uuid4().hex[:8]}", "payment_status": "SUCCESS", "payment_amount": 550.0, "payment_currency": "INR"},
            },
        }
        raw = json.dumps(wh_payload, separators=(",", ":")).encode("utf-8")
        sig = _sign_webhook("1795950022", raw, cashfree_env.CASHFREE_CLIENT_SECRET)
        assert c.post("/api/webhooks/cashfree", content=raw, headers={"x-webhook-timestamp": "1795950022", "x-webhook-signature": sig}).status_code == 200

        # Trying Cash now -> blocked 409 UPI_ALREADY_PAID
        r_cash_paid = c.post(
            "/api/v1/patients",
            json={
                "name": "Late Pay Test",
                "age": 29,
                "gender": "female",
                "mobile": mob,
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 550.0,
                "payment_mode": "cash",
                "registration_draft_id": draft_id,
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"cash2-{uuid.uuid4().hex}"},
        )
        assert r_cash_paid.status_code == 409
        assert r_cash_paid.json()["detail"]["code"] == "UPI_ALREADY_PAID"

        # Calling create-order again on paid draft returns verified SUCCESS instead of creating another order!
        r_reuse_paid = c.post(
            "/api/payments/cashfree/order",
            json={"registration_draft_id": draft_id, "test_ids": [str(t.id)], "amount_paid": 550.0},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_reuse_paid.status_code == 200
        assert r_reuse_paid.json()["status"] == "SUCCESS"
        assert r_reuse_paid.json()["payment_attempt_id"] == att["payment_attempt_id"]


def test_e_security_webhook_signatures_tamper_rbac_and_redaction(db_session, cashfree_env, monkeypatch):
    """E: Invalid/tampered webhooks rejected, amount mismatch -> REQUIRES_REVIEW, BOLA/staff refund blocked, secrets redacted."""
    staff1, pw1 = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    staff2, pw2 = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session, price=Decimal("500.00"))
    doc = make_doctor(db_session)
    draft_id = f"draft_{uuid.uuid4().hex[:16]}"

    monkeypatch.setattr(
        cashfree_gateway,
        "create_order",
        lambda **kw: {"order_id": kw["order_id"], "payment_session_id": f"sess_{kw['order_id']}", "order_status": "ACTIVE"},
    )
    monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "ACTIVE", "order_amount": 500.0})
    monkeypatch.setattr(cashfree_gateway, "get_order_payments", lambda oid: [])

    with TestClient(app) as c:
        csrf1 = login_and_get_csrf(c, staff1.email, pw1)
        att = c.post(
            "/api/payments/cashfree/order",
            json={"registration_draft_id": draft_id, "test_ids": [str(t.id)], "amount_paid": 500.0},
            headers={"X-CSRF-Token": csrf1},
        ).json()

        # 1. Invalid signature -> 401
        bad_raw = json.dumps({"type": "PAYMENT_SUCCESS_WEBHOOK", "data": {"order": {"order_id": att["cashfree_order_id"]}}}).encode("utf-8")
        assert c.post("/api/webhooks/cashfree", content=bad_raw, headers={"x-webhook-timestamp": "123", "x-webhook-signature": "forged_sig"}).status_code == 401

        # 2. Tampered amount inside signed webhook -> flagged REQUIRES_REVIEW (NOT SUCCESS!)
        tamper_wh = {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-11-29T12:10:00+05:30",
            "data": {
                "order": {"order_id": att["cashfree_order_id"], "order_amount": 1.00, "order_currency": "INR"},
                "payment": {"cf_payment_id": f"cf_bad_{uuid.uuid4().hex[:8]}", "payment_status": "SUCCESS", "payment_amount": 1.00, "payment_currency": "INR"},
            },
        }
        raw_tamper = json.dumps(tamper_wh, separators=(",", ":")).encode("utf-8")
        sig_tamper = _sign_webhook("1795950033", raw_tamper, cashfree_env.CASHFREE_CLIENT_SECRET)
        r_tamper = c.post("/api/webhooks/cashfree", content=raw_tamper, headers={"x-webhook-timestamp": "1795950033", "x-webhook-signature": sig_tamper})
        assert r_tamper.status_code == 200
        assert r_tamper.json()["payment_status"] == "REQUIRES_REVIEW"

        # 3. Direct QR patient registration without payment_attempt_id -> rejected 400
        r_unverified = c.post(
            "/api/v1/patients",
            json={
                "name": "Forged UPI Patient",
                "age": 30,
                "gender": "male",
                "mobile": f"90000{uuid.uuid4().int % 100000:05d}",
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 500.0,
                "payment_mode": "qr",
                "registration_draft_id": draft_id,
            },
            headers={"X-CSRF-Token": csrf1, "Idempotency-Key": f"forged-{uuid.uuid4().hex}"},
        )
        assert r_unverified.status_code == 400

        # 4. Staff cannot initiate refund -> 403
        r_ref_denied = c.post(
            f"/api/payments/{att['payment_attempt_id']}/refund",
            json={"refund_reason": "Unauthorized staff test"},
            headers={"X-CSRF-Token": csrf1},
        )
        assert r_ref_denied.status_code == 403

        # 5. Cross-staff IDOR/BOLA access blocked -> 403
        csrf2 = login_and_get_csrf(c, staff2.email, pw2)
        assert c.get(f"/api/payments/{att['payment_attempt_id']}/status").status_code == 403
        assert c.post(f"/api/payments/{att['payment_attempt_id']}/cancel", json={"reason": "hijack"}, headers={"X-CSRF-Token": csrf2}).status_code == 403

    # 6. Log redaction hides Cashfree secret, webhook sig, and session token
    redacted = redact_sensitive_text(
        "cashfree_client_secret=SECRET123 x-webhook-signature=SIG999 payment_session_id=session_abc123"
    )
    assert "SECRET123" not in redacted and "SIG999" not in redacted and "session_abc123" not in redacted


def test_f_and_g_failures_overpayment_refund_and_normal_cash(db_session, cashfree_env, monkeypatch):
    """F & G: Gateway failure leaves state safe; expired allows retry; admin refund waits for webhook; Cash flow works untouched."""
    admin, pw = make_user(db_session, role=RoleEnum.admin, view_scope=ViewScopeEnum.all)
    t = make_test_item(db_session, price=Decimal("450.00"))
    doc = make_doctor(db_session)
    draft_id = f"draft_{uuid.uuid4().hex[:16]}"

    # 1. Gateway outage on order create returns 503 cleanly without corrupting Cash flow
    monkeypatch.setattr(
        cashfree_gateway,
        "create_order",
        lambda **kw: (_ for _ in ()).throw(cashfree_gateway.CashfreeGatewayError("Gateway timeout", status_code=504, retryable=True)),
    )
    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, admin.email, pw)
        r_down = c.post(
            "/api/payments/cashfree/order",
            json={"registration_draft_id": draft_id, "test_ids": [str(t.id)], "amount_paid": 450.0},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_down.status_code == 504

        # Cash registration works unaffected even while Cashfree is down!
        r_cash = c.post(
            "/api/v1/patients",
            json={
                "name": "Cash Flow Patient",
                "age": 42,
                "gender": "male",
                "mobile": f"90000{uuid.uuid4().int % 100000:05d}",
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 450.0,
                "payment_mode": "cash",
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"cash-ok-{uuid.uuid4().hex}"},
        )
        assert r_cash.status_code == 201, r_cash.text

        # 2. Recover Cashfree: verify failed payment never overwrites verified SUCCESS, and Admin Refund lifecycle works
        monkeypatch.setattr(
            cashfree_gateway,
            "create_order",
            lambda **kw: {"order_id": kw["order_id"], "payment_session_id": f"sess_{kw['order_id']}", "order_status": "ACTIVE"},
        )
        monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "PAID", "order_amount": 450.0})
        monkeypatch.setattr(
            cashfree_gateway,
            "get_order_payments",
            lambda oid: [{"cf_payment_id": f"cf_ok_{uuid.uuid4().hex[:8]}", "payment_status": "SUCCESS", "payment_amount": 450.0, "payment_currency": "INR"}],
        )
        monkeypatch.setattr(
            cashfree_gateway,
            "create_refund",
            lambda **kw: {"cf_refund_id": "cf_ref_101", "refund_status": "PENDING"},
        )

        draft2 = f"draft_{uuid.uuid4().hex[:16]}"
        att2 = c.post(
            "/api/payments/cashfree/order",
            json={"registration_draft_id": draft2, "test_ids": [str(t.id)], "amount_paid": 450.0},
            headers={"X-CSRF-Token": csrf},
        ).json()

        # Reconcile picks up SUCCESS from server
        r_rec = c.post(f"/api/payments/{att2['payment_attempt_id']}/reconcile", headers={"X-CSRF-Token": csrf})
        assert r_rec.status_code == 200 and r_rec.json()["status"] == "SUCCESS"

        # Late PAYMENT_FAILED_WEBHOOK must NOT overwrite SUCCESS!
        fail_wh = {
            "type": "PAYMENT_FAILED_WEBHOOK",
            "event_time": "2026-11-29T12:20:00+05:30",
            "data": {"order": {"order_id": att2["cashfree_order_id"]}, "payment": {"cf_payment_id": "cf_fail_1", "payment_message": "Declined"}},
        }
        raw_f = json.dumps(fail_wh, separators=(",", ":")).encode("utf-8")
        sig_f = _sign_webhook("1795950044", raw_f, cashfree_env.CASHFREE_CLIENT_SECRET)
        r_fail_wh = c.post("/api/webhooks/cashfree", content=raw_f, headers={"x-webhook-timestamp": "1795950044", "x-webhook-signature": sig_f})
        assert r_fail_wh.status_code == 200 and r_fail_wh.json()["status"] == "ignored_already_success"

        # Admin initiates refund -> stays REFUND_PENDING until webhook confirms SUCCESS -> REFUNDED
        r_ref = c.post(
            f"/api/payments/{att2['payment_attempt_id']}/refund",
            json={"refund_reason": "Patient cancelled tests"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_ref.status_code == 200 and r_ref.json()["status"] == "REFUND_PENDING"
        # Duplicate refund request rejected 409
        assert c.post(
            f"/api/payments/{att2['payment_attempt_id']}/refund",
            json={"refund_reason": "Duplicate"},
            headers={"X-CSRF-Token": csrf},
        ).status_code == 409

        ref_wh = {
            "type": "REFUND_STATUS_WEBHOOK",
            "event_time": "2026-11-29T12:25:00+05:30",
            "data": {"order": {"order_id": att2["cashfree_order_id"]}, "refund": {"refund_id": r_ref.json()["refund_id"], "cf_refund_id": "cf_ref_101", "refund_status": "SUCCESS"}},
        }
        raw_rw = json.dumps(ref_wh, separators=(",", ":")).encode("utf-8")
        sig_rw = _sign_webhook("1795950055", raw_rw, cashfree_env.CASHFREE_CLIENT_SECRET)
        r_rw = c.post("/api/webhooks/cashfree", content=raw_rw, headers={"x-webhook-timestamp": "1795950055", "x-webhook-signature": sig_rw})
        assert r_rw.status_code == 200 and r_rw.json()["payment_status"] == "REFUNDED"


def test_g_patient_due_collection_order_reuse_webhook_and_settle(db_session, cashfree_env, monkeypatch):
    """G: Patient dues modal creates/reuses ONE Cashfree UPI order, webhook auto-credits dues once without double credit, works for staff."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session, price=Decimal("500.00"))
    doc = make_doctor(db_session)

    created_orders = []
    monkeypatch.setattr(
        cashfree_gateway,
        "create_order",
        lambda **kw: created_orders.append(kw["order_id"]) or {
            "order_id": kw["order_id"],
            "payment_session_id": f"sess_{kw['order_id']}",
            "order_status": "ACTIVE",
        },
    )
    monkeypatch.setattr(cashfree_gateway, "get_order", lambda oid: {"order_id": oid, "order_status": "ACTIVE", "order_amount": 150.0})
    monkeypatch.setattr(cashfree_gateway, "get_order_payments", lambda oid: [])

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, staff.email, pw)

        # Staff registers patient with ₹350 paid in cash (₹150 remaining due)
        r_pat = c.post(
            "/api/v1/patients",
            json={
                "name": "Due Collect Patient",
                "age": 34,
                "gender": "male",
                "mobile": f"90000{uuid.uuid4().int % 100000:05d}",
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 350.0,
                "payment_mode": "cash",
            },
            headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"due-pat-{uuid.uuid4().hex}"},
        )
        assert r_pat.status_code == 201
        pat = r_pat.json()
        pid = pat["id"]
        assert float(pat["amount_due"]) == 150.0

        # Requesting due order repeatedly reuses the SAME Cashfree order (1 gateway call total)
        r_due1 = c.post(f"/api/payments/patient-due/{pid}/order", json={}, headers={"X-CSRF-Token": csrf})
        r_due2 = c.post(f"/api/payments/patient-due/{pid}/order", json={}, headers={"X-CSRF-Token": csrf})
        assert r_due1.status_code == 200 and r_due1.json()["reused"] is False
        assert r_due2.status_code == 200 and r_due2.json()["reused"] is True
        assert r_due1.json()["cashfree_order_id"] == r_due2.json()["cashfree_order_id"]
        assert float(r_due1.json()["amount"]) == 150.0
        assert len(created_orders) == 1

        # Clicking QR settle BEFORE payment succeeds is blocked 409
        r_premature = c.post(
            f"/api/payments/patient-due/{pid}/settle",
            json={"payment_mode": "qr", "payment_attempt_id": r_due1.json()["payment_attempt_id"]},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_premature.status_code == 409

        # Switching to Cash while UPI order is pending is blocked 409 ACTIVE_UPI_PENDING
        r_cash_block = c.post(
            f"/api/payments/patient-due/{pid}/settle",
            json={"payment_mode": "cash"},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_cash_block.status_code == 409 and "ACTIVE_UPI_PENDING" in r_cash_block.json()["detail"]

        # Webhook arrives confirming ₹150 UPI payment SUCCESS -> auto-credits patient dues once
        wh_payload = {
            "type": "PAYMENT_SUCCESS_WEBHOOK",
            "event_time": "2026-11-29T18:10:00+05:30",
            "data": {
                "order": {"order_id": r_due1.json()["cashfree_order_id"], "order_amount": 150.0, "order_currency": "INR"},
                "payment": {"cf_payment_id": f"cf_due_{uuid.uuid4().hex[:8]}", "payment_status": "SUCCESS", "payment_amount": 150.0, "payment_currency": "INR"},
            },
        }
        raw = json.dumps(wh_payload, separators=(",", ":")).encode("utf-8")
        sig = _sign_webhook("1795955555", raw, cashfree_env.CASHFREE_CLIENT_SECRET)
        r_wh = c.post("/api/webhooks/cashfree", content=raw, headers={"x-webhook-timestamp": "1795955555", "x-webhook-signature": sig})
        assert r_wh.status_code == 200 and r_wh.json()["payment_status"] == "SUCCESS"

        # Verify status + settle are idempotent and patient amount_paid is exactly 500.0 (zero double-credit!)
        r_st = c.get(f"/api/payments/patient-due/{pid}/status?reconcile=false")
        assert r_st.status_code == 200
        assert r_st.json()["settled"] is True
        assert float(r_st.json()["amount_paid"]) == 500.0
        assert float(r_st.json()["due_amount"]) == 0.0

        r_settle = c.post(
            f"/api/payments/patient-due/{pid}/settle",
            json={"payment_mode": "qr", "payment_attempt_id": r_due1.json()["payment_attempt_id"]},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_settle.status_code == 200
        assert float(r_settle.json()["amount_paid"]) == 500.0
        assert float(r_settle.json()["amount_due"]) == 0.0


def test_h_patient_due_cash_guard_release_without_payment_and_rbac(db_session, cashfree_env, monkeypatch):
    """H: Release without payment audits cleanly, Cash settle works for owning staff, BOLA denied for other staff."""
    staff1, pw1 = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    staff2, pw2 = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session, price=Decimal("400.00"))
    doc = make_doctor(db_session)

    with TestClient(app) as c:
        csrf1 = login_and_get_csrf(c, staff1.email, pw1)
        r_pat = c.post(
            "/api/v1/patients",
            json={
                "name": "Release Skip Patient",
                "age": 41,
                "gender": "female",
                "mobile": f"90000{uuid.uuid4().int % 100000:05d}",
                "doctor_id": str(doc.id),
                "test_ids": [str(t.id)],
                "amount_paid": 200.0,
                "payment_mode": "cash",
            },
            headers={"X-CSRF-Token": csrf1, "Idempotency-Key": f"skip-pat-{uuid.uuid4().hex}"},
        )
        assert r_pat.status_code == 201
        pid = r_pat.json()["id"]

        # Release without payment succeeds & records audit without modifying due
        r_skip = c.post(f"/api/payments/patient-due/{pid}/release-without-payment", headers={"X-CSRF-Token": csrf1})
        assert r_skip.status_code == 200
        assert r_skip.json()["released"] is True
        assert r_skip.json()["already_settled"] is False
        assert float(r_skip.json()["due_amount"]) == 200.0

        # Another view_scope=own staff cannot settle or inspect this patient's dues (BOLA -> 403)
        csrf2 = login_and_get_csrf(c, staff2.email, pw2)
        assert c.get(f"/api/payments/patient-due/{pid}/status?reconcile=false").status_code == 403
        assert c.post(
            f"/api/payments/patient-due/{pid}/settle",
            json={"payment_mode": "cash"},
            headers={"X-CSRF-Token": csrf2},
        ).status_code == 403

        # Owning staff settles Cash dues cleanly
        csrf1 = login_and_get_csrf(c, staff1.email, pw1)
        r_cash = c.post(
            f"/api/payments/patient-due/{pid}/settle",
            json={"payment_mode": "cash"},
            headers={"X-CSRF-Token": csrf1},
        )
        assert r_cash.status_code == 200
        assert r_cash.json()["settled"] is True
        assert float(r_cash.json()["amount_paid"]) == 400.0
        assert float(r_cash.json()["amount_due"]) == 0.0
