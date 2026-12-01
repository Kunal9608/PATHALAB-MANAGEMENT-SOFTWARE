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
_RELEASE_LUA = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"


def wake_payment_reconciler() -> None:
    """Wake the reconciler loop promptly after a refund or async payment is initiated."""
    _reconciler_wake.set()


def _try_acquire_distributed_tick_lock() -> str | None:
    """Acquire unique-owner distributed lease so workers never overlap on Cashfree polling."""
    owner = uuid.uuid4().hex
    try:
        from backend.app.core.redis_client import get_redis
        r = get_redis()
        if r is None:
            return owner
        return owner if r.set(_LOCK_KEY, owner, nx=True, ex=30) else None
    except Exception:
        return owner


def _release_distributed_tick_lock(owner: str | None) -> None:
    if not owner:
        return
    try:
        from backend.app.core.redis_client import get_redis
        r = get_redis()
        if r is not None:
            r.eval(_RELEASE_LUA, 1, _LOCK_KEY, owner)
    except Exception:
        pass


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

        try:
            from backend.app.services import corporate_payment_link_service
            upd_c, pending_c = corporate_payment_link_service.reconcile_stale_corporate_links_batch(limit=100)
            total_updated += upd_c
            has_active_work = has_active_work or pending_c
        except Exception as exc:
            logger.warning("Corporate link reconciler pass warning: %s", exc)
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
