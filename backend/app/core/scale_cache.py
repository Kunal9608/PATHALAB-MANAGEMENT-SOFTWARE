"""High-throughput two-tier cache (process L1 LRU + Redis singleflight + O(1) versioned invalidation).

Designed for 10k-15k req/s multi-worker FastAPI deployments:
- Process L1 absorbs hot bursts with 0 Redis/DB network round-trips for short TTLs.
- Redis L2 shares pre-computed payloads across all API workers.
- O(1) namespace version bumps (`INCR`) invalidate paginated variants without Redis `SCAN`.
- In-process singleflight + optional Redis NX lock prevent cold-cache stampedes against Postgres.
"""
from __future__ import annotations

from collections import OrderedDict
import copy
import json
import logging
import threading
import time
import uuid
from typing import Any, Callable, Optional, TypeVar

from fastapi import Response
from starlette.concurrency import run_in_threadpool

from backend.app.config import settings
from backend.app.core.redis_client import get_redis

logger = logging.getLogger("akriti.scale_cache")

T = TypeVar("T")

_MAX_L1_ITEMS = 2048
_NS_VER_L1_TTL = 1.0  # Sync Redis namespace version at most once per second per worker

_l1_lock = threading.RLock()
_l1_store: OrderedDict[str, tuple[float, Any, Optional[bytes]]] = OrderedDict()
_ns_ver_cache: dict[str, tuple[float, int]] = {}

_inflight_guard = threading.Lock()
_inflight_locks: OrderedDict[str, threading.RLock] = OrderedDict()


_LUA_RELEASE_LOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


def _release_dist_lock(r, dist_lock_key: str, lock_token: str) -> None:
    try:
        r.eval(_LUA_RELEASE_LOCK, 1, dist_lock_key, lock_token)
    except Exception:
        pass


def _get_inflight_lock(full_key: str) -> threading.RLock:
    with _inflight_guard:
        lock = _inflight_locks.get(full_key)
        if lock is not None:
            _inflight_locks.move_to_end(full_key)
            return lock
        lock = threading.RLock()
        if len(_inflight_locks) >= 4096:
            # Evict oldest unlocked entries only so active in-flight mutual exclusion is never broken
            for k in list(_inflight_locks.keys()):
                if len(_inflight_locks) < 3500:
                    break
                cand = _inflight_locks.get(k)
                if cand is not None and cand.acquire(blocking=False):
                    try:
                        _inflight_locks.pop(k, None)
                    finally:
                        cand.release()
        _inflight_locks[full_key] = lock
        return lock


def _get_namespace_version(namespace: str) -> int:
    now = time.monotonic()
    with _l1_lock:
        cached = _ns_ver_cache.get(namespace)
        if cached is not None and cached[0] > now:
            return cached[1]
        current_local = cached[1] if cached is not None else 1

    r = get_redis()
    ver = current_local
    if r is not None:
        try:
            raw = r.get(f"akriti:nsver:{namespace}")
            if raw is None:
                # Preserve monotonic growth even on cold Redis startup
                r.set(f"akriti:nsver:{namespace}", str(current_local), nx=True)
            else:
                ver = int(raw)
        except Exception:
            pass

    with _l1_lock:
        _ns_ver_cache[namespace] = (now + _NS_VER_L1_TTL, ver)
    return ver


def invalidate_namespace(namespace: str) -> None:
    """O(1) invalidation of all keys under `namespace` locally and across workers."""
    prefix = f"{namespace}:"
    with _l1_lock:
        for k in [key for key in _l1_store.keys() if key.startswith(prefix)]:
            _l1_store.pop(k, None)
        prev = _ns_ver_cache.get(namespace)
        next_local = (prev[1] if prev is not None else 1) + 1
        _ns_ver_cache[namespace] = (time.monotonic() + _NS_VER_L1_TTL, next_local)

    r = get_redis()
    if r is not None:
        try:
            new_ver = int(r.incr(f"akriti:nsver:{namespace}"))
            with _l1_lock:
                _ns_ver_cache[namespace] = (time.monotonic() + _NS_VER_L1_TTL, new_ver)
        except Exception:
            pass


def _l1_get(l1_key: str) -> Optional[Any]:
    now = time.monotonic()
    with _l1_lock:
        entry = _l1_store.get(l1_key)
        if entry is None:
            return None
        expires_at, val, _raw_bytes = entry
        if expires_at <= now:
            _l1_store.pop(l1_key, None)
            return None
        _l1_store.move_to_end(l1_key)
        return val


def _l1_get_bytes(l1_key: str) -> Optional[bytes]:
    now = time.monotonic()
    with _l1_lock:
        entry = _l1_store.get(l1_key)
        if entry is None:
            return None
        expires_at, val, raw_bytes = entry
        if expires_at <= now:
            _l1_store.pop(l1_key, None)
            return None
        if raw_bytes is None:
            raw_bytes = json.dumps(val, default=str).encode("utf-8")
            _l1_store[l1_key] = (expires_at, val, raw_bytes)
        _l1_store.move_to_end(l1_key)
        return raw_bytes


def _l1_set(l1_key: str, val: Any, ttl_seconds: float, raw_bytes: Optional[bytes] = None) -> None:
    if ttl_seconds <= 0:
        return
    expires_at = time.monotonic() + ttl_seconds
    with _l1_lock:
        _l1_store[l1_key] = (expires_at, val, raw_bytes)
        _l1_store.move_to_end(l1_key)
        while len(_l1_store) > _MAX_L1_ITEMS:
            _l1_store.popitem(last=False)


def try_get_l1_json_bytes_fast(namespace: str, subkey: str) -> Optional[bytes]:
    """Zero-network event-loop L1 check returning pre-serialized JSON bytes if fresh."""
    now = time.monotonic()
    with _l1_lock:
        ns_entry = _ns_ver_cache.get(namespace)
        if ns_entry is None or ns_entry[0] <= now:
            return None
        l1_key = f"{namespace}:v{ns_entry[1]}:{subkey}"
        entry = _l1_store.get(l1_key)
        if entry is None:
            return None
        expires_at, val, raw_bytes = entry
        if expires_at <= now:
            _l1_store.pop(l1_key, None)
            return None
        if raw_bytes is None:
            raw_bytes = json.dumps(val, default=str).encode("utf-8")
            _l1_store[l1_key] = (expires_at, val, raw_bytes)
        _l1_store.move_to_end(l1_key)
        return raw_bytes


def get_or_compute_json_bytes(
    namespace: str,
    subkey: str,
    compute_fn: Callable[[], Any],
    *,
    redis_ttl: int = 30,
    l1_ttl: Optional[float] = None,
    distributed_singleflight: bool = False,
) -> bytes:
    """Compute/fetch cached payload and return pre-encoded UTF-8 JSON bytes."""
    if l1_ttl is None:
        l1_ttl = float(getattr(settings, "SCALE_L1_TTL_SECONDS", 2.0))

    ver = _get_namespace_version(namespace)
    l1_key = f"{namespace}:v{ver}:{subkey}"

    hit_bytes = _l1_get_bytes(l1_key)
    if hit_bytes is not None:
        return hit_bytes

    redis_key = f"akriti:sc:{l1_key}"
    r = get_redis()
    if r is not None:
        try:
            raw = r.get(redis_key)
            if raw is not None:
                raw_b = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                _l1_set(l1_key, json.loads(raw), l1_ttl, raw_bytes=raw_b)
                return raw_b
        except Exception:
            pass

    lock = _get_inflight_lock(l1_key)
    with lock:
        hit_bytes = _l1_get_bytes(l1_key)
        if hit_bytes is not None:
            return hit_bytes
        if r is not None:
            try:
                raw = r.get(redis_key)
                if raw is not None:
                    raw_b = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                    _l1_set(l1_key, json.loads(raw), l1_ttl, raw_bytes=raw_b)
                    return raw_b
            except Exception:
                pass

        acquired_dist_lock = False
        lock_token = uuid.uuid4().hex
        dist_lock_key = f"akriti:lock:{l1_key}"
        if distributed_singleflight and r is not None:
            try:
                acquired_dist_lock = bool(r.set(dist_lock_key, lock_token, nx=True, ex=15))
                if not acquired_dist_lock:
                    for _ in range(40):
                        time.sleep(0.1)
                        raw = r.get(redis_key)
                        if raw is not None:
                            raw_b = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
                            _l1_set(l1_key, json.loads(raw), l1_ttl, raw_bytes=raw_b)
                            return raw_b
                    # Re-check L1 / Redis once more after lock wait before recomputing
                    hit_bytes = _l1_get_bytes(l1_key)
                    if hit_bytes is not None:
                        return hit_bytes
                    raw_final = r.get(redis_key)
                    if raw_final is not None:
                        raw_b = raw_final.encode("utf-8") if isinstance(raw_final, str) else bytes(raw_final)
                        _l1_set(l1_key, json.loads(raw_final), l1_ttl, raw_bytes=raw_b)
                        return raw_b
            except Exception:
                pass

        try:
            value = compute_fn()
            raw_str = json.dumps(value, default=str)
            raw_b = raw_str.encode("utf-8")
            _l1_set(l1_key, value, l1_ttl, raw_bytes=raw_b)
            if r is not None:
                try:
                    r.set(redis_key, raw_str, ex=redis_ttl)
                except Exception:
                    pass
            return raw_b
        finally:
            if acquired_dist_lock and r is not None:
                _release_dist_lock(r, dist_lock_key, lock_token)


async def aget_json_response(
    namespace: str,
    subkey: str,
    compute_fn: Callable[[], Any],
    *,
    redis_ttl: int = 30,
    l1_ttl: Optional[float] = None,
    cache_control: str = "private, max-age=15",
    distributed_singleflight: bool = False,
) -> Response:
    """Async zero-copy JSON Response: returns from event-loop RAM on L1 hit, threadpools only on miss."""
    raw_b = try_get_l1_json_bytes_fast(namespace, subkey)
    if raw_b is None:
        raw_b = await run_in_threadpool(
            get_or_compute_json_bytes,
            namespace,
            subkey,
            compute_fn,
            redis_ttl=redis_ttl,
            l1_ttl=l1_ttl,
            distributed_singleflight=distributed_singleflight,
        )
    return Response(content=raw_b, media_type="application/json", headers={"Cache-Control": cache_control})


def get_or_compute(
    namespace: str,
    subkey: str,
    compute_fn: Callable[[], T],
    *,
    redis_ttl: int = 30,
    l1_ttl: Optional[float] = None,
    distributed_singleflight: bool = False,
) -> T:
    """Fetch from L1 -> Redis L2 -> singleflight compute_fn()."""
    if l1_ttl is None:
        l1_ttl = float(getattr(settings, "SCALE_L1_TTL_SECONDS", 2.0))

    ver = _get_namespace_version(namespace)
    l1_key = f"{namespace}:v{ver}:{subkey}"

    hit = _l1_get(l1_key)
    if hit is not None:
        return copy.deepcopy(hit) if isinstance(hit, (dict, list)) else hit

    redis_key = f"akriti:sc:{l1_key}"
    r = get_redis()
    if r is not None:
        try:
            raw = r.get(redis_key)
            if raw is not None:
                parsed = json.loads(raw)
                _l1_set(l1_key, parsed, l1_ttl)
                return copy.deepcopy(parsed) if isinstance(parsed, (dict, list)) else parsed
        except Exception:
            pass

    lock = _get_inflight_lock(l1_key)
    with lock:
        # Re-check after winning local singleflight lock
        hit = _l1_get(l1_key)
        if hit is not None:
            return copy.deepcopy(hit) if isinstance(hit, (dict, list)) else hit

        if r is not None:
            try:
                raw = r.get(redis_key)
                if raw is not None:
                    parsed = json.loads(raw)
                    _l1_set(l1_key, parsed, l1_ttl)
                    return copy.deepcopy(parsed) if isinstance(parsed, (dict, list)) else parsed
            except Exception:
                pass

        acquired_dist_lock = False
        lock_token = uuid.uuid4().hex
        dist_lock_key = f"akriti:lock:{l1_key}"
        if distributed_singleflight and r is not None:
            try:
                acquired_dist_lock = bool(r.set(dist_lock_key, lock_token, nx=True, ex=15))
                if not acquired_dist_lock:
                    for _ in range(40):
                        time.sleep(0.1)
                        raw = r.get(redis_key)
                        if raw is not None:
                            parsed = json.loads(raw)
                            _l1_set(l1_key, parsed, l1_ttl)
                            return copy.deepcopy(parsed) if isinstance(parsed, (dict, list)) else parsed
            except Exception:
                pass

        try:
            value = compute_fn()
            _l1_set(l1_key, value, l1_ttl)
            if r is not None:
                try:
                    r.set(redis_key, json.dumps(value, default=str), ex=redis_ttl)
                except Exception:
                    pass
            return copy.deepcopy(value) if isinstance(value, (dict, list)) else value
        finally:
            if acquired_dist_lock and r is not None:
                _release_dist_lock(r, dist_lock_key, lock_token)


from contextlib import contextmanager


@contextmanager
def lazy_db_session(request=None):
    """Open a SQLAlchemy Session only on cache misses while honoring FastAPI test overrides."""
    from backend.app.core.db import SessionLocal, get_db

    override = None
    if request is not None:
        app_obj = getattr(request, "app", None)
        overrides = getattr(app_obj, "dependency_overrides", None)
        if overrides:
            override = overrides.get(get_db)

    if override is not None:
        gen = override()
        db = next(gen)
        try:
            yield db
        finally:
            try:
                next(gen, None)
            except Exception:
                pass
        return

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

