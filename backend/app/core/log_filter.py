"""Logging Redaction Filter — prevents credentials, tokens, cookies, or Aadhaar leaking into logs."""
import logging
import re

_SENSITIVE_PATTERNS = [
    (re.compile(r"(Bearer\s+)[A-Za-z0-9\-_\.=]+", re.IGNORECASE), r"\1[REDACTED]"),
    (
        re.compile(
            r"(['\"]?(?:password|password_hash|jwt_secret|secret_key|api_key|refresh_token|access_token|csrf_token|otp_code|otp|reset_token|temp_password|aadhar|aadhaar|authorization|cashfree_client_id|cashfree_client_secret|x-client-id|x-client-secret|x-webhook-signature|payment_session_id)['\"]?\s*[:=]\s*['\"]?)([^'\",\s\}\)]+)",
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(postgresql(?:\+\w+)?://[^:\s]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1[REDACTED]\3"),
    (re.compile(r"(rediss?://[^:\s]*:)([^@\s]+)(@)", re.IGNORECASE), r"\1[REDACTED]\3"),
]


def redact_sensitive_text(text_val: str) -> str:
    out = str(text_val)
    for pattern, repl in _SENSITIVE_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class SensitiveDataRedactingFilter(logging.Filter):
    """Sanitizes log records and formatted messages against secret leakage."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = redact_sensitive_text(record.msg)
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        redact_sensitive_text(a) if isinstance(a, str) else a
                        for a in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        k: (redact_sensitive_text(v) if isinstance(v, str) else v)
                        for k, v in record.args.items()
                    }
        except Exception:
            pass
        return True
