"""
Integration & unit tests for:
- PostgreSQL Row-Level Security (RLS) under non-superuser app_authenticated role
- Zero USING(true) policies & append-only audit_logs privileges
- Cookie-only auth tokens & 12-128 char passphrase policy
- Double-submit CSRF enforcement & mismatch rejection
- Refresh token rotation & replay reuse session revocation
- Concurrent OTP single-use atomic verification & HMAC purpose/email binding
- Anti-DoS login brute-force throttling without global User.is_locked DoS
- Trusted proxy CIDR client IP resolution
- Per-request cryptographic CSP nonces without script-src 'unsafe-inline'
- Sensitive log redaction & strict RBAC matrix
"""
from __future__ import annotations

import logging
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError

from backend.app.core import security
from backend.app.core.db import SessionLocal
from backend.app.core.log_filter import SensitiveDataRedactingFilter
from backend.app.core.redis_client import get_redis
from backend.app.dependencies import get_client_ip
from backend.app.main import app
from backend.app.models.active_session import ActiveSession
from backend.app.models.otp_request import OtpPurposeEnum, OtpRequest
from backend.app.models.patient import CollectionTypeEnum, GenderEnum, Patient
from backend.app.models.user import RoleEnum, User, ViewScopeEnum
from decimal import Decimal
from backend.app.services import audit_service, auth_service
from tests.conftest import login_and_get_csrf, make_doctor, make_test_item, make_user


def _rls_bind(db, user: User) -> None:
    db.execute(text("SET LOCAL ROLE app_authenticated"))
    db.execute(
        text(
            "SELECT set_config('app.current_user_id', :uid, true), "
            "set_config('app.current_role', :role, true), "
            "set_config('app.current_view_scope', :scope, true)"
        ),
        {
            "uid": str(user.id),
            "role": user.role.value,
            "scope": user.view_scope.value,
        },
    )


def test_rls_schema_hardening_no_permissive_policies(db_session):
    """Verify zero USING(true) policies remain and all public tables enforce RLS."""
    permissive = db_session.execute(
        text(
            "SELECT tablename, policyname FROM pg_policies "
            "WHERE schemaname = 'public' AND (qual = 'true' OR with_check = 'true')"
        )
    ).fetchall()
    assert permissive == [], f"Found overly permissive RLS policies: {permissive}"

    without_rls = db_session.execute(
        text(
            "SELECT c.relname FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind = 'r' "
            "AND c.relname != 'alembic_version' AND NOT c.relrowsecurity"
        )
    ).fetchall()
    assert without_rls == [], f"Tables missing ENABLE ROW LEVEL SECURITY: {without_rls}"


def test_rls_isolation_fail_closed_and_audit_immutability(db_session):
    """Non-superuser app_authenticated role isolates staff rows, fails closed without GUCs, and blocks audit tampering."""
    staff_a, _ = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    staff_b, _ = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    admin_u, _ = make_user(db_session, role=RoleEnum.admin, view_scope=ViewScopeEnum.all)

    pat_a_id = uuid.uuid4()
    pat_b_id = uuid.uuid4()
    short_a = pat_a_id.hex[:8].upper()
    short_b = pat_b_id.hex[:8].upper()
    pat_a = Patient(
        id=pat_a_id,
        patient_code=f"PAT26RLS{short_a[:4]}",
        name="RLS Patient Alpha",
        age=31,
        gender=GenderEnum.male,
        mobile="9000011111",
        collected_by=staff_a.id,
        collection_type=CollectionTypeEnum.self_center,
        estimated_report_date=datetime.now(timezone.utc).date(),
        total_amount=Decimal("0.00"),
    )
    pat_b = Patient(
        id=pat_b_id,
        patient_code=f"PAT26RLS{short_b[:4]}",
        name="RLS Patient Beta",
        age=29,
        gender=GenderEnum.female,
        mobile="9000022222",
        collected_by=staff_b.id,
        collection_type=CollectionTypeEnum.self_center,
        estimated_report_date=datetime.now(timezone.utc).date(),
        total_amount=Decimal("0.00"),
    )
    db_session.add_all([pat_a, pat_b])
    db_session.flush()

    audit_entry = audit_service.log_synchronous(
        db_session,
        "rls.test_seed",
        actor_user_id=admin_u.id,
        entity_type="patient",
        entity_id=pat_a_id,
    )
    audit_id = audit_entry.id
    db_session.commit()

    # 1. Fail-closed with NO app.* GUCs set under app_authenticated
    with SessionLocal() as s:
        s.begin()
        s.execute(text("SET LOCAL ROLE app_authenticated"))
        assert s.execute(text("SELECT COUNT(*) FROM patients")).scalar_one() == 0
        assert s.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 0
        assert s.execute(text("SELECT COUNT(*) FROM audit_logs")).scalar_one() == 0
        s.rollback()

    # 2. Staff A (own scope) sees pat_a, CANNOT see/update pat_b or audit_logs
    with SessionLocal() as s:
        s.begin()
        _rls_bind(s, staff_a)
        visible_ids = {r[0] for r in s.execute(text("SELECT id FROM patients WHERE id IN (:a, :b)"), {"a": pat_a_id, "b": pat_b_id}).fetchall()}
        assert pat_a_id in visible_ids
        assert pat_b_id not in visible_ids

        upd = s.execute(text("UPDATE patients SET name = 'Tampered' WHERE id = :b"), {"b": pat_b_id})
        assert upd.rowcount == 0
        assert s.execute(text("SELECT COUNT(*) FROM audit_logs")).scalar_one() == 0
        assert s.execute(text("SELECT COUNT(*) FROM admin_vault_items")).scalar_one() == 0
        s.rollback()

    # 3. Admin sees both patients & audit_logs, CANNOT UPDATE/DELETE audit_logs
    with SessionLocal() as s:
        s.begin()
        _rls_bind(s, admin_u)
        visible_admin = {r[0] for r in s.execute(text("SELECT id FROM patients WHERE id IN (:a, :b)"), {"a": pat_a_id, "b": pat_b_id}).fetchall()}
        assert visible_admin == {pat_a_id, pat_b_id}
        assert s.execute(text("SELECT COUNT(*) FROM audit_logs WHERE id = :id"), {"id": audit_id}).scalar_one() == 1

        with pytest.raises((ProgrammingError, DBAPIError)):
            s.execute(text("UPDATE audit_logs SET action = 'tampered' WHERE id = :id"), {"id": audit_id})
        s.rollback()

    with SessionLocal() as s:
        s.begin()
        _rls_bind(s, admin_u)
        with pytest.raises((ProgrammingError, DBAPIError)):
            s.execute(text("DELETE FROM audit_logs WHERE id = :id"), {"id": audit_id})
        s.rollback()


def test_passphrase_policy_and_cookie_only_auth(db_session):
    """Passphrase requires 12-128 mixed chars; login sets HttpOnly cookies with zero raw JWT in JSON."""
    assert security.validate_password_policy("Short1!") is False
    assert security.validate_password_policy("Password1234!") is False
    assert security.validate_password_policy("alllowercaselettersonly") is False
    assert security.validate_password_policy("ValidPassphrase#2026") is True

    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    with TestClient(app) as c:
        resp = c.post("/api/v1/auth/login", json={"email": staff.email, "password": pw})
        assert resp.status_code == 200
        body = resp.json()
        assert "access_token" not in body
        assert "refresh_token" not in body
        assert resp.cookies.get("access_token")
        assert resp.cookies.get("refresh_token")
        assert resp.cookies.get("csrf_token")
        set_cookie_headers = resp.headers.get_list("set-cookie")
        access_hdr = [h for h in set_cookie_headers if h.startswith("access_token=")][0]
        refresh_hdr = [h for h in set_cookie_headers if h.startswith("refresh_token=")][0]
        assert "httponly" in access_hdr.lower()
        assert "httponly" in refresh_hdr.lower()

        csrf = resp.cookies.get("csrf_token")
        bad_pw_resp = c.post(
            "/api/v1/auth/me/change-password",
            json={"current_password": pw, "new_password": "Password123"},
            headers={"X-CSRF-Token": csrf},
        )
        assert bad_pw_resp.status_code in (400, 422)

        ok_pw_resp = c.post(
            "/api/v1/auth/me/change-password",
            json={"current_password": pw, "new_password": "AkritiUpdatedPass#99"},
            headers={"X-CSRF-Token": csrf},
        )
        assert ok_pw_resp.status_code == 200

    # Sessions revoked after password change
    db_session.expire_all()
    active = db_session.query(ActiveSession).filter(ActiveSession.user_id == staff.id, ActiveSession.revoked_at.is_(None)).all()
    assert active == []


def test_csrf_double_submit_and_refresh_replay_detection(db_session):
    """Mutating calls and /auth/refresh require X-CSRF-Token; replaying rotated refresh token revokes all sessions."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    t = make_test_item(db_session)
    doc = make_doctor(db_session)

    with TestClient(app) as c:
        csrf = login_and_get_csrf(c, staff.email, pw)

        patient_payload = {
            "name": "CSRF Check Patient",
            "age": 35,
            "gender": "male",
            "mobile": f"90000{uuid.uuid4().int % 100000:05d}",
            "doctor_id": str(doc.id),
            "test_ids": [str(t.id)],
            "amount_paid": 450.0,
            "payment_mode": "cash",
        }
        # Missing CSRF header -> 403
        r_no_csrf = c.post("/api/v1/patients", json=patient_payload)
        assert r_no_csrf.status_code == 403

        # Wrong CSRF header -> 403
        r_bad_csrf = c.post("/api/v1/patients", json=patient_payload, headers={"X-CSRF-Token": "forged-token"})
        assert r_bad_csrf.status_code == 403

        # Valid CSRF header -> 201
        r_ok = c.post("/api/v1/patients", json=patient_payload, headers={"X-CSRF-Token": csrf})
        assert r_ok.status_code == 201

        # Refresh without CSRF -> 403
        assert c.post("/api/v1/auth/refresh").status_code == 403

        old_refresh = c.cookies.get("refresh_token")
        assert old_refresh
        r_ref = c.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf})
        assert r_ref.status_code == 200
        assert "access_token" not in r_ref.json()
        assert "refresh_token" not in r_ref.json()
        new_refresh = r_ref.cookies.get("refresh_token")
        assert new_refresh and new_refresh != old_refresh
        new_csrf = r_ref.cookies.get("csrf_token") or csrf

        # Replay OLD refresh token -> 401 AND revokes all sessions including the newer rotated one
        with TestClient(app) as replay_client:
            replay_client.cookies.set("refresh_token", old_refresh)
            replay_client.cookies.set("csrf_token", new_csrf)
            r_replay = replay_client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": new_csrf})
            assert r_replay.status_code == 401

        db_session.expire_all()
        remaining = db_session.query(ActiveSession).filter(ActiveSession.user_id == staff.id, ActiveSession.revoked_at.is_(None)).all()
        assert remaining == [], "Refresh token reuse must revoke every active session for the compromised user"


def test_otp_hmac_binding_and_concurrent_single_use_race(db_session):
    """OTP HMAC is bound to (purpose, email) and concurrent verify calls allow strictly 1 success."""
    user, _ = make_user(db_session, role=RoleEnum.staff)
    otp_code = "749261"
    hashed = security.hash_otp(otp_code, purpose="password_reset", email=user.email)

    assert security.verify_otp(otp_code, hashed, purpose="password_reset", email=user.email) is True
    assert security.verify_otp(otp_code, hashed, purpose="login", email=user.email) is False
    assert security.verify_otp(otp_code, hashed, purpose="password_reset", email="other@akritidiag.in") is False

    otp_rec = OtpRequest(
        id=uuid.uuid4(),
        email=user.email,
        otp_hash=hashed,
        purpose=OtpPurposeEnum.password_reset,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        requesting_ip="127.0.0.1",
    )
    db_session.add(otp_rec)
    db_session.commit()

    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker():
        with SessionLocal() as s:
            barrier.wait(timeout=5)
            try:
                out = auth_service.verify_otp_code(s, user.email, otp_code, "password_reset", "127.0.0.1", "pytest")
                s.commit()
                with lock:
                    results.append(f"OK:{bool(out)}")
            except Exception as exc:
                s.rollback()
                with lock:
                    results.append(f"ERR:{type(exc).__name__}")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    ok_count = sum(1 for r in results if r.startswith("OK:"))
    err_count = sum(1 for r in results if r.startswith("ERR:"))
    assert ok_count == 1 and err_count == 1, f"Expected 1 winner and 1 loser in concurrent OTP verify, got {results}"


def test_bruteforce_throttles_attacker_ip_without_global_user_dos(db_session, test_redis):
    """Repeated bad passwords from attacker IP trigger 429 lockout for that IP without setting User.is_locked."""
    user, pw = make_user(db_session, role=RoleEnum.staff)
    attacker_ip = f"10.200.{uuid.uuid4().int % 200}.9"
    clean_ip = f"10.201.{uuid.uuid4().int % 200}.5"

    try:
        hit_429 = False
        for _ in range(10):
            try:
                auth_service.login(db_session, user.email, "WrongPassword!999", attacker_ip, "pytest-attacker")
            except Exception as exc:
                db_session.rollback()
                if getattr(exc, "status_code", None) == 429:
                    hit_429 = True
                    break
        assert hit_429, "Attacker IP brute force did not trigger 429 lockout"

        db_session.expire_all()
        refreshed = db_session.query(User).filter(User.id == user.id).one()
        assert refreshed.is_locked is False, "Global user.is_locked must NOT be flipped by unauthenticated login brute-force"

        # Clean client IP can still authenticate legitimately
        res = auth_service.login(db_session, user.email, pw, clean_ip, "pytest-legit")
        assert res["user"]["email"] == user.email
    finally:
        for pat in (f"*{user.email}*", f"*{attacker_ip}*", f"*{clean_ip}*"):
            for k in test_redis.scan_iter(match=pat):
                test_redis.delete(k)


def test_trusted_proxy_ip_resolution_prevents_xff_spoofing():
    """Untrusted clients cannot spoof X-Forwarded-For; trusted proxies peel right-to-left correctly."""
    untrusted_req = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.42"),
        headers={"X-Forwarded-For": "1.2.3.4, 5.6.7.8"},
    )
    assert get_client_ip(untrusted_req) == "198.51.100.42"

    trusted_req = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"X-Forwarded-For": "203.0.113.77, 10.0.0.12"},
    )
    assert get_client_ip(trusted_req) == "203.0.113.77"


def test_strict_nonce_csp_and_security_headers():
    """HTML routes emit per-request CSP nonces without script-src 'unsafe-inline' and bind nonces to all scripts."""
    with TestClient(app) as c:
        r1 = c.get("/")
        r2 = c.get("/")
        assert r1.status_code == 200
        csp1 = r1.headers.get("content-security-policy", "")
        csp2 = r2.headers.get("content-security-policy", "")
        assert "script-src" in csp1
        script_directive1 = [d.strip() for d in csp1.split(";") if d.strip().startswith("script-src")][0]
        assert "'unsafe-inline'" not in script_directive1
        m1 = re.search(r"'nonce-([^']+)'", script_directive1)
        m2 = re.search(r"'nonce-([^']+)'", csp2)
        assert m1 and m2 and m1.group(1) != m2.group(1), "CSP nonce must rotate per request"

        script_tags = re.findall(r"<script\b[^>]*>", r1.text, flags=re.IGNORECASE)
        assert len(script_tags) > 0
        for tag in script_tags:
            assert f'nonce="{m1.group(1)}"' in tag, f"Missing request CSP nonce on script tag: {tag}"

        assert r1.headers.get("x-content-type-options") == "nosniff"
        assert r1.headers.get("x-frame-options") == "DENY"


def test_log_redaction_filter():
    """Sensitive credentials, Bearer JWTs, secrets, and OTPs are redacted from logs."""
    filt = SensitiveDataRedactingFilter()
    rec = logging.LogRecord(
        name="akriti.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="login failed password=MySuperSecret123! Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig otp_code=654321",
        args=(),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    rendered = rec.getMessage()
    assert "MySuperSecret123!" not in rendered
    assert "eyJhbGciOiJIUzI1NiJ9" not in rendered
    assert "654321" not in rendered
    assert "[REDACTED]" in rendered


def test_rbac_blocks_staff_from_admin_endpoints(db_session):
    """Staff role receives 403 on admin-only staff, audit-log, and ops-metrics endpoints."""
    staff, pw = make_user(db_session, role=RoleEnum.staff, view_scope=ViewScopeEnum.own)
    with TestClient(app) as c:
        login_and_get_csrf(c, staff.email, pw)
        assert c.get("/api/v1/staff").status_code == 403
        assert c.get("/api/v1/audit-logs").status_code == 403
        assert c.get("/api/v1/security/ops-metrics").status_code == 403
