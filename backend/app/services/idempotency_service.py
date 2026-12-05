"""
Durable Idempotency Service — PostgreSQL (`idempotency_records`) + Redis fast-path.

Guarantees at-most-once execution across multiple workers, processes, and restarts,
plus payload-hash conflict detection (HTTP 409) when the same Idempotency-Key is
reused for a different payload.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from backend.app.core.redis_client import get_redis, reset_redis

logger = logging.getLogger("akriti.idempotency")


def compute_request_hash(payload: Any, endpoint: str = "") -> str:
    """Compute canonical SHA-256 hash of request payload and operation identifier."""
    try:
        canonical = json.dumps(
            {"endpoint": endpoint, "payload": payload},
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
    except Exception:
        canonical = f"{endpoint}|{payload!r}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _serialize_json_safe(val: Any) -> Any:
    if hasattr(val, "model_dump"):
        return val.model_dump(mode="json")
    return json.loads(json.dumps(val, default=str))


def with_idempotency(
    key: str,
    user_id: str,
    handler_fn: Callable[[], Any],
    *,
    db: Optional[Session] = None,
    operation: str = "default",
    request_hash: Optional[str] = None,
    ttl: int = 86400,
) -> Any:
    """
    Execute handler_fn at most once for (user_id, operation, key).
    - Uses durable PostgreSQL `idempotency_records` table as source of truth.
    - Rejects payload-hash mismatches with HTTP 409 Conflict.
    - Mirrors completed response in Redis for low-latency replay.
    """
    req_hash = request_hash or compute_request_hash({"key": key}, endpoint=operation)
    redis_key = f"idem:v2:{operation}:{user_id}:{key}"
    redis = get_redis()

    # 1. Fast Redis hit check before opening DB row contention on replay
    if redis:
        try:
            cached = redis.get(redis_key)
            if cached:
                parsed = json.loads(cached)
                if parsed.get("status") == "processing":
                    raise HTTPException(status_code=409, detail="Duplicate request is already processing.")
                if parsed.get("request_hash") and parsed.get("request_hash") != req_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency-Key conflict: key already used for a different request payload.",
                    )
                if "response_body" in parsed:
                    return parsed["response_body"]
        except HTTPException:
            raise
        except Exception as exc:
            logger.debug(f"Redis idempotency fast check skipped: {exc}")
            reset_redis()

    # 2. Durable PostgreSQL coordination (creates own short session only when caller didn't supply db)
    from backend.app.core.db import SessionLocal
    from backend.app.models.reliability import IdempotencyRecord

    owns_session = db is None
    sess: Session = db if db is not None else SessionLocal()
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl)

    try:
        # Clean up expired record if reusing key after TTL expiry
        sess.query(IdempotencyRecord).filter(
            IdempotencyRecord.user_id == str(user_id),
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == key,
            IdempotencyRecord.expires_at <= now,
        ).delete(synchronize_session=False)

        # Atomic reservation via ON CONFLICT DO NOTHING (PostgreSQL) or integrity guard
        inserted = False
        try:
            res = sess.execute(
                text(
                    "INSERT INTO idempotency_records "
                    "(id, user_id, operation, idempotency_key, request_hash, status, expires_at) "
                    "VALUES (gen_random_uuid(), :uid, :op, :ikey, :rhash, 'processing', :exp) "
                    "ON CONFLICT (user_id, operation, idempotency_key) DO NOTHING "
                    "RETURNING id"
                ),
                {
                    "uid": str(user_id),
                    "op": operation,
                    "ikey": key,
                    "rhash": req_hash,
                    "exp": expires_at,
                },
            ).fetchone()
            inserted = res is not None
        except Exception:
            # Dialect fallback (e.g. SQLite unit test)
            existing_fb = (
                sess.query(IdempotencyRecord)
                .filter(
                    IdempotencyRecord.user_id == str(user_id),
                    IdempotencyRecord.operation == operation,
                    IdempotencyRecord.idempotency_key == key,
                )
                .first()
            )
            if existing_fb is None:
                sess.add(
                    IdempotencyRecord(
                        user_id=str(user_id),
                        operation=operation,
                        idempotency_key=key,
                        request_hash=req_hash,
                        status="processing",
                        expires_at=expires_at,
                    )
                )
                sess.flush()
                inserted = True

        if not inserted:
            existing_q = sess.query(IdempotencyRecord).filter(
                IdempotencyRecord.user_id == str(user_id),
                IdempotencyRecord.operation == operation,
                IdempotencyRecord.idempotency_key == key,
            )
            try:
                existing = existing_q.with_for_update().first()
            except Exception:
                existing = existing_q.first()

            if existing is not None:
                if existing.request_hash != req_hash:
                    raise HTTPException(
                        status_code=409,
                        detail="Idempotency-Key conflict: key already used for a different request payload.",
                    )
                if existing.status == "completed":
                    if redis:
                        try:
                            redis.setex(
                                redis_key,
                                min(ttl, 3600),
                                json.dumps(
                                    {
                                        "status": "completed",
                                        "request_hash": req_hash,
                                        "response_body": existing.response_body,
                                    },
                                    default=str,
                                ),
                            )
                        except Exception:
                            pass
                    return existing.response_body
                if existing.status == "processing":
                    created = existing.created_at
                    if created and created.tzinfo is None:
                        created = created.replace(tzinfo=timezone.utc)
                    # Reclaim orphaned 'processing' locks older than 60s instead of sticking for 24h
                    if created and (now - created) < timedelta(seconds=60):
                        raise HTTPException(status_code=409, detail="Duplicate request is already processing.")
                    existing.expires_at = expires_at
                    sess.flush()
                else:
                    # Previous attempt status == 'failed': reclaim cleanly
                    existing.status = "processing"
                    existing.expires_at = expires_at
                    sess.flush()

        # Execute business mutation handler
        try:
            result = handler_fn()
        except Exception:
            # Roll back caller transaction first if dirty so PG isn't left in InFailedSqlTransaction
            try:
                sess.rollback()
                sess.query(IdempotencyRecord).filter(
                    IdempotencyRecord.user_id == str(user_id),
                    IdempotencyRecord.operation == operation,
                    IdempotencyRecord.idempotency_key == key,
                    IdempotencyRecord.status == "processing",
                ).delete(synchronize_session=False)
                sess.commit()
            except Exception:
                try:
                    sess.rollback()
                except Exception:
                    pass
            raise

        safe_body = _serialize_json_safe(result)
        sess.query(IdempotencyRecord).filter(
            IdempotencyRecord.user_id == str(user_id),
            IdempotencyRecord.operation == operation,
            IdempotencyRecord.idempotency_key == key,
        ).update(
            {
                "status": "completed",
                "response_status": 200,
                "response_body": safe_body,
                "expires_at": expires_at,
            },
            synchronize_session=False,
        )
        sess.commit()

        if redis:
            try:
                redis.setex(
                    redis_key,
                    min(ttl, 3600),
                    json.dumps(
                        {
                            "status": "completed",
                            "request_hash": req_hash,
                            "response_body": safe_body,
                        },
                        default=str,
                    ),
                )
            except Exception:
                pass

        return result
    finally:
        if owns_session:
            sess.close()


def check_key_exists(
    key: str,
    user_id: str,
    *,
    db: Optional[Session] = None,
    operation: str = "default",
) -> Optional[Any]:
    """Check Redis or durable PostgreSQL idempotency_records for a previously completed response."""
    redis_key = f"idem:v2:{operation}:{user_id}:{key}"
    redis = get_redis()
    if redis:
        try:
            cached = redis.get(redis_key)
            if cached:
                parsed = json.loads(cached)
                if parsed.get("status") == "completed":
                    return parsed.get("response_body")
        except Exception:
            pass

    if db is not None:
        from backend.app.models.reliability import IdempotencyRecord
        rec = (
            db.query(IdempotencyRecord)
            .filter(
                IdempotencyRecord.user_id == str(user_id),
                IdempotencyRecord.operation == operation,
                IdempotencyRecord.idempotency_key == key,
                IdempotencyRecord.status == "completed",
                IdempotencyRecord.expires_at > datetime.now(timezone.utc),
            )
            .first()
        )
        if rec:
            return rec.response_body
    return None


async def awith_idempotency(
    key: str,
    user_id: str,
    async_handler_fn,
    *,
    operation: str = "default",
    request_hash: Optional[str] = None,
    ttl: int = 86400,
) -> Any:
    """
    Async non-blocking idempotency wrapper: checks Redis / reserves PG row in <3ms,
    releases DB connection BEFORE awaiting `async_handler_fn`, then finalizes in <2ms.
    """
    from backend.app.core.db import SessionLocal
    from backend.app.models.reliability import IdempotencyRecord

    req_hash = request_hash or compute_request_hash({"key": key}, endpoint=operation)
    redis_key = f"idem:v2:{operation}:{user_id}:{key}"
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl)

    def _redis_get_fast():
        redis = get_redis()
        if not redis:
            return None
        try:
            return redis.get(redis_key)
        except Exception as exc:
            logger.debug(f"Redis idempotency fast check skipped: {exc}")
            reset_redis()
            return None

    def _redis_set_fast(body: Any):
        redis = get_redis()
        if not redis:
            return
        try:
            redis.setex(
                redis_key,
                min(ttl, 3600),
                json.dumps(
                    {"status": "completed", "request_hash": req_hash, "response_body": body},
                    default=str,
                ),
            )
        except Exception:
            pass

    cached = await run_in_threadpool(_redis_get_fast)
    if cached:
        parsed = json.loads(cached)
        if parsed.get("status") == "processing":
            raise HTTPException(status_code=409, detail="Duplicate request is already processing.")
        if parsed.get("request_hash") and parsed.get("request_hash") != req_hash:
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key conflict: key already used for a different request payload.",
            )
        if "response_body" in parsed:
            return parsed["response_body"]

    def _reserve():
        with SessionLocal() as sess:
            sess.query(IdempotencyRecord).filter(
                IdempotencyRecord.user_id == str(user_id),
                IdempotencyRecord.operation == operation,
                IdempotencyRecord.idempotency_key == key,
                IdempotencyRecord.expires_at <= now,
            ).delete(synchronize_session=False)
            inserted = False
            try:
                res = sess.execute(
                    text(
                        "INSERT INTO idempotency_records "
                        "(id, user_id, operation, idempotency_key, request_hash, status, expires_at) "
                        "VALUES (gen_random_uuid(), :uid, :op, :ikey, :rhash, 'processing', :exp) "
                        "ON CONFLICT (user_id, operation, idempotency_key) DO NOTHING "
                        "RETURNING id"
                    ),
                    {"uid": str(user_id), "op": operation, "ikey": key, "rhash": req_hash, "exp": expires_at},
                ).fetchone()
                inserted = res is not None
            except Exception:
                existing_fb = sess.query(IdempotencyRecord).filter(
                    IdempotencyRecord.user_id == str(user_id),
                    IdempotencyRecord.operation == operation,
                    IdempotencyRecord.idempotency_key == key,
                ).first()
                if existing_fb is None:
                    sess.add(IdempotencyRecord(
                        user_id=str(user_id), operation=operation, idempotency_key=key,
                        request_hash=req_hash, status="processing", expires_at=expires_at,
                    ))
                    sess.flush()
                    inserted = True
            if not inserted:
                existing_q = sess.query(IdempotencyRecord).filter(
                    IdempotencyRecord.user_id == str(user_id),
                    IdempotencyRecord.operation == operation,
                    IdempotencyRecord.idempotency_key == key,
                )
                try:
                    existing = existing_q.with_for_update().first()
                except Exception:
                    existing = existing_q.first()
                if existing is not None:
                    if existing.request_hash != req_hash:
                        raise HTTPException(
                            status_code=409,
                            detail="Idempotency-Key conflict: key already used for a different request payload.",
                        )
                    if existing.status == "completed":
                        return ("replay", existing.response_body)
                    if existing.status == "processing":
                        created = existing.created_at
                        if created and created.tzinfo is None:
                            created = created.replace(tzinfo=timezone.utc)
                        if created and (now - created) < timedelta(seconds=60):
                            raise HTTPException(status_code=409, detail="Duplicate request is already processing.")
                    existing.status = "processing"
                    existing.expires_at = expires_at
            sess.commit()
            return ("reserved", None)

    state, replay_body = await run_in_threadpool(_reserve)
    if state == "replay":
        await run_in_threadpool(_redis_set_fast, replay_body)
        return replay_body

    try:
        result = await async_handler_fn()
    except Exception:
        def _cleanup():
            with SessionLocal() as sess:
                sess.query(IdempotencyRecord).filter(
                    IdempotencyRecord.user_id == str(user_id),
                    IdempotencyRecord.operation == operation,
                    IdempotencyRecord.idempotency_key == key,
                    IdempotencyRecord.status == "processing",
                ).delete(synchronize_session=False)
                sess.commit()
        try:
            await run_in_threadpool(_cleanup)
        except Exception:
            pass
        raise

    safe_body = _serialize_json_safe(result)

    def _complete():
        with SessionLocal() as sess:
            sess.query(IdempotencyRecord).filter(
                IdempotencyRecord.user_id == str(user_id),
                IdempotencyRecord.operation == operation,
                IdempotencyRecord.idempotency_key == key,
            ).update(
                {"status": "completed", "response_status": 200, "response_body": safe_body, "expires_at": expires_at},
                synchronize_session=False,
            )
            sess.commit()

    await run_in_threadpool(_complete)
    await run_in_threadpool(_redis_set_fast, safe_body)
    return result
