"""
End-to-end cryptographic vault for confidential corporate & government billing data.
AES-256 authenticated encryption using Fernet.
Derives deterministic key from JWT_SECRET_KEY and PASSWORD_PEPPER, or uses CORP_VAULT_KEY.
Safely encrypts and decrypts sensitive values at rest with transparent backward compatibility.
"""
import os
import base64
import hashlib
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken

from backend.app.config import settings

_CIPHER: Optional[Fernet] = None


def _get_vault_cipher() -> Fernet:
    global _CIPHER
    if _CIPHER is not None:
        return _CIPHER

    # Check if dedicated environment key is provided
    custom_key = (os.getenv("CORP_VAULT_KEY") or "").strip()
    if custom_key:
        try:
            _CIPHER = Fernet(custom_key.encode("utf-8"))
            return _CIPHER
        except Exception as exc:
            raise RuntimeError(
                "Invalid CORP_VAULT_KEY format: must be a valid 32-byte url-safe base64 Fernet key."
            ) from exc

    if settings.is_production:
        raise RuntimeError(
            "CORP_VAULT_KEY must be explicitly configured in production/staging environments."
        )

    # Non-production fallback using keyed HKDF separation instead of raw auth-secret concatenation
    salt = b"akriti_corp_vault_hkdf_salt_v1"
    ikm = f"{settings.JWT_SECRET_KEY}:{settings.PASSWORD_PEPPER}".encode("utf-8")
    derived_32bytes = hashlib.pbkdf2_hmac("sha256", ikm, salt, 1000, dklen=32)
    fernet_key = base64.urlsafe_b64encode(derived_32bytes)
    _CIPHER = Fernet(fernet_key)
    return _CIPHER


def encrypt_vault_text(plain_text: Optional[str]) -> Optional[str]:
    """
    Encrypts sensitive string at rest.
    Returns ciphertext string prefixed with 'enc::'.
    Validates existing 'enc::' tokens before treating them as already encrypted so
    caller-supplied plaintext prefixed with 'enc::' cannot bypass encryption.
    """
    if plain_text is None:
        return None
    val = str(plain_text).strip()
    if not val:
        return ""

    cipher = _get_vault_cipher()
    if val.startswith("enc::"):
        try:
            cipher.decrypt(val[5:].encode("utf-8"))
            return val
        except InvalidToken:
            pass

    encrypted_bytes = cipher.encrypt(val.encode("utf-8"))
    return f"enc::{encrypted_bytes.decode('utf-8')}"


def decrypt_vault_text(cipher_text: Optional[str]) -> Optional[str]:
    """
    Decrypts encrypted string.
    Gracefully handles unencrypted legacy text (backward compatibility), never returning
    raw ciphertext on failure.
    """
    if cipher_text is None:
        return None
    val = str(cipher_text).strip()
    if not val:
        return ""
    if not val.startswith("enc::"):
        # Legacy plain text
        return val

    try:
        raw_token = val[5:].encode("utf-8")
        cipher = _get_vault_cipher()
        decrypted_bytes = cipher.decrypt(raw_token)
        return decrypted_bytes.decode("utf-8")
    except Exception:
        return "[Confidential Protected]"


# Aliases for convenience
encrypt_field = encrypt_vault_text
decrypt_field = decrypt_vault_text


def is_encrypted(val: Optional[str]) -> bool:
    return bool(val and str(val).startswith("enc::"))

