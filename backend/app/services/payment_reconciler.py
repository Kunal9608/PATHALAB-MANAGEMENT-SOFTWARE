"""
Autonomous Background Cashfree Reconciler.

Continuously reconciles REFUND_PENDING (and stale pending/active) Patient UPI orders
and Corporate Payment Links outside DB locks so refund completion (REFUNDED / FAILED)
and Email + WhatsApp notifications update automatically in real time — even if
webhooks are delayed, missed, or no admin opens Track Payments.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Tuple

logger = logging.getLogger("akriti.payment_reconciler")

_reconciler_stop = threading.Event()
_reconciler_wake = threading.Event()
_reconciler_thread: threading.Thread | None = None
_ACTIVE_INTERVAL_SEC = 2.0
_IDLE_INTERVAL_SEC = 20.0
_LOCK_KEY = "akriti:pay_reconciler:tick"
_ORPHAN_SWEEP_LOCK_KEY = "akriti:pay_reconciler:orphan_sweep:lock"
_ORPHAN_SWEEP_COOLDOWN_KEY = "akriti:pay_reconciler:orphan_sweep:cooldown"
_LAST_ORPHAN_SWEEP_AT = 0.0
_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
_RENEW_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"


def wake_payment_reconciler() -> None:
    """Wake the reconciler loop promptly after a refund or async payment is initiated."""
    _reconciler_wake.set()


def _try_acquire_distributed_tick_lock(key: str = _LOCK_KEY, ttl_seconds: int = 45) -> str | None:
    """
    Acquire unique-owner distributed Redis lease so multi-worker deployments never overlap.
    Fails CLOSED (returns None) whenever Redis is enabled or in production and unavailable.
    """
    owner = uuid.uuid4().hex
    try:
        from backend.app.config import settings
        from backend.app.core.redis_client import get_redis

        r = get_redis()
        if r is None:
            if getattr(settings, "REDIS_ENABLED", True) or getattr(settings, "is_production", False):
                logger.warning("Distributed lock %s skipped (fail-closed: Redis unavailable)", key)
                return None
            return owner
        return owner if r.set(key, owner, nx=True, ex=max(10, int(ttl_seconds))) else None
    except Exception as exc:
        logger.warning("Distributed lock %s failed closed on Redis error: %s", key, exc)
        return None


def _renew_distributed_tick_lock(owner: str | None, key: str = _LOCK_KEY, ttl_seconds: int = 45) -> None:
    if not owner:
        return
    try:
        from backend.app.core.redis_client import get_redis

        r = get_redis()
        if r is not None:
            r.eval(_RENEW_LUA, 1, key, owner, int(ttl_seconds))
    except Exception:
        pass


def _release_distributed_tick_lock(owner: str | None, key: str = _LOCK_KEY) -> None:
    if not owner:
        return
    try:
        from backend.app.core.redis_client import get_redis

        r = get_redis()
        if r is not None:
            r.eval(_RELEASE_LUA, 1, key, owner)
    except Exception:
        pass


def _should_run_orphan_sweep(interval_seconds: int) -> bool:
    """Cluster-wide distributed cadence guard so only one worker sweeps orphans per interval."""
    global _LAST_ORPHAN_SWEEP_AT
    try:
        from backend.app.config import settings
        from backend.app.core.redis_client import get_redis

        r = get_redis()
        if r is None:
            if getattr(settings, "REDIS_ENABLED", True) or getattr(settings, "is_production", False):
                return False
            now = time.monotonic()
            if now - _LAST_ORPHAN_SWEEP_AT >= interval_seconds:
                _LAST_ORPHAN_SWEEP_AT = now
                return True
            return False
        # Atomic NX+EX claim guarantees exactly-once scheduled trigger across workers
        return bool(r.set(_ORPHAN_SWEEP_COOLDOWN_KEY, "1", nx=True, ex=max(5, int(interval_seconds))))
    except Exception as exc:
        logger.warning("Orphan sweep schedule gate failed closed: %s", exc)
        return False


def _run_scheduled_orphan_sweep(settings) -> bool:
    """Execute bounded 36h orphan auto-refund sweep under dedicated distributed mutex."""
    global _LAST_ORPHAN_SWEEP_AT
    if not getattr(settings, "ORPHAN_PAYMENT_AUTO_REFUND_ENABLED", True):
        return False
    interval_sec = max(10, int(getattr(settings, "ORPHAN_PAYMENT_SWEEP_INTERVAL_SECONDS", 300) or 300))
    if not _should_run_orphan_sweep(interval_sec):
        return False

    orphan_owner = _try_acquire_distributed_tick_lock(_ORPHAN_SWEEP_LOCK_KEY, ttl_seconds=120)
    if not orphan_owner:
        return False
    has_backlog = False
    try:
        from backend.app.services import payment_service

        batch_limit = 50
        res_orphan = payment_service.sweep_orphan_paid_attempts_for_auto_refund(limit=batch_limit)
        res_overpay = payment_service.sweep_overpaid_attempts_for_auto_refund(limit=batch_limit)
        checked = max(int(res_orphan.get("checked") or 0), int(res_overpay.get("checked") or 0))
        has_backlog = checked >= batch_limit
        _LAST_ORPHAN_SWEEP_AT = time.monotonic()
        if has_backlog:
            # Clear cooldown when a full page was processed so remaining orphan/overpay backlog drains promptly
            try:
                from backend.app.core.redis_client import get_redis

                r = get_redis()
                if r is not None:
                    r.delete(_ORPHAN_SWEEP_COOLDOWN_KEY)
            except Exception:
                pass
        if (
            res_orphan.get("initiated") or res_orphan.get("refunded") or res_orphan.get("failed")
            or res_overpay.get("initiated") or res_overpay.get("refunded") or res_overpay.get("failed")
        ):
            logger.info("Scheduled 36h auto-refund sweep summary: orphan=%s overpayment=%s", res_orphan, res_overpay)
    except Exception as exc:
        logger.warning("Scheduled orphan auto-refund sweep warning: %s", exc)
    finally:
        _release_distributed_tick_lock(orphan_owner, _ORPHAN_SWEEP_LOCK_KEY)
    return has_backlog


def run_reconcile_cycle(*, bypass_lock: bool = False) -> Tuple[int, bool]:
    """Execute one non-blocking reconciliation pass for patient + corporate payments & refunds."""
    from backend.app.config import settings
    if not settings.cashfree_configured:
        return 0, False
    owner = "bypass" if bypass_lock else _try_acquire_distributed_tick_lock()
    if not owner:
        return 0, True

    total_updated = 0
    has_active_work = False
    try:
        try:
            from backend.app.services import payment_service
            upd_p, pending_p = payment_service.reconcile_stale_patient_payments_batch(limit=100)
            total_updated += upd_p
            has_active_work = has_active_work or pending_p
        except Exception as exc:
            logger.warning("Patient payment reconciler pass warning: %s", exc)

        if not bypass_lock:
            _renew_distributed_tick_lock(owner)

        try:
            from backend.app.services import corporate_payment_link_service
            upd_c, pending_c = corporate_payment_link_service.reconcile_stale_corporate_links_batch(limit=100)
            total_updated += upd_c
            has_active_work = has_active_work or pending_c
        except Exception as exc:
            logger.warning("Corporate link reconciler pass warning: %s", exc)

        if not bypass_lock:
            _renew_distributed_tick_lock(owner)

        if _run_scheduled_orphan_sweep(settings):
            has_active_work = True
    finally:
        if not bypass_lock:
            _release_distributed_tick_lock(owner)

    return total_updated, has_active_work


def _reconciler_loop() -> None:
    _reconciler_stop.wait(2.0)
    while not _reconciler_stop.is_set():
        has_active = False
        try:
            _, has_active = run_reconcile_cycle()
        except Exception as exc:
            logger.warning("Payment reconciler loop warning: %s", exc)

        wait_sec = _ACTIVE_INTERVAL_SEC if has_active else _IDLE_INTERVAL_SEC
        if _reconciler_wake.wait(wait_sec):
            _reconciler_wake.clear()
            if not _reconciler_stop.is_set():
                time.sleep(1.5)


def start_payment_reconciler() -> None:
    global _reconciler_thread
    _reconciler_stop.clear()
    _reconciler_wake.clear()
    if _reconciler_thread is not None and _reconciler_thread.is_alive():
        return
    _reconciler_thread = threading.Thread(
        target=_reconciler_loop,
        name="akriti-payment-reconciler",
        daemon=True,
    )
    _reconciler_thread.start()


def stop_payment_reconciler(timeout: float = 2.0) -> None:
    global _reconciler_thread
    _reconciler_stop.set()
    _reconciler_wake.set()
    if _reconciler_thread is not None and _reconciler_thread.is_alive():
        _reconciler_thread.join(timeout=timeout)
    _reconciler_thread = None
