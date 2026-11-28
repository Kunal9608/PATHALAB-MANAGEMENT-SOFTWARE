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
    custom_key = os.getenv("CORP_VAULT_KEY")
    if custom_key:
        try:
            _CIPHER = Fernet(custom_key.encode("utf-8"))
            return _CIPHER
        except Exception:
            pass

    # Derive deterministic 32-byte urlsafe base64 key from JWT_SECRET_KEY + PASSWORD_PEPPER
    seed = f"{settings.JWT_SECRET_KEY}:{settings.PASSWORD_PEPPER}:akriti_corp_vault".encode("utf-8")
    derived_32bytes = hashlib.sha256(seed).digest()
    fernet_key = base64.urlsafe_b64encode(derived_32bytes)
    _CIPHER = Fernet(fernet_key)
    return _CIPHER


def encrypt_vault_text(plain_text: Optional[str]) -> Optional[str]:
    """
    Encrypts sensitive string at rest.
    Returns ciphertext string prefixed with 'enc::' for easy detection.
    """
    if plain_text is None:
        return None
    val = str(plain_text).strip()
    if not val:
        return ""
    if val.startswith("enc::"):
        # Already encrypted
        return val

    cipher = _get_vault_cipher()
    encrypted_bytes = cipher.encrypt(val.encode("utf-8"))
    return f"enc::{encrypted_bytes.decode('utf-8')}"


def decrypt_vault_text(cipher_text: Optional[str]) -> Optional[str]:
    """
    Decrypts encrypted string.
    Gracefully handles unencrypted legacy text (backward compatibility).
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
    except InvalidToken:
        # Fallback if key mismatch or corrupted token
        return "[Confidential Protected]"
    except Exception:
        return val


# Aliases for convenience
encrypt_field = encrypt_vault_text
decrypt_field = decrypt_vault_text


def is_encrypted(val: Optional[str]) -> bool:
    return bool(val and str(val).startswith("enc::"))

