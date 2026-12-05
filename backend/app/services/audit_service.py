"""Audit service — transactional durable outbox + hash-chained immutable audit ledger."""
import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text

from backend.app.core.db import SessionLocal
from backend.app.core.security import canonical_json, sha256_hex
from backend.app.repositories import audit_repo

_logger = logging.getLogger("akriti.audit")

_SENSITIVE_KEY_TOKENS = (
    "password",
    "passphrase",
    "secret",
    "token",
    "otp",
    "cookie",
    "authorization",
    "api_key",
    "aadhar",
    "aadhaar",
)

_worker_stop = threading.Event()
_worker_wake = threading.Event()
_worker_thread: Optional[threading.Thread] = None


def _sanitize_for_json(data: Any, *, key_hint: str = "") -> Any:
    from datetime import date
    from decimal import Decimal

    if key_hint and any(tok in key_hint.lower() for tok in _SENSITIVE_KEY_TOKENS):
        return "[REDACTED]"
    if isinstance(data, (datetime, date)):
        return data.isoformat()
    if isinstance(data, uuid.UUID):
        return str(data)
    if isinstance(data, Decimal):
        return float(data)
    if isinstance(data, bytes):
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return data.hex()
    if hasattr(data, "value"):
        return data.value
    if isinstance(data, dict):
        return {str(k): _sanitize_for_json(v, key_hint=str(k)) for k, v in data.items()}
    if isinstance(data, list):
        return [_sanitize_for_json(v, key_hint=key_hint) for v in data]
    return data


def _build_canonical_payload(
    action: str,
    actor_user_id: Optional[Any],
    entity_type: Optional[str],
    entity_id: Optional[Any],
    before: Optional[Any],
    after: Optional[Any],
    occurred_at: Any,
) -> str:
    if isinstance(occurred_at, datetime) and occurred_at.tzinfo is None:
        occurred_at = occurred_at.replace(tzinfo=timezone.utc)
    occ_str = occurred_at.isoformat() if hasattr(occurred_at, "isoformat") else str(occurred_at) if occurred_at else None
    return canonical_json({
        "action": action,
        "actor_user_id": str(actor_user_id) if actor_user_id else None,
        "entity_type": entity_type,
        "entity_id": str(entity_id) if entity_id else None,
        "before": _sanitize_for_json(before),
        "after": _sanitize_for_json(after),
        "occurred_at": occ_str,
    })


def log_synchronous(
    db,
    action: str,
    actor_user_id: Optional[uuid.UUID] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[uuid.UUID] = None,
    before: Optional[Any] = None,
    after: Optional[Any] = None,
    ip_address: Optional[str] = None,
    occurred_at: Optional[datetime] = None,
) -> Any:
    """
    Synchronously append a hash-chained audit record directly within `db` transaction.
    Uses a short advisory lock ONLY on append to preserve strict prev_hash chain order.
    """
    try:
        try:
            db.execute(text("SELECT pg_advisory_xact_lock(7777777)"))
        except Exception:
            pass

        prev_hash = audit_repo.get_latest_hash(db) or "GENESIS"
        now = occurred_at or datetime.now(timezone.utc)
        sanitized_before = _sanitize_for_json(before)
        sanitized_after = _sanitize_for_json(after)

        canonical = _build_canonical_payload(
            action, actor_user_id, entity_type, entity_id,
            sanitized_before, sanitized_after, now,
        )
        record_hash = sha256_hex(canonical + prev_hash)

        entry = audit_repo.append_log(
            db,
            actor_user_id=actor_user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before_value=sanitized_before,
            after_value=sanitized_after,
            ip_address=ip_address,
            record_hash=record_hash,
            prev_hash=prev_hash,
            occurred_at=now,
        )
        return entry
    except Exception as exc:
        _logger.error(f"Critical error in synchronous audit logging for action '{action}': {exc}")
        raise


def log(
    db,
    action: str,
    actor_user_id: Optional[uuid.UUID] = None,
    entity_type: Optional[str] = None,
    entity_id: Optional[uuid.UUID] = None,
    before: Optional[Any] = None,
    after: Optional[Any] = None,
    ip_address: Optional[str] = None,
    sync: bool = False,
):
    """
    Record an audit entry durably using PostgreSQL transactional `audit_outbox`.
    - When `sync=True`: writes directly to `audit_logs` in the current transaction.
    - When `sync=False`: writes an `AuditOutbox` row inside caller's transaction
      (committed atomically with the business mutation; zero in-memory queue loss).
    """
    if sync:
        return log_synchronous(
            db,
            action=action,
            actor_user_id=actor_user_id,
            entity_type=entity_type,
            entity_id=entity_id,
            before=before,
            after=after,
            ip_address=ip_address,
        )

    from backend.app.models.reliability import AuditOutbox

    now = datetime.now(timezone.utc)
    sanitized_before = _sanitize_for_json(before)
    sanitized_after = _sanitize_for_json(after)

    outbox_row = AuditOutbox(
        actor_user_id=actor_user_id,
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        before_value=sanitized_before,
        after_value=sanitized_after,
        ip_address=ip_address,
        occurred_at=now,
        status="pending",
        attempts=0,
        max_attempts=10,
        next_retry_at=now,
    )

    if db is not None:
        try:
            db.add(outbox_row)
            _worker_wake.set()
            return outbox_row
        except Exception as exc:
            _logger.warning(f"Failed adding audit_outbox in caller session ({exc}); using standalone tx")

    with SessionLocal() as isolated_db:
        isolated_db.add(outbox_row)
        isolated_db.commit()
    _worker_wake.set()
    return outbox_row


def flush_audit_outbox_batch(batch_size: int = 100) -> int:
    """
    Atomically claim pending `audit_outbox` rows (`SKIP LOCKED`) and append them in order
    into the hash-chained `audit_logs` ledger. Failed items retry with backoff and enter
    `dead_letter` rather than ever being silently dropped.
    """
    from backend.app.models.reliability import AuditOutbox

    now = datetime.now(timezone.utc)
    processed = 0

    with SessionLocal() as db:
        q = (
            db.query(AuditOutbox)
            .filter(
                AuditOutbox.status == "pending",
                AuditOutbox.next_retry_at <= now,
            )
            .order_by(AuditOutbox.id.asc())
        )
        try:
            rows = q.with_for_update(skip_locked=True).limit(batch_size).all()
        except Exception as exc:
            _logger.warning("Audit outbox SKIP LOCKED claim failed; failing closed: %s", exc)
            db.rollback()
            return 0

        if not rows:
            return 0

        for row in rows:
            try:
                with db.begin_nested():
                    log_synchronous(
                        db,
                        action=row.action,
                        actor_user_id=row.actor_user_id,
                        entity_type=row.entity_type,
                        entity_id=row.entity_id,
                        before=row.before_value,
                        after=row.after_value,
                        ip_address=row.ip_address,
                        occurred_at=row.occurred_at,
                    )
                row.status = "processed"
                row.last_error = None
                processed += 1
            except Exception as exc:
                row.attempts = (row.attempts or 0) + 1
                row.last_error = str(exc)[:500]
                if row.attempts >= (row.max_attempts or 10):
                    row.status = "dead_letter"
                else:
                    row.next_retry_at = datetime.now(timezone.utc) + timedelta(
                        seconds=min(300, 2 ** row.attempts)
                    )
        db.commit()

    return processed


def flush_audit_queue() -> int:
    """Drain all due pending `audit_outbox` batches."""
    total = 0
    while True:
        cnt = flush_audit_outbox_batch(200)
        total += cnt
        if cnt < 200:
            break
    return total


def _audit_worker_loop() -> None:
    while not _worker_stop.is_set():
        try:
            cnt = flush_audit_outbox_batch(100)
            if cnt == 0 and not _worker_stop.is_set():
                _worker_wake.wait(10.0)
                _worker_wake.clear()
        except Exception as exc:
            _logger.warning(f"Audit outbox worker iteration warning: {exc}")
            _worker_stop.wait(5.0)


def start_audit_worker() -> None:
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return
    _worker_stop.clear()
    _worker_wake.clear()
    _worker_thread = threading.Thread(target=_audit_worker_loop, name="akriti-audit-outbox", daemon=True)
    _worker_thread.start()


def stop_audit_worker(timeout: float = 2.0) -> None:
    _worker_stop.set()
    _worker_wake.set()
    if _worker_thread and _worker_thread.is_alive():
        _worker_thread.join(timeout=timeout)


def verify_chain(db) -> tuple[bool, Optional[int]]:
    """Verify hash chain integrity using explicit pagination to prevent OOM."""
    from backend.app.models.audit_log import AuditLog

    expected_prev = "GENESIS"
    last_id = 0
    chunk_size = 5000

    while True:
        rows = (
            db.query(AuditLog)
            .filter(AuditLog.id > last_id)
            .order_by(AuditLog.id)
            .limit(chunk_size)
            .all()
        )
        if not rows:
            break

        for row in rows:
            canonical = _build_canonical_payload(
                row.action,
                row.actor_user_id,
                row.entity_type,
                row.entity_id,
                row.before_value,
                row.after_value,
                row.occurred_at,
            )
            if row.prev_hash != expected_prev:
                return False, row.id
            expected_hash = sha256_hex(canonical + expected_prev)
            if expected_hash != row.record_hash:
                if row.actor_user_id is None:
                    legacy_canonical = canonical_json({
                        "action": row.action,
                        "entity_type": row.entity_type,
                        "entity_id": str(row.entity_id) if row.entity_id else None,
                        "before": row.before_value,
                        "after": row.after_value,
                        "occurred_at": row.occurred_at.isoformat() if row.occurred_at else None,
                    })
                    legacy_expected = sha256_hex(legacy_canonical + expected_prev)
                    if legacy_expected != row.record_hash:
                        return False, row.id
                else:
                    return False, row.id
            expected_prev = row.record_hash
            last_id = row.id

    return True, None
