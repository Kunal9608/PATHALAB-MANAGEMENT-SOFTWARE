"""
Shared effective lab settings loader/saver.
Merges environment defaults (`backend.app.config.settings`) with persisted overrides
in Redis (`akriti:lab_settings_overlay`) and local disk (`uploads/lab_settings.json`).
"""
import json
import logging
import sys
import threading
import time
from pathlib import Path

from backend.app.config import settings

logger = logging.getLogger("akriti.lab_settings")

_LAB_SETTINGS_FILE = Path("uploads/lab_settings.json")
_REDIS_KEY = "akriti:lab_settings_overlay"
_CACHE_TTL_SEC = 10.0
_CACHE_LOCK = threading.Lock()
_REFRESH_LOCK = threading.Lock()
_MEM_OVERLAY: dict = {}
_EFF_SNAPSHOT: dict = {}
_MEM_LOADED: bool = False
_MEM_LOADED_AT: float = 0.0


def _build_effective_snapshot(overlay: dict) -> dict:
    notif_mod = sys.modules.get("backend.app.services.notification_service")
    if "email_notifications_enabled" in overlay and overlay["email_notifications_enabled"] is not None:
        email_enabled = bool(overlay["email_notifications_enabled"])
        if notif_mod is not None:
            notif_mod.EMAIL_NOTIFICATIONS_ENABLED = email_enabled
    elif notif_mod is not None:
        email_enabled = bool(getattr(notif_mod, "EMAIL_NOTIFICATIONS_ENABLED", True))
    else:
        email_enabled = True

    def _coerce_text(val, default: str = "") -> str:
        if val is None:
            return default
        if isinstance(val, str):
            return val.strip()
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return str(val).strip()
        return default

    gstin_val = overlay["lab_gstin"] if "lab_gstin" in overlay else settings.LAB_GSTIN

    return {
        "lab_name": _coerce_text(overlay.get("lab_name")) or _coerce_text(settings.LAB_NAME, "PATHLAB"),
        "lab_upi_vpa": _coerce_text(overlay.get("lab_upi_vpa")) or _coerce_text(settings.LAB_UPI_VPA, ""),
        "lab_phone": _coerce_text(overlay.get("lab_phone")) or _coerce_text(settings.LAB_PHONE, ""),
        "lab_address": _coerce_text(overlay.get("lab_address")) or _coerce_text(settings.LAB_ADDRESS, ""),
        "lab_gstin": _coerce_text(gstin_val, "") if "lab_gstin" in overlay else _coerce_text(settings.LAB_GSTIN, ""),
        "report_footer": _coerce_text(overlay.get("report_footer"), ""),
        "email_notifications_enabled": bool(email_enabled),
        "recaptcha_site_key": settings.RECAPTCHA_SITE_KEY,
        "recaptcha_enabled": bool(settings.ENABLE_RECAPTCHA),
    }


def invalidate_lab_settings_cache() -> None:
    """Clear in-process lab settings cache (used after direct external updates/tests)."""
    global _MEM_LOADED, _MEM_LOADED_AT, _MEM_OVERLAY, _EFF_SNAPSHOT
    with _CACHE_LOCK:
        _MEM_OVERLAY = {}
        _EFF_SNAPSHOT = {}
        _MEM_LOADED = False
        _MEM_LOADED_AT = 0.0


def _refresh_cache_locked() -> tuple[dict, dict]:
    global _MEM_OVERLAY, _EFF_SNAPSHOT, _MEM_LOADED, _MEM_LOADED_AT
    loaded: dict = {}
    found = False
    try:
        from backend.app.core.redis_client import get_redis
        r = get_redis()
        if r:
            cached = r.get(_REDIS_KEY)
            if cached:
                loaded = json.loads(cached)
                found = True
    except Exception:
        pass

    if not found and _LAB_SETTINGS_FILE.is_file():
        try:
            loaded = json.loads(_LAB_SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            loaded = {}

    clean_overlay = dict(loaded) if isinstance(loaded, dict) else {}
    snapshot = _build_effective_snapshot(clean_overlay)
    with _CACHE_LOCK:
        _MEM_OVERLAY = clean_overlay
        _EFF_SNAPSHOT = snapshot
        _MEM_LOADED = True
        _MEM_LOADED_AT = time.monotonic()
        return dict(_MEM_OVERLAY), dict(_EFF_SNAPSHOT)


def _get_cached_or_refresh() -> tuple[dict, dict]:
    now = time.monotonic()
    if _MEM_LOADED and (now - _MEM_LOADED_AT) < _CACHE_TTL_SEC:
        with _CACHE_LOCK:
            if _MEM_LOADED and (now - _MEM_LOADED_AT) < _CACHE_TTL_SEC:
                return dict(_MEM_OVERLAY), dict(_EFF_SNAPSHOT)

    # Single-flight non-blocking refresh: at 10k req/s only 1 thread hits Redis/disk,
    # while concurrent requests immediately read the previous valid in-memory snapshot.
    if _MEM_LOADED:
        if not _REFRESH_LOCK.acquire(blocking=False):
            with _CACHE_LOCK:
                return dict(_MEM_OVERLAY), dict(_EFF_SNAPSHOT)
        try:
            if (time.monotonic() - _MEM_LOADED_AT) < _CACHE_TTL_SEC:
                with _CACHE_LOCK:
                    return dict(_MEM_OVERLAY), dict(_EFF_SNAPSHOT)
            return _refresh_cache_locked()
        finally:
            _REFRESH_LOCK.release()

    with _REFRESH_LOCK:
        if _MEM_LOADED:
            with _CACHE_LOCK:
                return dict(_MEM_OVERLAY), dict(_EFF_SNAPSHOT)
        return _refresh_cache_locked()


def load_persisted_lab_settings() -> dict:
    """Load persisted operational lab settings with stampede-free RAM TTL cache (0 DB queries)."""
    overlay, _ = _get_cached_or_refresh()
    return overlay


def save_persisted_lab_settings(data: dict) -> None:
    """Persist operational lab settings to RAM cache, Redis, and durable local storage."""
    global _MEM_OVERLAY, _EFF_SNAPSHOT, _MEM_LOADED, _MEM_LOADED_AT
    clean_data = dict(data) if isinstance(data, dict) else {}
    snapshot = _build_effective_snapshot(clean_data)
    with _CACHE_LOCK:
        _MEM_OVERLAY = dict(clean_data)
        _EFF_SNAPSHOT = snapshot
        _MEM_LOADED = True
        _MEM_LOADED_AT = time.monotonic()

    try:
        from backend.app.core.redis_client import get_redis
        r = get_redis()
        if r:
            r.set(_REDIS_KEY, json.dumps(clean_data))
    except Exception:
        pass

    try:
        import os

        _LAB_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = _LAB_SETTINGS_FILE.with_name(f".{_LAB_SETTINGS_FILE.name}.{os.getpid()}.tmp")
        tmp_file.write_text(json.dumps(clean_data, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp_file, 0o600)
        except OSError:
            pass
        os.replace(tmp_file, _LAB_SETTINGS_FILE)
    except Exception as e:
        logger.warning(f"Failed to persist lab settings to disk: {e}")


def get_effective_lab_settings() -> dict:
    """Return effective settings merging environment defaults with persisted overrides in O(1)."""
    overlay, snapshot = _get_cached_or_refresh()
    notif_mod = sys.modules.get("backend.app.services.notification_service")
    if "email_notifications_enabled" in overlay and overlay["email_notifications_enabled"] is not None:
        eff = bool(overlay["email_notifications_enabled"])
        snapshot["email_notifications_enabled"] = eff
        if notif_mod is not None:
            notif_mod.EMAIL_NOTIFICATIONS_ENABLED = eff
    elif notif_mod is not None:
        snapshot["email_notifications_enabled"] = bool(
            getattr(notif_mod, "EMAIL_NOTIFICATIONS_ENABLED", True)
        )
    return snapshot
