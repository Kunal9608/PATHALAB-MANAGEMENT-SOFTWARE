"""
Global Distributed AI Admission Controller & Provider Resilience Guardrail.

Enforces:
- Strict global rolling sliding-window rate limit across ALL users, staff, admins,
  endpoints, workers, and replicas: MAX 100 AI requests per rolling 60 seconds.
- Authoritative Redis server TIME inside atomic Lua scripts (zero clock-skew bugs,
  zero wall-clock minute boundary resets, deterministic clock hook for testing).
- Strict fail-closed behaviour when Redis is unavailable (no per-process memory fallback).
- Bounded FIFO waiting queue for requests > 100 with idempotency dedupe, cancellation,
  heartbeat-based dead-worker eviction, queue timeout, and backpressure.
- Separate global in-flight generation semaphore & per-provider concurrency + circuit breaker.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from backend.app.config import settings
from backend.app.core.redis_client import get_redis, reset_redis

logger = logging.getLogger("akriti.ai_limiter")


class AIRateLimiterUnavailableError(Exception):
    """Raised when distributed Redis coordination is unavailable (fail closed)."""


class AIQueueFullError(Exception):
    """Raised when the global AI FIFO waiting queue is at maximum capacity."""

    def __init__(self, message: str, retry_after_seconds: int = 5):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class AIQueueTimeoutError(Exception):
    """Raised when a queued request exceeds maximum waiting time."""


class AIIdempotencyConflictError(Exception):
    """Raised when the same idempotency key is reused with a different payload."""


class AIRequestCancelledError(Exception):
    """Raised when a queued/pending AI request was cancelled."""


@dataclass
class AdmissionDecision:
    state: str  # "accepted" | "queued" | "completed_replay" | "conflict" | "queue_full"
    request_id: str
    position: int = 0
    estimated_wait_ms: int = 0
    active_slots: int = 0
    limit: int = 100
    window_ms: int = 60_000
    cached_response: Optional[str] = None
    idempotent_replay: bool = False


@dataclass
class QueuePollResult:
    state: str  # "accepted" | "queued" | "timed_out" | "cancelled" | "missing"
    position: int = 0
    estimated_wait_ms: int = 0
    active_slots: int = 0


# Lua 1: Atomic sliding-window check + FIFO enqueue + idempotency dedupe
# KEYS:
#   1: admissions ZSET (score = admitted_at_ms, member = request_id)
#   2: queue ZSET      (score = fifo_seq,       member = request_id)
#   3: idempotency KEY (HASH for user_id + idempotency_key)
#   4: request KEY     (HASH per request_id)
#   5: fifo_seq KEY    (STRING integer counter)
# ARGV:
#   1: now_ms_override (-1 => use redis TIME)
#   2: window_ms       (60000)
#   3: global_limit    (100)
#   4: max_queue_size  (500)
#   5: request_id
#   6: user_id
#   7: payload_hash
#   8: idempotency_ttl_s (600)
#   9: request_ttl_s     (300)
#  10: has_idempotency_key ('1' or '0')
_LUA_ADMIT_OR_ENQUEUE = r"""
local now_ms = tonumber(ARGV[1])
if not now_ms or now_ms < 0 then
    local t = redis.call('TIME')
    now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local window_ms = tonumber(ARGV[2])
local global_limit = tonumber(ARGV[3])
local max_queue_size = tonumber(ARGV[4])
local req_id = ARGV[5]
local user_id = ARGV[6]
local payload_hash = ARGV[7]
local idem_ttl = tonumber(ARGV[8])
local req_ttl = tonumber(ARGV[9])
local has_idem = (ARGV[10] == '1')

-- 1. Purge all expired slots (score <= now_ms - window_ms)
local cutoff = now_ms - window_ms
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', cutoff)
redis.call('ZREMRANGEBYSCORE', KEYS[6], '-inf', cutoff)

-- 2. Idempotency dedupe before consuming any slot or queue spot
if has_idem and redis.call('EXISTS', KEYS[3]) == 1 then
    local existing_hash = redis.call('HGET', KEYS[3], 'payload_hash')
    if existing_hash and existing_hash ~= payload_hash then
        return {'conflict', '', 0, 0, redis.call('ZCARD', KEYS[1])}
    end
    local existing_req_id = redis.call('HGET', KEYS[3], 'request_id') or req_id
    local existing_status = redis.call('HGET', KEYS[3], 'status') or ''
    local cached_resp = redis.call('HGET', KEYS[3], 'response') or ''
    local active = redis.call('ZCARD', KEYS[1])
    if cached_resp ~= '' then
        return {'completed_replay', existing_req_id, 0, 0, active, cached_resp}
    end
    if existing_status == 'failed' or existing_status == 'cancelled' or existing_status == 'timed_out' then
        redis.call('DEL', KEYS[3])
    else
        local qrank = redis.call('ZRANK', KEYS[2], existing_req_id)
        if qrank ~= false then
            local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
            local eta = 1000
            if #oldest >= 2 then
                eta = math.max(1, (tonumber(oldest[2]) + window_ms) - now_ms)
            end
            return {'queued_replay', existing_req_id, qrank + 1, eta, active}
        end
        local slot_score = redis.call('ZSCORE', KEYS[1], existing_req_id)
        if slot_score ~= false then
            return {'in_progress', existing_req_id, 0, 0, active}
        end
        redis.call('DEL', KEYS[3])
    end
end

local active = redis.call('ZCARD', KEYS[1])
local qlen = redis.call('ZCARD', KEYS[2])
local user_limit = tonumber(ARGV[11] or '0')
if user_limit and user_limit > 0 then
    local u_active = redis.call('ZCARD', KEYS[6])
    if u_active >= user_limit then
        local u_oldest = redis.call('ZRANGE', KEYS[6], 0, 0, 'WITHSCORES')
        local u_retry_ms = 5000
        if #u_oldest >= 2 then
            u_retry_ms = math.max(1000, (tonumber(u_oldest[2]) + window_ms) - now_ms)
        end
        return {'user_rate_limited', req_id, 0, u_retry_ms, active}
    end
end

-- 3. Immediate admission ONLY if under global cap AND queue is empty (strict FIFO fairness)
if active < global_limit and qlen == 0 then
    redis.call('ZADD', KEYS[1], now_ms, req_id)
    redis.call('PEXPIRE', KEYS[1], window_ms + 60000)
    redis.call('ZADD', KEYS[6], now_ms, req_id)
    redis.call('PEXPIRE', KEYS[6], window_ms + 60000)

    redis.call('HSET', KEYS[4],
        'status', 'accepted',
        'user_id', user_id,
        'admitted_at_ms', tostring(now_ms),
        'enqueued_at_ms', tostring(now_ms),
        'heartbeat_ms', tostring(now_ms),
        'cancelled', '0'
    )
    redis.call('EXPIRE', KEYS[4], req_ttl)

    if has_idem then
        redis.call('HSET', KEYS[3],
            'request_id', req_id,
            'payload_hash', payload_hash,
            'status', 'accepted',
            'admitted_at_ms', tostring(now_ms)
        )
        redis.call('EXPIRE', KEYS[3], idem_ttl)
    end
    return {'accepted', req_id, 0, 0, active + 1}
end

-- 4. Queue capacity check (Backpressure)
if qlen >= max_queue_size then
    local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
    local retry_ms = 5000
    if #oldest >= 2 then
        retry_ms = math.max(1000, (tonumber(oldest[2]) + window_ms) - now_ms)
    end
    return {'queue_full', req_id, qlen, retry_ms, active}
end

-- 5. Enqueue cleanly in strict monotonic FIFO order
local fifo_seq = redis.call('INCR', KEYS[5])
redis.call('EXPIRE', KEYS[5], 86400)
redis.call('ZADD', KEYS[2], fifo_seq, req_id)
redis.call('EXPIRE', KEYS[2], req_ttl + 300)
redis.call('ZADD', KEYS[6], now_ms, req_id)
redis.call('PEXPIRE', KEYS[6], window_ms + 60000)

redis.call('HSET', KEYS[4],
    'status', 'queued',
    'user_id', user_id,
    'enqueued_at_ms', tostring(now_ms),
    'heartbeat_ms', tostring(now_ms),
    'cancelled', '0'
)
redis.call('EXPIRE', KEYS[4], req_ttl)

if has_idem then
    redis.call('HSET', KEYS[3],
        'request_id', req_id,
        'payload_hash', payload_hash,
        'status', 'queued',
        'enqueued_at_ms', tostring(now_ms)
    )
    redis.call('EXPIRE', KEYS[3], idem_ttl)
end

-- Estimate earliest eligible slot time using OLDEST active slots matching queue position
local slot_idx = math.min(qlen, math.max(0, active - 1))
local ref_slot = redis.call('ZRANGE', KEYS[1], slot_idx, slot_idx, 'WITHSCORES')
local eta_ms = 1000
if #ref_slot >= 2 then
    eta_ms = math.max(1, (tonumber(ref_slot[2]) + window_ms) - now_ms)
end
return {'queued', req_id, qlen + 1, eta_ms, active}
"""


# Lua 2: Atomic FIFO dequeue & admit for waiting request (evicts cancelled/stale queue heads)
# KEYS:
#   1: admissions ZSET
#   2: queue ZSET
#   3: request KEY (this request_id)
#   4: idem KEY (optional; empty string ignored if ARGV[7] == '0')
# ARGV:
#   1: now_ms_override (-1 => redis TIME)
#   2: window_ms
#   3: global_limit
#   4: max_wait_ms
#   5: heartbeat_timeout_ms
#   6: request_id
#   7: has_idem ('1' or '0')
#   8: req_key_prefix ('ai:global:req:')
_LUA_POLL_AND_ADMIT = r"""
local now_ms = tonumber(ARGV[1])
if not now_ms or now_ms < 0 then
    local t = redis.call('TIME')
    now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end

local window_ms = tonumber(ARGV[2])
local global_limit = tonumber(ARGV[3])
local max_wait_ms = tonumber(ARGV[4])
local hb_timeout_ms = tonumber(ARGV[5])
local req_id = ARGV[6]
local has_idem = (ARGV[7] == '1')
local req_prefix = ARGV[8]

-- 1. Purge expired rolling slots (<= now_ms - window_ms)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms - window_ms)

-- 2. Check cancellation / state of caller request
if redis.call('EXISTS', KEYS[3]) == 0 then
    redis.call('ZREM', KEYS[2], req_id)
    return {'missing', 0, 0, redis.call('ZCARD', KEYS[1])}
end
if redis.call('HGET', KEYS[3], 'cancelled') == '1' then
    redis.call('ZREM', KEYS[2], req_id)
    redis.call('HSET', KEYS[3], 'status', 'cancelled')
    return {'cancelled', 0, 0, redis.call('ZCARD', KEYS[1])}
end
local current_status = redis.call('HGET', KEYS[3], 'status')
if current_status == 'accepted' or current_status == 'processing' or current_status == 'completed' then
    return {'accepted', 0, 0, redis.call('ZCARD', KEYS[1])}
end

-- Check queue max wait timeout
local enq_ms = tonumber(redis.call('HGET', KEYS[3], 'enqueued_at_ms') or now_ms)
if (now_ms - enq_ms) >= max_wait_ms then
    redis.call('ZREM', KEYS[2], req_id)
    redis.call('HSET', KEYS[3], 'status', 'timed_out')
    return {'timed_out', 0, 0, redis.call('ZCARD', KEYS[1])}
end

-- Update caller heartbeat
redis.call('HSET', KEYS[3], 'heartbeat_ms', tostring(now_ms))

-- 3. Evict dead/cancelled queue heads up to 20 entries so queue never stalls behind dead clients
for i = 1, 20 do
    local head = redis.call('ZRANGE', KEYS[2], 0, 0)
    if #head == 0 then break end
    local head_id = head[1]
    if head_id == req_id then break end
    local hkey = req_prefix .. head_id
    if redis.call('EXISTS', hkey) == 0 then
        redis.call('ZREM', KEYS[2], head_id)
    else
        local hc = redis.call('HGET', hkey, 'cancelled')
        local hhb = tonumber(redis.call('HGET', hkey, 'heartbeat_ms') or now_ms)
        local henq = tonumber(redis.call('HGET', hkey, 'enqueued_at_ms') or now_ms)
        if hc == '1' or (now_ms - hhb) > hb_timeout_ms or (now_ms - henq) >= max_wait_ms then
            redis.call('ZREM', KEYS[2], head_id)
            if hc == '1' then
                redis.call('HSET', hkey, 'status', 'cancelled')
            else
                redis.call('HSET', hkey, 'status', 'timed_out')
            end
        else
            break
        end
    end
end

local rank = redis.call('ZRANK', KEYS[2], req_id)
if rank == false then
    return {'missing', 0, 0, redis.call('ZCARD', KEYS[1])}
end

local active = redis.call('ZCARD', KEYS[1])
local available = global_limit - active

-- Admit iff strictly FIFO eligible (rank < available)
if available > 0 and rank < available then
    redis.call('ZREM', KEYS[2], req_id)
    redis.call('ZADD', KEYS[1], now_ms, req_id)
    redis.call('PEXPIRE', KEYS[1], window_ms + 60000)
    redis.call('HSET', KEYS[3], 'status', 'accepted', 'admitted_at_ms', tostring(now_ms))
    if has_idem and KEYS[4] ~= '' then
        redis.call('HSET', KEYS[4], 'status', 'accepted', 'admitted_at_ms', tostring(now_ms))
    end
    return {'accepted', 0, 0, active + 1}
end

local slot_idx = math.min(rank - math.max(0, available), math.max(0, active - 1))
local ref_slot = redis.call('ZRANGE', KEYS[1], slot_idx, slot_idx, 'WITHSCORES')
local eta_ms = 1000
if #ref_slot >= 2 then
    eta_ms = math.max(1, (tonumber(ref_slot[2]) + window_ms) - now_ms)
end
return {'queued', rank + 1, eta_ms, active}
"""


# Lua 3: Atomic bounded semaphore acquire (for max in-flight AI generations & provider concurrency)
# KEYS[1]: inflight ZSET (score = acquired_ms + lease_ms, member = token)
# ARGV[1]: now_ms (-1 => redis TIME)
# ARGV[2]: max_concurrency
# ARGV[3]: lease_ms
# ARGV[4]: member_token
_LUA_ACQUIRE_LEASE = r"""
local now_ms = tonumber(ARGV[1])
if not now_ms or now_ms < 0 then
    local t = redis.call('TIME')
    now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
end
local max_c = tonumber(ARGV[2])
local lease_ms = tonumber(ARGV[3])
local token = ARGV[4]

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now_ms)
local cur = redis.call('ZCARD', KEYS[1])
if cur < max_c then
    redis.call('ZADD', KEYS[1], now_ms + lease_ms, token)
    redis.call('PEXPIRE', KEYS[1], lease_ms + 15000)
    return 1
end
return 0
"""


class GlobalAIAdmissionController:
    """
    Distributed rolling-60s global admission controller + FIFO queue + in-flight limiter.
    Strictly fails closed when Redis is unreachable.
    """

    ADMISSIONS_KEY = "ai:global:admissions:zset"
    QUEUE_KEY = "ai:global:queue:zset"
    QUEUE_SEQ_KEY = "ai:global:queue:seq"
    INFLIGHT_KEY = "ai:global:inflight:zset"
    REQ_PREFIX = "ai:global:req:"
    IDEM_PREFIX = "ai:global:idem:"
    PROVIDER_INFLIGHT_PREFIX = "ai:provider:inflight:"
    PROVIDER_CB_PREFIX = "ai:provider:cb:"

    def __init__(
        self,
        *,
        limit: Optional[int] = None,
        window_seconds: Optional[int] = None,
        max_queue_size: Optional[int] = None,
        max_wait_seconds: Optional[int] = None,
        max_inflight: Optional[int] = None,
        provider_max_inflight: Optional[int] = None,
        user_limit: Optional[int] = None,
        heartbeat_timeout_seconds: int = 12,
        key_prefix: str = "",
        redis_getter: Optional[Callable[[], Any]] = None,
        now_ms_fn: Optional[Callable[[], int]] = None,
    ):
        self.limit = int(limit if limit is not None else getattr(settings, "AI_GLOBAL_LIMIT_PER_WINDOW", 100))
        if user_limit is not None:
            self.user_limit = int(user_limit)
        elif limit is not None:
            self.user_limit = self.limit
        else:
            self.user_limit = int(getattr(settings, "AI_USER_LIMIT_PER_WINDOW", 40))
        self.window_ms = int(
            (window_seconds if window_seconds is not None else getattr(settings, "AI_GLOBAL_WINDOW_SECONDS", 60))
            * 1000
        )
        self.max_queue_size = int(
            max_queue_size if max_queue_size is not None else getattr(settings, "AI_MAX_QUEUE_SIZE", 500)
        )
        self.max_wait_ms = int(
            (max_wait_seconds if max_wait_seconds is not None else getattr(settings, "AI_MAX_QUEUE_WAIT_SECONDS", 90))
            * 1000
        )
        self.max_inflight = int(
            max_inflight if max_inflight is not None else getattr(settings, "AI_MAX_INFLIGHT", 20)
        )
        self.provider_max_inflight = int(
            provider_max_inflight
            if provider_max_inflight is not None
            else getattr(settings, "AI_PROVIDER_MAX_INFLIGHT", 12)
        )
        self.heartbeat_timeout_ms = int(heartbeat_timeout_seconds * 1000)
        self.key_prefix = key_prefix
        self._redis_getter = redis_getter or get_redis
        self._now_ms_fn = now_ms_fn  # None => Redis TIME (production default)

    def _k(self, suffix: str) -> str:
        return f"{self.key_prefix}{suffix}"

    def _get_redis_or_fail(self):
        if not getattr(settings, "REDIS_ENABLED", True) and self._redis_getter is get_redis:
            raise AIRateLimiterUnavailableError(
                "AI service is temporarily unavailable because distributed rate limiting is disabled."
            )
        try:
            r = self._redis_getter()
        except Exception as exc:
            raise AIRateLimiterUnavailableError(
                "AI service is temporarily unavailable because Redis is unreachable."
            ) from exc
        if r is None:
            raise AIRateLimiterUnavailableError(
                "AI service is temporarily unavailable because Redis coordination is down."
            )
        return r

    def _eval_lua(self, r, script: str, keys: list[str], args: list[Any]):
        try:
            return r.eval(script, len(keys), *keys, *args)
        except Exception as exc:
            err_cls = type(exc).__name__
            if isinstance(exc, (OSError, TimeoutError, ConnectionError)) or "Connection" in err_cls or "Timeout" in err_cls:
                reset_redis()
            raise AIRateLimiterUnavailableError(
                "AI admission check failed due to Redis communication error."
            ) from exc

    def _now_override(self) -> int:
        if self._now_ms_fn is not None:
            return int(self._now_ms_fn())
        return -1

    @staticmethod
    def hash_payload(user_id: str, message: str, endpoint: str = "/copilot/chat") -> str:
        canonical = f"{user_id}|{endpoint}|{message.strip()}"
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def submit(
        self,
        *,
        user_id: str,
        payload_hash: str,
        idempotency_key: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> AdmissionDecision:
        r = self._get_redis_or_fail()
        req_id = request_id or str(uuid.uuid4())
        has_idem = bool(idempotency_key and str(idempotency_key).strip())
        idem_clean = str(idempotency_key).strip()[:160] if has_idem else "__none__"
        idem_key = self._k(f"{self.IDEM_PREFIX}{user_id}:{idem_clean}")
        req_key = self._k(f"{self.REQ_PREFIX}{req_id}")
        user_zset_key = self._k(f"ai:user:{user_id}:zset")

        res = self._eval_lua(
            r,
            _LUA_ADMIT_OR_ENQUEUE,
            [
                self._k(self.ADMISSIONS_KEY),
                self._k(self.QUEUE_KEY),
                idem_key,
                req_key,
                self._k(self.QUEUE_SEQ_KEY),
                user_zset_key,
            ],
            [
                self._now_override(),
                self.window_ms,
                self.limit,
                self.max_queue_size,
                req_id,
                str(user_id),
                payload_hash,
                600,
                max(180, (self.max_wait_ms // 1000) + 120),
                "1" if has_idem else "0",
                self.user_limit,
            ],
        )

        status = str(res[0])
        out_req_id = str(res[1]) if len(res) > 1 and res[1] else req_id
        pos = int(res[2]) if len(res) > 2 else 0
        eta_ms = int(res[3]) if len(res) > 3 else 0
        active = int(res[4]) if len(res) > 4 else 0

        if status == "conflict":
            raise AIIdempotencyConflictError(
                "Idempotency-Key was already used with a different request payload."
            )
        if status == "in_progress":
            raise AIIdempotencyConflictError(
                "A request with this Idempotency-Key is currently in progress."
            )
        if status == "user_rate_limited":
            retry_s = max(1, (eta_ms + 999) // 1000)
            raise AIQueueFullError(
                f"Per-user AI rate limit reached. Please retry in {retry_s}s.",
                retry_after_seconds=retry_s,
            )
        if status == "queue_full":
            retry_s = max(1, (eta_ms + 999) // 1000)
            raise AIQueueFullError(
                f"AI request queue is full ({self.max_queue_size} waiting). Please retry in {retry_s}s.",
                retry_after_seconds=retry_s,
            )
        if status == "completed_replay":
            cached = str(res[5]) if len(res) > 5 else ""
            return AdmissionDecision(
                state="completed_replay",
                request_id=out_req_id,
                active_slots=active,
                limit=self.limit,
                window_ms=self.window_ms,
                cached_response=cached,
                idempotent_replay=True,
            )
        if status == "queued_replay":
            return AdmissionDecision(
                state="queued",
                request_id=out_req_id,
                position=pos,
                estimated_wait_ms=eta_ms,
                active_slots=active,
                limit=self.limit,
                window_ms=self.window_ms,
                idempotent_replay=True,
            )
        return AdmissionDecision(
            state=status,
            request_id=out_req_id,
            position=pos,
            estimated_wait_ms=eta_ms,
            active_slots=active,
            limit=self.limit,
            window_ms=self.window_ms,
            idempotent_replay=False,
        )

    def poll_queued(
        self,
        *,
        request_id: str,
        user_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> QueuePollResult:
        r = self._get_redis_or_fail()
        has_idem = bool(idempotency_key and user_id and str(idempotency_key).strip())
        idem_clean = str(idempotency_key).strip()[:160] if has_idem else "__none__"
        idem_key = self._k(f"{self.IDEM_PREFIX}{user_id}:{idem_clean}")
        req_key = self._k(f"{self.REQ_PREFIX}{request_id}")

        res = self._eval_lua(
            r,
            _LUA_POLL_AND_ADMIT,
            [
                self._k(self.ADMISSIONS_KEY),
                self._k(self.QUEUE_KEY),
                req_key,
                idem_key,
            ],
            [
                self._now_override(),
                self.window_ms,
                self.limit,
                self.max_wait_ms,
                self.heartbeat_timeout_ms,
                request_id,
                "1" if has_idem else "0",
                self._k(self.REQ_PREFIX),
            ],
        )
        return QueuePollResult(
            state=str(res[0]),
            position=int(res[1]),
            estimated_wait_ms=int(res[2]),
            active_slots=int(res[3]),
        )

    def mark_status(
        self,
        request_id: str,
        status: str,
        *,
        user_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        response_text: Optional[str] = None,
    ) -> None:
        try:
            r = self._get_redis_or_fail()
        except AIRateLimiterUnavailableError:
            return
        req_key = self._k(f"{self.REQ_PREFIX}{request_id}")
        try:
            pipe = r.pipeline()
            pipe.hset(req_key, mapping={"status": status})
            if response_text is not None:
                pipe.hset(req_key, mapping={"response": response_text[:8000]})
            if idempotency_key and user_id:
                idem_key = self._k(f"{self.IDEM_PREFIX}{user_id}:{str(idempotency_key).strip()[:160]}")
                updates = {"status": status}
                if response_text is not None:
                    updates["response"] = response_text[:8000]
                pipe.hset(idem_key, mapping=updates)
            pipe.execute()
        except Exception:
            pass

    def cancel(self, request_id: str, user_id: Optional[str] = None) -> bool:
        r = self._get_redis_or_fail()
        req_key = self._k(f"{self.REQ_PREFIX}{request_id}")
        try:
            owner = r.hget(req_key, "user_id")
            if owner is None:
                r.zrem(self._k(self.QUEUE_KEY), request_id)
                return False
            if user_id and str(owner) != str(user_id):
                return False
            pipe = r.pipeline()
            pipe.hset(req_key, mapping={"cancelled": "1", "status": "cancelled"})
            pipe.zrem(self._k(self.QUEUE_KEY), request_id)
            pipe.execute()
            return True
        except Exception as exc:
            reset_redis()
            raise AIRateLimiterUnavailableError("Failed to cancel AI request cleanly.") from exc

    def get_request_status(self, request_id: str, user_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        r = self._get_redis_or_fail()
        req_key = self._k(f"{self.REQ_PREFIX}{request_id}")
        try:
            data = r.hgetall(req_key)
            if not data:
                return None
            if user_id and data.get("user_id") and str(data["user_id"]) != str(user_id):
                return None
            rank = r.zrank(self._k(self.QUEUE_KEY), request_id)
            return {
                "request_id": request_id,
                "status": data.get("status", "unknown"),
                "cancelled": data.get("cancelled") == "1",
                "queue_position": (int(rank) + 1) if rank is not None else 0,
                "admitted_at_ms": int(data["admitted_at_ms"]) if data.get("admitted_at_ms") else None,
                "enqueued_at_ms": int(data["enqueued_at_ms"]) if data.get("enqueued_at_ms") else None,
            }
        except Exception as exc:
            raise AIRateLimiterUnavailableError("Failed to read AI request status.") from exc

    def acquire_inflight(self, token: str, lease_ms: int = 45_000) -> bool:
        r = self._get_redis_or_fail()
        res = self._eval_lua(
            r,
            _LUA_ACQUIRE_LEASE,
            [self._k(self.INFLIGHT_KEY)],
            [self._now_override(), self.max_inflight, lease_ms, token],
        )
        return int(res) == 1

    def release_inflight(self, token: str) -> None:
        try:
            r = self._redis_getter()
            if r is not None:
                r.zrem(self._k(self.INFLIGHT_KEY), token)
        except Exception:
            pass

    def acquire_provider_slot(self, provider_name: str, token: str, lease_ms: int = 30_000) -> bool:
        r = self._get_redis_or_fail()
        cb_key = self._k(f"{self.PROVIDER_CB_PREFIX}{provider_name}:open")
        if r.exists(cb_key):
            return False
        res = self._eval_lua(
            r,
            _LUA_ACQUIRE_LEASE,
            [self._k(f"{self.PROVIDER_INFLIGHT_PREFIX}{provider_name}")],
            [self._now_override(), self.provider_max_inflight, lease_ms, token],
        )
        return int(res) == 1

    def release_provider_slot(self, provider_name: str, token: str, *, success: bool) -> None:
        try:
            r = self._redis_getter()
            if r is None:
                return
            r.zrem(self._k(f"{self.PROVIDER_INFLIGHT_PREFIX}{provider_name}"), token)
            fail_key = self._k(f"{self.PROVIDER_CB_PREFIX}{provider_name}:failures")
            cb_key = self._k(f"{self.PROVIDER_CB_PREFIX}{provider_name}:open")
            if success:
                r.delete(fail_key)
            else:
                fails = r.incr(fail_key)
                r.expire(fail_key, 60)
                if fails >= 5:
                    r.setex(cb_key, 30, "1")
        except Exception:
            pass

    def metrics(self) -> Dict[str, Any]:
        r = self._get_redis_or_fail()
        now_ms = self._now_override()
        if now_ms < 0:
            sec, usec = r.time()
            now_ms = sec * 1000 + (usec // 1000)
        cutoff = now_ms - self.window_ms
        pipe = r.pipeline()
        pipe.zremrangebyscore(self._k(self.ADMISSIONS_KEY), "-inf", cutoff)
        pipe.zcard(self._k(self.ADMISSIONS_KEY))
        pipe.zcard(self._k(self.QUEUE_KEY))
        pipe.zremrangebyscore(self._k(self.INFLIGHT_KEY), "-inf", now_ms)
        pipe.zcard(self._k(self.INFLIGHT_KEY))
        _, active, queued, _, inflight = pipe.execute()
        return {
            "global_limit_per_60s": self.limit,
            "window_seconds": self.window_ms // 1000,
            "active_slots_used": int(active),
            "remaining_slots": max(0, self.limit - int(active)),
            "queued_requests": int(queued),
            "max_queue_size": self.max_queue_size,
            "inflight_generations": int(inflight),
            "max_inflight": self.max_inflight,
            "redis_connected": True,
        }


async def wait_for_global_slot_async(
    controller: GlobalAIAdmissionController,
    *,
    decision: AdmissionDecision,
    user_id: str,
    idempotency_key: Optional[str] = None,
    is_disconnected: Optional[Callable[[], Any]] = None,
    on_progress: Optional[Callable[[QueuePollResult], Any]] = None,
) -> bool:
    """
    Non-blocking async FIFO waiter. Never holds DB sessions or sleeps synchronously.
    Returns True when admitted; raises timeout/cancelled/unavailable errors otherwise.
    """
    if decision.state in ("accepted", "completed_replay"):
        return True

    while True:
        if is_disconnected is not None:
            disconnected = await is_disconnected() if asyncio.iscoroutinefunction(is_disconnected) else is_disconnected()
            if disconnected:
                await asyncio.to_thread(controller.cancel, decision.request_id, user_id=user_id)
                raise AIRequestCancelledError("Client disconnected while queued for AI response.")

        poll = await asyncio.to_thread(
            controller.poll_queued,
            request_id=decision.request_id,
            user_id=user_id,
            idempotency_key=idempotency_key,
        )
        if poll.state == "accepted":
            return True
        if poll.state == "cancelled":
            raise AIRequestCancelledError("AI request was cancelled while waiting in queue.")
        if poll.state == "timed_out":
            raise AIQueueTimeoutError("AI queue wait timeout exceeded. Please retry.")
        if poll.state == "missing":
            raise AIRequestCancelledError("AI request expired from queue.")

        if on_progress is not None:
            res = on_progress(poll)
            if asyncio.iscoroutine(res):
                await res

        sleep_s = min(1.0, max(0.15, poll.estimated_wait_ms / 1000.0 / 3.0))
        await asyncio.sleep(sleep_s)


def get_global_ai_controller() -> GlobalAIAdmissionController:
    return GlobalAIAdmissionController()
