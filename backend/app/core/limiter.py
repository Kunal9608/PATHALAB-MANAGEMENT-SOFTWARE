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

_logger = logging.getLogger("akriti.limiter")

_env = (os.getenv("ENVIRONMENT") or "development").strip().lower()
_is_prod = _env in ("prod", "production", "prd")
_redis_url = (os.getenv("REDIS_URL") or "").strip()
_redis_enabled = (os.getenv("REDIS_ENABLED", "true").strip().lower() in ("true", "1", "yes"))


def _probe_redis() -> bool:
    if not _redis_enabled or not _redis_url:
        return False
    if os.getenv("RENDER") and _redis_url in ("redis://localhost:6379/0", "redis://localhost:6379", ""):
        return False
    try:
        import redis
        kwargs = {"socket_connect_timeout": 1.5, "socket_timeout": 1.5}
        if _redis_url.startswith("rediss://"):
            import ssl
            verify_ssl = os.getenv("REDIS_SSL_VERIFY", "true").lower() in ("true", "1", "yes")
            kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED if verify_ssl else ssl.CERT_NONE
            ca_certs = os.getenv("REDIS_SSL_CA_CERTS")
            if ca_certs and os.path.exists(ca_certs):
                kwargs["ssl_ca_certs"] = ca_certs
        r = redis.from_url(_redis_url, **kwargs)
        r.ping()
        return True
    except Exception as exc:
        _logger.warning(f"Limiter Redis probe failed: {exc}")
        return False


use_redis = _probe_redis()

if use_redis:
    limiter = Limiter(key_func=get_client_ip, storage_uri=_redis_url, swallow_errors=not _is_prod)
elif _is_prod:
    # Configure with Redis URI and swallow_errors=False so any rate-limited request fails closed
    limiter = Limiter(
        key_func=get_client_ip,
        storage_uri=_redis_url or "redis://127.0.0.1:0/0",
        swallow_errors=False,
    )
else:
    # Development / non-prod local fallback only
    limiter = Limiter(key_func=get_client_ip)


def require_prod_limiter_ready() -> None:
    """Explicit fail-closed guard for production endpoints relying on distributed rate limiting."""
    env_now = (os.getenv("ENVIRONMENT") or "development").strip().lower()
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
