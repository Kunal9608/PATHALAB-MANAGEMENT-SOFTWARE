"""
Durable Transactional PostgreSQL Background Job Queue (`background_jobs`).

Uses `SELECT ... FOR UPDATE SKIP LOCKED` to claim jobs safely across multiple
workers/replicas, with exponential retry backoff and dead-letter handling.
Zero volatile in-memory job loss on worker restart.
"""
from __future__ import annotations

import logging
import os
import random
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional

from sqlalchemy.orm import Session

from backend.app.core.db import SessionLocal
from backend.app.models.reliability import BackgroundJob

logger = logging.getLogger("akriti.jobs")

_WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
_JOB_LEASE_SECONDS = 120
_RECLAIM_INTERVAL_SECONDS = 45.0
_last_reclaim_monotonic = -_RECLAIM_INTERVAL_SECONDS
_job_handlers: Dict[str, Callable[[Dict[str, Any]], None]] = {}
_worker_stop = threading.Event()
_worker_wake = threading.Event()
_worker_threads: list[threading.Thread] = []
_jobs_lock = threading.Lock()


def notify_jobs_worker() -> None:
    """Wake sleeping background job worker threads immediately after enqueue."""
    _worker_wake.set()


def register_job_handler(job_type: str, handler: Callable[[Dict[str, Any]], None]) -> None:
    _job_handlers[job_type] = handler


def enqueue_job(
    db: Session,
    job_type: str,
    payload: Dict[str, Any],
    *,
    idempotency_key: Optional[str] = None,
    max_attempts: int = 5,
) -> Optional[BackgroundJob]:
    """
    Enqueue a durable background job inside caller's active transaction.
    If idempotency_key already exists, skips duplicate enqueue silently.
    """
    if idempotency_key:
        existing = (
            db.query(BackgroundJob)
            .filter(BackgroundJob.idempotency_key == idempotency_key)
            .first()
        )
        if existing:
            return existing

    job = BackgroundJob(
        id=uuid.uuid4(),
        job_type=job_type,
        idempotency_key=idempotency_key,
        payload=payload or {},
        status="pending",
        attempts=0,
        max_attempts=max_attempts,
        next_retry_at=datetime.now(timezone.utc),
    )
    db.add(job)
    db.flush()
    return job


def _default_notify_report_ready(payload: Dict[str, Any]) -> None:
    from backend.app.core.storage import download_file_bytes
    from backend.app.services import notification_service

    file_bytes = None
    file_path = payload.get("file_path")
    if file_path:
        try:
            file_bytes = download_file_bytes(file_path)
        except Exception as exc:
            logger.warning(f"Report job could not load attachment '{file_path}': {exc}")

    ctx = {
        "patient_name": payload.get("patient_name"),
        "patient_code": payload.get("patient_code"),
        "age": payload.get("age"),
        "registered_date": payload.get("registered_date"),
        "due_amount": payload.get("due_amount", 0.0),
        "attachment_bytes": file_bytes,
        "attachment_name": payload.get("attachment_name"),
        "mobile": payload.get("mobile"),
        "report_id": payload.get("report_id"),
    }
    notification_service.notify("report_ready", payload.get("recipient", "lab@akriti.com"), ctx)


register_job_handler("notify_report_ready", _default_notify_report_ready)


def _default_notify_generic(payload: Dict[str, Any]) -> None:
    from backend.app.services import notification_service
    event_type = payload.get("event_type", "welcome")
    recipient = payload.get("recipient", "")
    ctx = payload.get("context", {})
    if recipient:
        notification_service.notify(event_type, recipient, ctx)


register_job_handler("notify_generic", _default_notify_generic)


def reclaim_stale_running_jobs(max_jobs: int = 100, *, lease_seconds: int = _JOB_LEASE_SECONDS) -> int:
    """
    Recover background jobs stranded in `running` after a worker crash or lease expiry.
    Uses SELECT ... FOR UPDATE SKIP LOCKED and fails closed on lock error.
    """
    now = datetime.now(timezone.utc)
    legacy_cutoff = now - timedelta(seconds=max(30, int(lease_seconds)))
    reclaimed = 0
    with SessionLocal() as db:
        q = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.status == "running",
                (
                    (BackgroundJob.lease_expires_at <= now)
                    | (
                        BackgroundJob.lease_expires_at.is_(None)
                        & (
                            BackgroundJob.locked_at.is_(None)
                            | (BackgroundJob.locked_at <= legacy_cutoff)
                        )
                    )
                ),
            )
            .order_by(BackgroundJob.locked_at.asc().nullsfirst())
        )
        try:
            rows = q.with_for_update(skip_locked=True).limit(max_jobs).all()
        except Exception as exc:
            logger.warning("Background job stale reclaim lock skipped (fail-closed): %s", exc)
            db.rollback()
            return 0

        for job in rows:
            next_attempts = (job.attempts or 0) + 1
            job.attempts = next_attempts
            job.locked_at = None
            job.locked_by = None
            job.claim_token = None
            job.lease_expires_at = None
            job.last_error = "Worker lease expired before completion; reclaimed automatically."
            if next_attempts >= (job.max_attempts or 5):
                job.status = "dead_letter"
            else:
                backoff = min(600, 2 ** next_attempts)
                job.status = "pending"
                job.next_retry_at = now + timedelta(seconds=backoff)
            reclaimed += 1
        if reclaimed:
            db.commit()
    return reclaimed


def process_pending_jobs(batch_size: int = 20, *, lease_seconds: int = _JOB_LEASE_SECONDS) -> int:
    """
    Atomically claim pending jobs (`SKIP LOCKED`) with fencing `claim_token` + lease,
    run outside lock, and verify `claim_token` before writing final state.
    Fails closed (returns 0) if SKIP LOCKED acquisition fails.
    """
    global _last_reclaim_monotonic
    should_reclaim = False
    now_mono = time.monotonic()
    with _jobs_lock:
        if now_mono - _last_reclaim_monotonic >= _RECLAIM_INTERVAL_SECONDS:
            _last_reclaim_monotonic = now_mono
            should_reclaim = True
    if should_reclaim:
        try:
            reclaim_stale_running_jobs(max_jobs=100, lease_seconds=lease_seconds)
        except Exception as exc:
            logger.debug("Periodic stale job reclaim notice: %s", exc)

    processed = 0
    now = datetime.now(timezone.utc)
    lease_until = now + timedelta(seconds=max(30, int(lease_seconds)))
    claimed: list[tuple[uuid.UUID, str, Dict[str, Any], int, int, str]] = []

    with SessionLocal() as db:
        q = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.status == "pending",
                BackgroundJob.next_retry_at <= now,
            )
            .order_by(BackgroundJob.created_at.asc())
        )
        try:
            rows = q.with_for_update(skip_locked=True).limit(batch_size).all()
        except Exception as exc:
            logger.warning("Background job SKIP LOCKED claim failed; failing closed: %s", exc)
            db.rollback()
            return 0

        for row in rows:
            token = uuid.uuid4().hex
            row.status = "running"
            row.locked_at = now
            row.locked_by = _WORKER_ID
            row.claim_token = token
            row.lease_expires_at = lease_until
            claimed.append((row.id, row.job_type, dict(row.payload or {}), row.attempts, row.max_attempts, token))
        db.commit()

    for job_id, job_type, payload, attempts, max_attempts, token in claimed:
        handler = _job_handlers.get(job_type)
        err_msg = None
        success = False
        if handler is None:
            err_msg = f"No registered handler for job_type={job_type}"
        else:
            try:
                handler(payload)
                success = True
            except Exception as exc:
                err_msg = str(exc)[:500]

        with SessionLocal() as db:
            # Fencing check: only finalize if this worker still holds active running claim_token
            job = (
                db.query(BackgroundJob)
                .filter(
                    BackgroundJob.id == job_id,
                    BackgroundJob.status == "running",
                    BackgroundJob.claim_token == token,
                )
                .with_for_update()
                .first()
            )
            if job:
                if success:
                    job.status = "completed"
                    job.completed_at = datetime.now(timezone.utc)
                    job.locked_at = None
                    job.locked_by = None
                    job.claim_token = None
                    job.lease_expires_at = None
                    job.last_error = None
                else:
                    next_attempts = (attempts or 0) + 1
                    job.attempts = next_attempts
                    job.locked_at = None
                    job.locked_by = None
                    job.claim_token = None
                    job.lease_expires_at = None
                    job.last_error = err_msg
                    if next_attempts >= max_attempts:
                        job.status = "dead_letter"
                    else:
                        backoff = min(600, 2 ** next_attempts)
                        job.status = "pending"
                        job.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=backoff)
                db.commit()
        processed += 1

    return processed


def _worker_loop() -> None:
    while not _worker_stop.is_set():
        try:
            # Small batch claim (5) keeps I/O jobs well inside 120s lease without duplicate reclaims
            cnt = process_pending_jobs(batch_size=5)
            if cnt == 0 and not _worker_stop.is_set():
                # Staggered idle wait across worker threads to avoid thundering-herd DB polling
                _worker_wake.wait(15.0 + random.uniform(0.0, 4.0))
                _worker_wake.clear()
        except Exception as exc:
            logger.warning(f"Background jobs worker loop warning: {exc}")
            _worker_stop.wait(5.0)


def start_jobs_worker() -> None:
    from backend.app.config import settings
    _worker_stop.clear()
    _worker_wake.clear()
    target_threads = max(1, min(16, int(getattr(settings, "BG_WORKER_CONCURRENCY", 4) or 4)))
    alive = [t for t in _worker_threads if t.is_alive()]
    _worker_threads[:] = alive
    while len(_worker_threads) < target_threads:
        idx = len(_worker_threads) + 1
        t = threading.Thread(target=_worker_loop, name=f"akriti-jobs-worker-{idx}", daemon=True)
        t.start()
        _worker_threads.append(t)


def stop_jobs_worker(timeout: float = 2.0) -> None:
    _worker_stop.set()
    _worker_wake.set()
    for t in list(_worker_threads):
        if t.is_alive():
            t.join(timeout=timeout)
    _worker_threads.clear()
