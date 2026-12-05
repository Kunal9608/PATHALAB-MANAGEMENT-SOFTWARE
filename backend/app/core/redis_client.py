"""Redis client — resilient connection management with connection pooling, automatic retry cooldown and fallback."""
import os
import time
import logging
import threading
from typing import Optional

_logger = logging.getLogger("akriti.redis")
_redis_lock = threading.Lock()
_redis_pool = None
_redis_client = None
_last_fail_time = 0.0
RECONNECT_COOLDOWN_SECONDS = 15.0


def get_redis():
    """
    Returns a thread-safe Redis client instance with BlockingConnectionPool.
    If Redis is unavailable or disabled, returns None without raising unhandled exceptions.
    """
    global _redis_pool, _redis_client, _last_fail_time
    if _redis_client is not None:
        return _redis_client

    with _redis_lock:
        if _redis_client is not None:
            return _redis_client

        now = time.time()
        if (now - _last_fail_time) < RECONNECT_COOLDOWN_SECONDS:
            return None

        try:
            from backend.app.config import settings

            if not getattr(settings, "REDIS_ENABLED", True):
                return None

            redis_url = getattr(settings, "REDIS_URL", "")
            if not redis_url:
                return None

            if os.getenv("RENDER") and redis_url in ("redis://localhost:6379/0", "redis://localhost:6379", ""):
                _last_fail_time = now + 86400
                _logger.info("Render environment detected without external REDIS_URL configured; using in-memory fallback.")
                return None

            import redis

            from backend.app.config import settings as _settings
            pool_max_conn = max(64, int(getattr(_settings, "REDIS_MAX_CONNECTIONS", 512)))
            kwargs = {
                "decode_responses": True,
                "socket_connect_timeout": 3.0,
                "socket_timeout": 5.0,
                "health_check_interval": 30,
                "max_connections": pool_max_conn,
                "timeout": 5.0,
            }

            if redis_url.startswith("rediss://"):
                import ssl
                verify_ssl = os.getenv("REDIS_SSL_VERIFY", "true").lower() in ("true", "1", "yes")
                kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED if verify_ssl else ssl.CERT_NONE
                ca_certs = os.getenv("REDIS_SSL_CA_CERTS")
                if ca_certs and os.path.exists(ca_certs):
                    kwargs["ssl_ca_certs"] = ca_certs

            _redis_pool = redis.BlockingConnectionPool.from_url(redis_url, **kwargs)
            r = redis.Redis(connection_pool=_redis_pool)
            r.ping()
            _redis_client = r
            _last_fail_time = 0.0
            return r
        except Exception as e:
            _last_fail_time = now
            _redis_client = None
            _redis_pool = None
            _logger.debug(f"Redis unavailable ({e}), retrying in {RECONNECT_COOLDOWN_SECONDS}s")
            return None


def reset_redis(cooldown: bool = True):
    """Invalidate cached client on runtime connection drops and cleanly close old socket pool."""
    global _redis_pool, _redis_client, _last_fail_time
    old_pool = None
    with _redis_lock:
        old_pool = _redis_pool
        _redis_pool = None
        _redis_client = None
        _last_fail_time = time.time() if cooldown else 0.0
    if old_pool is not None:
        try:
            old_pool.disconnect()
        except Exception:
            pass
