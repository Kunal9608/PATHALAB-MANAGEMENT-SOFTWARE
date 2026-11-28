"""
Unit & Integration Tests for Markify Biometric Face Attendance Integration.
Uses FastAPI dependency overrides and mocked httpx requests so no cloud DB connections
or external network services are required during unit test execution.
"""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend.app.core.db import get_db
from backend.app.dependencies import get_current_user, require_admin
from backend.app.models.user import RoleEnum
from backend.app.routers import markify_attendance


def _build_test_app() -> FastAPI:
    test_app = FastAPI()
    test_app.include_router(markify_attendance.router)
    return test_app


@pytest.fixture
def mock_db():
    return MagicMock()


@pytest.fixture
def admin_identity():
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=RoleEnum.admin,
        name="Test Admin",
        email="admin@akritipathlab.in",
    )


@pytest.fixture
def staff_identity():
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=RoleEnum.staff,
        name="Test Staff",
        email="staff@akritipathlab.in",
    )


def test_image_payload_security_and_input_validation(monkeypatch, mock_db, staff_identity):
    app = _build_test_app()
    app.dependency_overrides[get_current_user] = lambda: staff_identity
    app.dependency_overrides[get_db] = lambda: mock_db

    monkeypatch.setenv("MARKIFY_API_KEY", "mk_live_valid_test_key")
    client = TestClient(app)

    # Empty image rejected
    r = client.post("/api/pathlab-attendance/me/verify-face", json={"image": ""})
    assert r.status_code == 422

    # SVG XSS vector rejected
    r = client.post("/api/pathlab-attendance/me/verify-face", json={"image": "data:image/svg+xml;base64,PHN2Zz4="})
    assert r.status_code == 422

    # Oversized >5MB DoS payload rejected before contacting Markify
    r = client.post("/api/pathlab-attendance/me/verify-face", json={"image": "data:image/jpeg;base64," + ("A" * 5_000_005)})
    assert r.status_code == 413

    # Invalid Aadhaar rejected
    staff_identity.aadhar_encrypted = None
    staff_identity.face_registered = False
    staff_identity.staff_code = "STAFF26010"
    staff_identity.mobile = "9876543210"
    staff_identity.dob = None
    staff_identity.view_scope = "own"
    r = client.post("/api/pathlab-attendance/me/register-face", json={
        "aadhaar": "123",
        "dob": "1998-01-01",
        "image": "data:image/jpeg;base64,AAA",
    })
    assert r.status_code == 422

    # Invalid DOB injection rejected
    r = client.post("/api/pathlab-attendance/me/register-face", json={
        "aadhaar": "123456789012",
        "dob": "1998-99-99; DROP TABLE staff;",
        "image": "data:image/jpeg;base64,AAA",
    })
    assert r.status_code == 422


def test_unauthenticated_requests_rejected():
    app = _build_test_app()
    client = TestClient(app)
    for path in (
        "/api/pathlab-attendance/health",
        "/api/pathlab-attendance/staff",
        "/api/pathlab-attendance/records",
        "/api/pathlab-attendance/dashboard",
        "/api/pathlab-attendance/export/csv",
    ):
        resp = client.get(path)
        assert resp.status_code in (401, 403), f"Expected auth failure on {path}, got {resp.status_code}"


def test_non_admin_forbidden_from_admin_endpoints(mock_db, staff_identity):
    app = _build_test_app()

    def _forbidden():
        raise HTTPException(status_code=403, detail="Admin access required")

    app.dependency_overrides[require_admin] = _forbidden
    app.dependency_overrides[get_db] = lambda: mock_db
    client = TestClient(app)

    resp = client.get("/api/pathlab-attendance/dashboard")
    assert resp.status_code == 403

    resp = client.post("/api/pathlab-attendance/staff/verify-face", json={"image": "data:image/jpeg;base64,abc"})
    assert resp.status_code == 403


def test_missing_api_key_returns_503(monkeypatch, mock_db, admin_identity):
    app = _build_test_app()
    app.dependency_overrides[require_admin] = lambda: admin_identity
    app.dependency_overrides[get_db] = lambda: mock_db

    monkeypatch.setenv("MARKIFY_API_KEY", "")
    monkeypatch.setattr(markify_attendance.settings, "MARKIFY_API_KEY", "", raising=False)

    client = TestClient(app)
    resp = client.get("/api/pathlab-attendance/health")
    assert resp.status_code == 503
    assert "MARKIFY_API_KEY" in resp.json()["detail"]


def test_markify_unreachable_returns_503(monkeypatch, mock_db, admin_identity):
    app = _build_test_app()
    app.dependency_overrides[require_admin] = lambda: admin_identity
    app.dependency_overrides[get_db] = lambda: mock_db

    monkeypatch.setenv("MARKIFY_API_KEY", "mk_live_valid_test_key")
    monkeypatch.setenv("MARKIFY_BASE_URL", "http://127.0.0.1:39999")

    with patch("backend.app.routers.markify_attendance.httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.request.side_effect = httpx.ConnectError("Connection refused")
        mock_client_cls.return_value.__aenter__.return_value = mock_client

        client = TestClient(app)
        resp = client.get("/api/pathlab-attendance/health")

    assert resp.status_code == 503
    assert "unreachable" in resp.json()["detail"].lower()


def test_admin_proxy_endpoints_forward_headers_and_sync_db(monkeypatch, mock_db, admin_identity):
    app = _build_test_app()
    app.dependency_overrides[require_admin] = lambda: admin_identity
    app.dependency_overrides[get_current_user] = lambda: admin_identity
    app.dependency_overrides[get_db] = lambda: mock_db

    monkeypatch.setenv("MARKIFY_API_KEY", "mk_live_test_key_12345")
    monkeypatch.setenv("MARKIFY_BASE_URL", "http://localhost:3001")

    staff_uuid = uuid.uuid4()
    mock_staff = SimpleNamespace(id=staff_uuid, staff_code="STAFF26001", face_registered=False)

    def _fake_response(content: bytes, status_code: int = 200):
        r = MagicMock()
        r.content = content
        r.status_code = status_code
        return r

    with patch("backend.app.routers.markify_attendance.httpx.AsyncClient") as mock_client_cls, \
         patch("backend.app.routers.markify_attendance.user_repo.get_by_id", return_value=mock_staff) as mock_get_by_id, \
         patch("backend.app.routers.markify_attendance.user_repo.update_user") as mock_update_user, \
         patch("backend.app.routers.markify_attendance.audit_service.log") as mock_audit_log:

        mock_client = AsyncMock()
        mock_client_cls.return_value.__aenter__.return_value = mock_client
        client = TestClient(app)

        # 1. Health check
        mock_client.request.return_value = _fake_response(b'{"success":true,"data":{"client_name":"AKRITI DC"}}', 200)
        r = client.get("/api/pathlab-attendance/health")
        assert r.status_code == 200
        assert r.json()["data"]["client_name"] == "AKRITI DC"
        call_kwargs = mock_client.request.call_args.kwargs
        assert call_kwargs["headers"]["X-API-Key"] == "mk_live_test_key_12345"

        # 2. Verify face
        mock_client.request.return_value = _fake_response(b'{"success":true,"message":"Face verified successfully."}', 200)
        r = client.post("/api/pathlab-attendance/staff/verify-face", json={"image": "data:image/jpeg;base64,AAA"})
        assert r.status_code == 200
        assert r.json()["success"] is True

        # 3. Register staff & sync face_registered=True in PathLab DB
        mock_client.request.return_value = _fake_response(b'{"success":true,"message":"Staff registered successfully (ID: 1)."}', 200)
        r = client.post(
            "/api/pathlab-attendance/staff",
            json={
                "pathlab_staff_id": str(staff_uuid),
                "name": "Test Staff",
                "employee_code": "STAFF26001",
                "dob": "1998-05-12",
                "role": "STAFF",
                "aadhaar": "123456789012",
                "contact": "9876543210",
                "email": "staff@akritipathlab.in",
                "salary": 0,
                "image": "data:image/jpeg;base64,AAA",
            },
        )
        assert r.status_code == 200
        # pathlab_staff_id must be stripped before forwarding to Markify
        sent_body = mock_client.request.call_args.kwargs["json"]
        assert "pathlab_staff_id" not in sent_body
        mock_get_by_id.assert_called_once_with(mock_db, staff_uuid)
        mock_update_user.assert_called_once_with(mock_db, staff_uuid, face_registered=True)
        mock_audit_log.assert_called_once()
        mock_db.commit.assert_called_once()

        # 4. Dashboard & Records & Exports
        mock_client.request.return_value = _fake_response(b'{"success":true,"data":{"total_staff":5,"present":4,"late":1,"absent":1}}', 200)
        r = client.get("/api/pathlab-attendance/dashboard")
        assert r.status_code == 200
        assert r.json()["data"]["total_staff"] == 5

        mock_client.request.return_value = _fake_response(b'{"success":true,"data":[{"employee_code":"STAFF26001","status":"Present"}]}', 200)
        r = client.get("/api/pathlab-attendance/records?start=2026-11-01&end=2026-11-28&emp_id=STAFF26001")
        assert r.status_code == 200
        assert mock_client.request.call_args.kwargs["params"]["emp_id"] == "STAFF26001"

        mock_client.get.return_value = _fake_response(b"Name,Date\nTest,2026-11-28\n", 200)
        r = client.get("/api/pathlab-attendance/export/csv?date=2026-11-28")
        assert r.status_code == 200
        assert "text/csv" in r.headers["content-type"]

        mock_client.get.return_value = _fake_response(b"%PDF-1.4\n...", 200)
        r = client.get("/api/pathlab-attendance/export/pdf?date=2026-11-28")
        assert r.status_code == 200
        assert "application/pdf" in r.headers["content-type"]


def test_main_allows_camera_for_self_and_includes_markify_router():
    from backend.app.main import app as main_app

    client = TestClient(main_app)
    for path in (
        "/api/pathlab-attendance/health",
        "/api/pathlab-attendance/staff",
        "/api/pathlab-attendance/records",
        "/api/pathlab-attendance/dashboard",
        "/api/pathlab-attendance/export/csv",
        "/api/pathlab-attendance/export/pdf",
    ):
        resp = client.get(path)
        assert resp.status_code in (401, 403), f"Expected auth challenge on {path}, got {resp.status_code}"

    verify_resp = client.post("/api/pathlab-attendance/staff/verify-face", json={"image": ""})
    assert verify_resp.status_code in (401, 403)

    resp = client.get("/health")
    assert resp.status_code == 200
    assert "camera=(self)" in resp.headers.get("Permissions-Policy", "")


def test_multi_url_fallback_tries_3001_then_3000(monkeypatch, mock_db, admin_identity):
    app = _build_test_app()
    app.dependency_overrides[require_admin] = lambda: admin_identity
    app.dependency_overrides[get_db] = lambda: mock_db

    monkeypatch.setenv("MARKIFY_API_KEY", "mk_live_valid_test_key")
    monkeypatch.setenv("MARKIFY_BASE_URL", "http://localhost:3001,http://localhost:3000")

    ok_resp = MagicMock()
    ok_resp.content = b'{"success":true,"data":{"client_name":"AKRITI DC"}}'
    ok_resp.status_code = 200

    with patch("backend.app.routers.markify_attendance.httpx.AsyncClient") as mock_client_cls:
        mock_client = AsyncMock()
        mock_client.request.side_effect = [
            httpx.ConnectError("3001 refused"),
            ok_resp,
        ]
        mock_client_cls.return_value.__aenter__.return_value = mock_client

        client = TestClient(app)
        resp = client.get("/api/pathlab-attendance/health")

    assert resp.status_code == 200
    assert resp.json()["data"]["client_name"] == "AKRITI DC"
    called_urls = [c.args[1] for c in mock_client.request.call_args_list]
    assert called_urls == [
        "http://localhost:3001/api/v1/health",
        "http://localhost:3000/api/v1/health",
    ]


def test_docker_env_expands_host_docker_internal(monkeypatch):
    monkeypatch.setenv("MARKIFY_BASE_URL", "http://localhost:3001,http://localhost:3000")
    with patch("backend.app.routers.markify_attendance.os.path.exists", return_value=True):
        urls = markify_attendance._get_base_urls()
    assert urls == [
        "http://host.docker.internal:3001",
        "http://localhost:3001",
        "http://host.docker.internal:3000",
        "http://localhost:3000",
    ]


def test_staff_self_face_verify_and_register_after_first_login(monkeypatch, mock_db):
    from datetime import date
    from backend.app.core.security import hash_aadhar

    app = _build_test_app()
    staff_id = uuid.uuid4()
    valid_aadhaar = "123456789012"
    staff_user = SimpleNamespace(
        id=staff_id,
        role=RoleEnum.staff,
        staff_code="STAFF26009",
        name="Riya Sharma",
        email="riya@akritipathlab.in",
        mobile="9876543210",
        dob=date(1999, 3, 15),
        view_scope="own",
        aadhar_encrypted=hash_aadhar(valid_aadhaar),
        aadhar_last4="9012",
        face_registered=False,
    )

    app.dependency_overrides[get_current_user] = lambda: staff_user
    app.dependency_overrides[get_db] = lambda: mock_db

    monkeypatch.setenv("MARKIFY_API_KEY", "mk_live_valid_test_key")
    monkeypatch.setenv("MARKIFY_BASE_URL", "http://localhost:3001")

    def _fake_resp(content: bytes, status_code: int = 200):
        r = MagicMock()
        r.content = content
        r.status_code = status_code
        return r

    with patch("backend.app.routers.markify_attendance.httpx.AsyncClient") as mock_client_cls, \
         patch("backend.app.routers.markify_attendance.user_repo.update_user") as mock_update_user, \
         patch("backend.app.routers.markify_attendance.audit_service.log") as mock_audit_log:

        mock_client = AsyncMock()
        mock_client_cls.return_value.__aenter__.return_value = mock_client
        client = TestClient(app)

        # 1. Self verify-face works for staff
        mock_client.request.return_value = _fake_resp(b'{"success":true,"message":"Face verified successfully."}', 200)
        r = client.post("/api/pathlab-attendance/me/verify-face", json={"image": "data:image/jpeg;base64,AAA"})
        assert r.status_code == 200
        assert r.json()["success"] is True

        # 2. Mismatched Aadhaar is rejected before calling Markify
        r = client.post("/api/pathlab-attendance/me/register-face", json={
            "aadhaar": "999988887777",
            "image": "data:image/jpeg;base64,AAA",
        })
        assert r.status_code == 400
        assert "does not match" in r.json()["detail"].lower()

        # 3. Valid Aadhaar enrolls in Markify and updates face_registered=True
        mock_client.request.return_value = _fake_resp(b'{"success":true,"message":"Staff registered successfully (ID: 9)."}', 200)
        r = client.post("/api/pathlab-attendance/me/register-face", json={
            "aadhaar": valid_aadhaar,
            "image": "data:image/jpeg;base64,AAA",
        })
        assert r.status_code == 200
        body = r.json()
        assert body["face_registered"] is True
        assert body["employee_code"] == "STAFF26009"
        sent_payload = mock_client.request.call_args.kwargs["json"]
        assert sent_payload["employee_code"] == "STAFF26009"
        assert sent_payload["dob"] == "1999-03-15"
        assert sent_payload["aadhaar"] == valid_aadhaar
        mock_update_user.assert_called_once_with(mock_db, staff_id, face_registered=True)
        mock_audit_log.assert_called_once()
        mock_db.commit.assert_called_once()

        # 4. Subsequent attempt when already registered returns 409
        staff_user.face_registered = True
        r = client.post("/api/pathlab-attendance/me/register-face", json={
            "aadhaar": valid_aadhaar,
            "image": "data:image/jpeg;base64,AAA",
        })
        assert r.status_code == 409
