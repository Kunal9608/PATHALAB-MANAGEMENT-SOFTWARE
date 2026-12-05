"""Distributed SlowAPI rate limiter — strictly Redis-backed in production (fails closed on Redis outage)."""
import logging
import os
from fastapi import HTTPException, Request
from slowapi import Limiter
from backend.app.dependencies import get_client_ip


def get_payment_rate_limit_key(request: Request) -> str:
    """
    Rate-limit authenticated payment calls per verified user ID instead of shared clinic NAT IP
    so busy hospitals/clinics behind one router never cross-throttle cashiers.
    """
    try:
        token = None
        auth = request.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            token = auth.split(" ", 1)[1].strip()
        if not token:
            token = request.cookies.get("access_token")
        if token:
            from backend.app.core.security import decode_token
            payload = decode_token(token)
            sub = payload.get("sub")
            if sub:
                return f"usr:{sub}"
    except Exception:
        pass
    return f"ip:{get_client_ip(request)}"

from backend.app.config import settings as _settings

_logger = logging.getLogger("akriti.limiter")

_env = (getattr(_settings, "ENVIRONMENT", None) or os.getenv("ENVIRONMENT") or "development").strip().lower()
_is_prod = _env in ("prod", "production", "prd")
_redis_url = (getattr(_settings, "REDIS_URL", None) or os.getenv("REDIS_URL") or "").strip()
_redis_enabled_cfg = getattr(_settings, "REDIS_ENABLED", None)
_redis_enabled = (
    bool(_redis_enabled_cfg)
    if _redis_enabled_cfg is not None
    else (os.getenv("REDIS_ENABLED", "true").strip().lower() in ("true", "1", "yes"))
)


def _redis_ssl_kwargs() -> dict:
    if not _redis_url.startswith("rediss://"):
        return {}
    import ssl

    verify_ssl = os.getenv("REDIS_SSL_VERIFY", "true").lower() in ("true", "1", "yes")
    opts = {"ssl_cert_reqs": ssl.CERT_REQUIRED if verify_ssl else ssl.CERT_NONE}
    ca_certs = os.getenv("REDIS_SSL_CA_CERTS")
    if ca_certs and os.path.exists(ca_certs):
        opts["ssl_ca_certs"] = ca_certs
    return opts


def _probe_redis() -> bool:
    if not _redis_enabled or not _redis_url:
        return False
    if os.getenv("RENDER") and _redis_url in ("redis://localhost:6379/0", "redis://localhost:6379", ""):
        return False
    try:
        import redis
        kwargs = {"socket_connect_timeout": 1.5, "socket_timeout": 1.5, **_redis_ssl_kwargs()}
        r = redis.from_url(_redis_url, **kwargs)
        r.ping()
        return True
    except Exception as exc:
        _logger.warning(f"Limiter Redis probe failed: {exc}")
        return False


use_redis = _probe_redis()
_storage_opts = _redis_ssl_kwargs()

if use_redis:
    limiter = Limiter(
        key_func=get_client_ip,
        storage_uri=_redis_url,
        storage_options=_storage_opts,
        swallow_errors=not _is_prod,
    )
elif _is_prod:
    # Configure with Redis URI and swallow_errors=False so any rate-limited request fails closed
    limiter = Limiter(
        key_func=get_client_ip,
        storage_uri=_redis_url or "redis://127.0.0.1:0/0",
        storage_options=_storage_opts,
        swallow_errors=False,
    )
else:
    # Development / non-prod local fallback only
    limiter = Limiter(key_func=get_client_ip)


def require_prod_limiter_ready() -> None:
    """Explicit fail-closed guard for production endpoints relying on distributed rate limiting."""
    env_now = (getattr(_settings, "ENVIRONMENT", None) or os.getenv("ENVIRONMENT") or "development").strip().lower()
    if env_now not in ("prod", "production", "prd"):
        return
    from backend.app.core.redis_client import get_redis
    r = get_redis()
    if r is None:
        raise HTTPException(
            status_code=503,
            detail="Rate limiting backend temporarily unavailable",
            headers={"Retry-After": "15"},
        )
