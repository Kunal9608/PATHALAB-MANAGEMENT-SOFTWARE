"""
Shared Pytest fixtures and strict isolated infrastructure guards.
Guarantees tests execute ONLY against local Docker PostgreSQL (127.0.0.1:5433/akriti_test)
and local Docker Redis (127.0.0.1:6380/1), never touching remote/production data.
"""
import os

# Override BEFORE importing backend.* so pydantic-settings binds to local Docker services
TEST_DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+psycopg2://postgres:postgres@127.0.0.1:5433/akriti_test?sslmode=disable",
)
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://127.0.0.1:6380/1")

if "127.0.0.1" not in TEST_DB_URL and "localhost" not in TEST_DB_URL:
    raise RuntimeError(f"REFUSING to run tests against non-local database: {TEST_DB_URL}")

os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["REDIS_URL"] = TEST_REDIS_URL
os.environ["REDIS_ENABLED"] = "true"
os.environ["ENVIRONMENT"] = "development"
os.environ["ENABLE_RECAPTCHA"] = "false"
os.environ["LOGIN_RATE_LIMIT"] = "1000/minute"
os.environ["ENABLE_CLAMAV"] = "false"
os.environ["CLAMAV_REQUIRED_IN_PROD"] = "true"
os.environ["STORAGE_BACKEND"] = "local"
os.environ["WHATSAPP_ENABLED"] = "false"
os.environ["WHATSAPP_SERVICE_URL"] = "http://127.0.0.1:1"
os.environ["JWT_SECRET_KEY"] = "test-suite-jwt-secret-key-min-32-chars-akriti-998877"
os.environ["SECRET_KEY"] = "test-suite-app-secret-key-min-32-chars-akriti-112233"

import uuid
from decimal import Decimal
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from backend.app.main import app
from backend.app.core.db import SessionLocal, engine
from backend.app.core.redis_client import get_redis, reset_redis
from backend.app.core.security import hash_password
from backend.app.models.user import User, RoleEnum, ViewScopeEnum
from backend.app.models.test import Test
from backend.app.models.doctor import Doctor
from backend.app.models.active_session import ActiveSession
from backend.app.services import notification_service
from backend.app.services.whatsapp_service import whatsapp_service

# Never dispatch external WhatsApp / Email notifications during automated test runs
notification_service.EMAIL_NOTIFICATIONS_ENABLED = False
notification_service.notify = lambda *args, **kwargs: None
whatsapp_service.send_text = lambda *args, **kwargs: False
whatsapp_service.send_document = lambda *args, **kwargs: False
whatsapp_service.send_otp = lambda *args, **kwargs: False
whatsapp_service._request = lambda *args, **kwargs: {}


@pytest.fixture(scope="session")
def test_redis():
    reset_redis(cooldown=False)
    r = get_redis()
    assert r is not None, "Local Docker Redis (127.0.0.1:6380/1) must be running for integration tests"
    r.flushdb()
    yield r
    r.flushdb()


@pytest.fixture(scope="function")
def db_session():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


@pytest.fixture(scope="session")
def client(test_redis):
    with TestClient(app) as c:
        yield c


def make_user(
    db,
    *,
    role: RoleEnum = RoleEnum.staff,
    view_scope: ViewScopeEnum = ViewScopeEnum.own,
    email: str | None = None,
    password: str = "AkritiSecurePass#2026",
    name: str | None = None,
    is_locked: bool = False,
) -> tuple[User, str]:
    uid = uuid.uuid4()
    short = uid.hex[:8]
    u = User(
        id=uid,
        role=role,
        staff_code=f"STAFF26{short[:5]}" if role == RoleEnum.staff else None,
        name=name or f"Test {role.value} {short}",
        email=(email or f"test_{role.value}_{short}@akritidiag.in").lower(),
        password_hash=hash_password(password),
        mobile=f"90000{int(short, 16) % 100000:05d}",
        view_scope=view_scope,
        is_active=True,
        must_reset_password=False,
        is_locked=is_locked,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u, password


def make_test_item(db, *, name: str | None = None, price: Decimal = Decimal("450.00")) -> Test:
    short = uuid.uuid4().hex[:6].upper()
    t = Test(
        id=uuid.uuid4(),
        test_code=f"TST{short}",
        name=name or f"Complete Blood Count {short}",
        price=price,
        category="Hematology",
        is_active=True,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def make_doctor(db, *, commission_pct: Decimal = Decimal("10.00")) -> Doctor:
    short = uuid.uuid4().hex[:6].upper()
    d = Doctor(
        id=uuid.uuid4(),
        name=f"Dr. Test {short}",
        clinic_name=f"Clinic {short}",
        commission_pct=commission_pct,
        is_active=True,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    return d


def login_and_get_csrf(client: TestClient, email: str, password: str) -> str:
    """Authenticate via real /api/v1/auth/login and return CSRF token (cookies stored in client jar)."""
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    assert resp.status_code == 200, f"Login failed: {resp.status_code} {resp.text}"
    data = resp.json()
    assert "access_token" not in data, "Raw access_token leaked in JSON body"
    assert "refresh_token" not in data, "Raw refresh_token leaked in JSON body"
    csrf = resp.cookies.get("csrf_token") or data.get("csrf_token") or ""
    assert csrf, "Missing CSRF token on login response"
    return csrf
