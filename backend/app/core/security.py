"""
Security utilities: password hashing, JWT encode/decode, OTP generation.
"""
import os
import random
import string
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from typing import Optional, Any, Dict

import jwt
from jwt.exceptions import PyJWTError as JWTError
import bcrypt
from argon2 import PasswordHasher
from typing import Tuple

ph = PasswordHasher()

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__))))))
from backend.app.config import settings


def _apply_pepper(password: str) -> str:
    """Combines password and pepper using HMAC-SHA256 before hashing."""
    pepper = settings.PASSWORD_PEPPER.encode('utf-8')
    return hmac.new(pepper, password.encode('utf-8'), hashlib.sha256).hexdigest()

def hash_password(plain: str) -> str:
    return ph.hash(_apply_pepper(plain))


def verify_password(plain: str, hashed: str) -> Tuple[bool, bool]:
    """
    Returns (is_valid, needs_rehash).
    Handles automatic bcrypt migration and Argon2 parameter upgrades.
    """
    if not plain or not hashed or not isinstance(hashed, str):
        return (False, False)

    if hashed.startswith("$2"):
        # Legacy bcrypt hash
        pw_bytes = plain.encode('utf-8')
        hashed_bytes = hashed.encode('utf-8')
        try:
            is_valid = bcrypt.checkpw(pw_bytes, hashed_bytes)
            return (is_valid, is_valid)  # If valid, requires immediate rehash
        except Exception:
            return (False, False)
            
    # Argon2id verification
    try:
        is_valid = ph.verify(hashed, _apply_pepper(plain))
        needs_rehash = ph.check_needs_rehash(hashed)
        return (is_valid, needs_rehash)
    except Exception:
        return (False, False)


# Precomputed constant Argon2id dummy hash for timing attack mitigation (SEC-06).
DUMMY_ARGON2_HASH = ph.hash("PathLabOS-TimingMitigation-DummyHash-Argon2id-Constant")


def verify_dummy_password(plain: str) -> None:
    """Performs dummy Argon2id verification for nonexistent accounts to prevent timing enumeration."""
    try:
        ph.verify(DUMMY_ARGON2_HASH, _apply_pepper(plain))
    except Exception:
        pass


def normalize_aadhar(aadhar: str) -> str:
    """Normalize Aadhaar identifier: strip whitespace and hyphens, require exactly 12 digits."""
    if not aadhar:
        raise ValueError("Aadhaar identifier cannot be empty")
    import re
    cleaned = re.sub(r"[\s\-]", "", str(aadhar).strip())
    if not re.match(r"^\d{12}$", cleaned):
        raise ValueError("Aadhaar must be exactly 12 digits")
    return cleaned


def hash_aadhar(aadhar: str) -> bytes:
    """
    Keyed HMAC-SHA256 for Aadhaar deduplication and matching (SEC-03).
    Uses dedicated high-entropy AADHAAR_PEPPER from settings.
    """
    cleaned = normalize_aadhar(aadhar)
    pepper = settings.AADHAAR_PEPPER
    if not pepper:
        pepper = "dev-fallback-aadhaar-hmac-pepper-never-in-production"
    return hmac.new(pepper.encode("utf-8"), cleaned.encode("utf-8"), hashlib.sha256).digest()


def legacy_hash_aadhar(aadhar: str) -> bytes:
    """
    Legacy unsalted SHA-256 digest for backward-compatibility lookup of existing records.
    Used exclusively for duplicate-check migrations.
    """
    cleaned = normalize_aadhar(aadhar)
    return hashlib.sha256(cleaned.encode("utf-8")).digest()


def create_access_token(user_id: str, role: str, session_id: Optional[str] = None) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=settings.JWT_ACCESS_EXPIRE_MINUTES)
    payload = {
        "sub": str(user_id),
        "role": role,
        "exp": expire,
        "type": "access",
    }
    if session_id:
        payload["sid"] = str(session_id)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_refresh_token(user_id: str, session_id: Optional[str] = None) -> str:
    import uuid
    expire = datetime.now(timezone.utc) + timedelta(hours=settings.JWT_REFRESH_EXPIRE_HOURS)
    payload = {
        "sub": str(user_id),
        "exp": expire,
        "jti": str(uuid.uuid4()),
        "type": "refresh",
    }
    if session_id:
        payload["sid"] = str(session_id)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def create_short_lived_token(
    user_id: str,
    purpose: str = "password_reset",
    minutes: int = 10,
    extra_claims: Optional[Dict[str, Any]] = None,
) -> str:
    import uuid
    expire = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    payload: Dict[str, Any] = {
        "sub": str(user_id),
        "exp": expire,
        "purpose": purpose,
        "type": "short",
        "jti": str(uuid.uuid4()),
    }
    if extra_claims:
        for k, v in extra_claims.items():
            if k not in ("sub", "exp", "purpose", "type", "jti"):
                payload[k] = v
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_token(token: str) -> Dict[str, Any]:
    """Raises JWTError if invalid or expired."""
    return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])


def generate_otp(length: int = 6) -> str:
    import secrets
    return "".join(secrets.choice(string.digits) for _ in range(length))


def generate_temp_password(length: int = 12) -> str:
    """Generate a CSPRNG temporary password satisfying the 8–128 character policy."""
    import secrets
    target_len = max(8, min(128, int(length or 12)))
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    symbols = "!@#$%^&*"
    pool = upper + lower + digits + symbols
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(symbols),
    ] + [secrets.choice(pool) for _ in range(target_len - 4)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def hash_otp(otp: str, purpose: str = "", email: str = "") -> str:
    """Compute keyed HMAC-SHA256 OTP digest bound to application secret, purpose, and normalized email."""
    msg = f"{(purpose or '').strip().lower()}:{(email or '').strip().lower()}:{(otp or '').strip()}"
    hmac_key = (getattr(settings, "SECRET_KEY", None) or settings.JWT_SECRET_KEY).encode("utf-8")
    return hmac.new(
        hmac_key,
        msg.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def verify_otp(plain: str, hashed: str, purpose: str = "", email: str = "") -> bool:
    """Constant-time verification of keyed HMAC-SHA256 OTP digest."""
    expected = hash_otp(plain, purpose=purpose, email=email)
    return hmac.compare_digest(expected, hashed or "")


def hash_token(token: str) -> str:
    """Used to store refresh tokens hashed (never raw)."""
    return hashlib.sha256(token.encode()).hexdigest()


def sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


def canonical_json(data: dict) -> str:
    """Stable JSON serialization for hash-chaining."""
    return json.dumps(data, sort_keys=True, default=str, ensure_ascii=True)


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection characters (=, +, -, @, tab, CR, LF) on CSV export."""
    s = "" if value is None else str(value)
    if s and (
        s.lstrip(" \t\r\n\x0b\x0c").startswith(("=", "+", "-", "@"))
        or s.startswith(("\t", "\r", "\n"))
    ):
        return "'" + s
    return s


_COMMON_BREACHED_PASSWORDS = frozenset({
    "password1234", "password12345", "123456789012", "qwerty123456",
    "admin1234567", "akriti123456", "akritilab123", "welcome12345",
    "letmein12345", "diagnostics1", "pathlab12345", "changeme1234",
})


_WEAK_PREDICTABLE_SUBSTRINGS = (
    "password", "qwerty", "123456", "letmein", "welcome", "changeme", "admin123", "pathlab123",
)


def validate_password_policy(password: str) -> bool:
    """Password policy: 8-128 chars, not all whitespace, and not in breached/weak deny-lists."""
    if not isinstance(password, str):
        return False
    if len(password) < 8 or len(password) > 128:
        return False
    if password.isspace() or not password.strip():
        return False
    lowered = password.strip().lower()
    if lowered in _COMMON_BREACHED_PASSWORDS:
        return False
    if any(sub in lowered for sub in _WEAK_PREDICTABLE_SUBSTRINGS):
        return False
    return True
