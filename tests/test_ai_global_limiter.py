"""
Global Distributed AI Admission Controller Tests (Part 2 + Part 11).

Covers all 16 mandatory test criteria against REAL local Docker Redis:
1-2. 100 immediate slots, 101st..N queued FIFO
3-5. Rolling sliding-window boundaries (T=30s waits, T=59.999s waits, T=60.000s dispatches)
6. Staggered timestamps (no wall-clock reset at minute boundaries)
7. Queue full backpressure (HTTP 429 / Retry-After)
8-9. Idempotent retry without extra slot & payload mismatch 409 Conflict
10-12. Cancellation, heartbeat dead-worker eviction, queue timeout
13. Separate max in-flight semaphore & provider circuit breaker
14. Parallel race (ThreadPoolExecutor 150 concurrent calls -> <= 100 admitted)
15. Strict fail-closed when Redis unavailable (HTTP 503, zero memory fallback)
16. Live multi-replica Uvicorn HTTP test sharing single Redis global budget
"""
import concurrent.futures
import os
import socket
import subprocess
import sys
import time
import uuid
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.core.ai_limiter import (
    AIIdempotencyConflictError,
    AIQueueFullError,
    AIQueueTimeoutError,
    AIRateLimiterUnavailableError,
    AIRequestCancelledError,
    GlobalAIAdmissionController,
    wait_for_global_slot_async,
)
from backend.app.core.db import SessionLocal
from backend.app.models.user import RoleEnum, ViewScopeEnum
from tests.conftest import login_and_get_csrf, make_user


def _prefix():
    return f"test:ai:{uuid.uuid4().hex[:10]}:"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_01_to_05_exact_rolling_100_slots_and_60s_boundary(test_redis):
    clock_ms = [1_000_000]
    ctrl = GlobalAIAdmissionController(
        limit=100,
        window_seconds=60,
        max_queue_size=200,
        key_prefix=_prefix(),
        now_ms_fn=lambda: clock_ms[0],
    )

    # 1. Requests 1..100 across different staff/admins admitted immediately at T=0
    for i in range(100):
        d = ctrl.submit(user_id=f"user-{i % 25}", payload_hash=f"h-{i}")
        assert d.state == "accepted", f"Req {i+1} should be accepted, got {d.state}"
        assert d.active_slots == i + 1

    # 2. Requests 101, 102, 103 enter strict FIFO queue
    d101 = ctrl.submit(user_id="user-101", payload_hash="h-101")
    d102 = ctrl.submit(user_id="user-102", payload_hash="h-102")
    d103 = ctrl.submit(user_id="user-103", payload_hash="h-103")
    assert d101.state == "queued" and d101.position == 1
    assert d102.state == "queued" and d102.position == 2
    assert d103.state == "queued" and d103.position == 3

    # 3. At T = +30.000s: 101st MUST still be waiting
    clock_ms[0] = 1_030_000
    assert ctrl.poll_queued(request_id=d101.request_id).state == "queued"
    assert ctrl.metrics()["active_slots_used"] == 100

    # 4. At T = +59.999s (59,999 ms elapsed): 101st MUST still wait!
    clock_ms[0] = 1_059_999
    p59999 = ctrl.poll_queued(request_id=d101.request_id)
    assert p59999.state == "queued" and p59999.position == 1
    assert ctrl.metrics()["active_slots_used"] == 100

    # 5. At exact T = +60.000s: T=0 slots expire! Strict FIFO admits 101, 102, 103 in order!
    clock_ms[0] = 1_060_000
    # Strict FIFO check: while 101 hasn't dequeued, all 100 oldest expired -> up to available capacity opens!
    assert ctrl.poll_queued(request_id=d101.request_id).state == "accepted"
    assert ctrl.poll_queued(request_id=d102.request_id).state == "accepted"
    assert ctrl.poll_queued(request_id=d103.request_id).state == "accepted"


def test_06_staggered_timestamps_no_wall_clock_reset(test_redis):
    clock_ms = [2_000_000]
    ctrl = GlobalAIAdmissionController(
        limit=100,
        window_seconds=60,
        key_prefix=_prefix(),
        now_ms_fn=lambda: clock_ms[0],
    )

    # 60 slots admitted at T=0
    for i in range(60):
        assert ctrl.submit(user_id=f"u-{i}", payload_hash=f"a-{i}").state == "accepted"

    # 40 slots admitted at T=+20s
    clock_ms[0] = 2_020_000
    for i in range(60, 100):
        assert ctrl.submit(user_id=f"u-{i}", payload_hash=f"a-{i}").state == "accepted"

    # Request 101 queued at T=+25s
    clock_ms[0] = 2_025_000
    q101 = ctrl.submit(user_id="u-101", payload_hash="a-101")
    assert q101.state == "queued"

    # At T=+60s: ONLY the 60 from T=0 expire! The 40 from T=20s remain active!
    clock_ms[0] = 2_060_000
    m60 = ctrl.metrics()
    assert m60["active_slots_used"] == 40
    assert m60["remaining_slots"] == 60

    # Poll dispatches q101 (so active becomes 41)
    assert ctrl.poll_queued(request_id=q101.request_id).state == "accepted"

    # Refill remaining 59 slots at T=+60s -> now 40 (from T=20s) + 1 + 59 = 100 active
    for i in range(59):
        assert ctrl.submit(user_id=f"u2-{i}", payload_hash=f"b-{i}").state == "accepted"

    # At T=+79.999s -> all 40 from T=20s STILL occupied -> total 100 active!
    clock_ms[0] = 2_079_999
    assert ctrl.metrics()["active_slots_used"] == 100

    # At T=+80.000s -> the 40 from T=20s expire individually, leaving 60 from T=60s active!
    clock_ms[0] = 2_080_000
    assert ctrl.metrics()["active_slots_used"] == 60


def test_07_fifo_strict_ordering_and_queue_full_backpressure(test_redis):
    clock_ms = [3_000_000]
    ctrl = GlobalAIAdmissionController(
        limit=2,
        window_seconds=60,
        max_queue_size=3,
        heartbeat_timeout_seconds=120,
        key_prefix=_prefix(),
        now_ms_fn=lambda: clock_ms[0],
    )
    assert ctrl.submit(user_id="u1", payload_hash="h1").state == "accepted"
    clock_ms[0] += 10_000
    assert ctrl.submit(user_id="u2", payload_hash="h2").state == "accepted"

    # Fill bounded queue of size 3
    q1 = ctrl.submit(user_id="u3", payload_hash="h3")
    q2 = ctrl.submit(user_id="u4", payload_hash="h4")
    q3 = ctrl.submit(user_id="u5", payload_hash="h5")
    assert (q1.position, q2.position, q3.position) == (1, 2, 3)

    # 4th waiter overflows bounded queue -> immediate backpressure
    with pytest.raises(AIQueueFullError) as exc_info:
        ctrl.submit(user_id="u6", payload_hash="h6")
    assert exc_info.value.retry_after_seconds >= 1

    # Advance to expire ONLY 1 slot (u1 at T=0) -> u3 (rank 0) MUST admit, u4 MUST still wait!
    clock_ms[0] = 3_060_000
    assert ctrl.poll_queued(request_id=q2.request_id).state == "queued"  # u3 is ahead of u4!
    assert ctrl.poll_queued(request_id=q1.request_id).state == "accepted"  # u3 admitted!
    assert ctrl.poll_queued(request_id=q2.request_id).state == "queued"  # active=2 again


def test_08_and_09_idempotency_dedupe_and_conflict(test_redis):
    clock_ms = [4_000_000]
    ctrl = GlobalAIAdmissionController(
        limit=100,
        window_seconds=60,
        key_prefix=_prefix(),
        now_ms_fn=lambda: clock_ms[0],
    )
    h1 = ctrl.hash_payload("u1", "how many patients?")
    d1 = ctrl.submit(user_id="u1", payload_hash=h1, idempotency_key="idem-abc")
    assert d1.state == "accepted" and not d1.idempotent_replay
    assert ctrl.metrics()["active_slots_used"] == 1

    ctrl.mark_status(d1.request_id, "completed", user_id="u1", idempotency_key="idem-abc", response_text="42 patients")

    # Retry identical payload + key -> replay, ZERO extra slot consumed!
    d2 = ctrl.submit(user_id="u1", payload_hash=h1, idempotency_key="idem-abc")
    assert d2.state == "completed_replay"
    assert d2.idempotent_replay is True
    assert d2.cached_response == "42 patients"
    assert ctrl.metrics()["active_slots_used"] == 1

    # Same key with DIFFERENT payload -> AIIdempotencyConflictError
    h_diff = ctrl.hash_payload("u1", "different question")
    with pytest.raises(AIIdempotencyConflictError):
        ctrl.submit(user_id="u1", payload_hash=h_diff, idempotency_key="idem-abc")


def test_10_11_12_cancellation_dead_worker_eviction_and_timeout(test_redis):
    clock_ms = [5_000_000]
    ctrl = GlobalAIAdmissionController(
        limit=1,
        window_seconds=60,
        max_queue_size=10,
        max_wait_seconds=45,
        heartbeat_timeout_seconds=10,
        key_prefix=_prefix(),
        now_ms_fn=lambda: clock_ms[0],
    )
    ctrl.submit(user_id="u0", payload_hash="h0")
    q1 = ctrl.submit(user_id="u1", payload_hash="h1")
    q2 = ctrl.submit(user_id="u2", payload_hash="h2")
    assert q1.position == 1 and q2.position == 2

    # Cancel q1 -> q2 promotes immediately to position 1
    assert ctrl.cancel(q1.request_id, user_id="u1") is True
    p2 = ctrl.poll_queued(request_id=q2.request_id)
    assert p2.state == "queued" and p2.position == 1

    # Enqueue q3 whose heartbeat goes stale (dead client)
    q3 = ctrl.submit(user_id="u3", payload_hash="h3")
    clock_ms[0] += 15_000  # 15s > 10s heartbeat timeout; q2 renews heartbeat
    ctrl.poll_queued(request_id=q2.request_id)
    # q2 dies, q3 polls -> stale head q2 is NOT stale? Wait: q3 never polled for 15s, so q3 is stale, swap check:
    q4 = ctrl.submit(user_id="u4", payload_hash="h4")
    clock_ms[0] += 15_000  # Now q2 & q3 are both >10s silent; q4 polls -> stale heads evicted!
    p4 = ctrl.poll_queued(request_id=q4.request_id)
    assert p4.state == "queued" and p4.position == 1

    # Advance past max_wait_seconds (45s) -> q4 times out cleanly
    clock_ms[0] += 50_000
    assert ctrl.poll_queued(request_id=q4.request_id).state == "timed_out"


def test_13_inflight_cap_and_provider_circuit_breaker(test_redis):
    ctrl = GlobalAIAdmissionController(
        limit=100,
        window_seconds=60,
        max_inflight=3,
        provider_max_inflight=2,
        key_prefix=_prefix(),
    )
    tokens = [f"tok-{i}" for i in range(4)]
    assert ctrl.acquire_inflight(tokens[0]) is True
    assert ctrl.acquire_inflight(tokens[1]) is True
    assert ctrl.acquire_inflight(tokens[2]) is True
    assert ctrl.acquire_inflight(tokens[3]) is False  # Max 3 simultaneous generations!
    ctrl.release_inflight(tokens[0])
    assert ctrl.acquire_inflight(tokens[3]) is True

    # Provider circuit breaker opens after 5 consecutive failures
    for i in range(5):
        assert ctrl.acquire_provider_slot("Groq", f"p-{i}") is True
        ctrl.release_provider_slot("Groq", f"p-{i}", success=False)
    assert ctrl.acquire_provider_slot("Groq", "p-after") is False  # Circuit open -> skip cleanly!


def test_14_parallel_150_submissions_atomic_lua_exactly_100_admitted(test_redis):
    # Use Redis authoritative TIME (now_ms_fn=None) under true 25-thread contention
    ctrl = GlobalAIAdmissionController(
        limit=100,
        window_seconds=60,
        max_queue_size=200,
        key_prefix=_prefix(),
        now_ms_fn=None,
    )

    def _submit_one(idx: int):
        return ctrl.submit(user_id=f"staff-{idx % 30}", payload_hash=f"race-{idx}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=25) as pool:
        decisions = list(pool.map(_submit_one, range(150)))

    accepted = [d for d in decisions if d.state == "accepted"]
    queued = [d for d in decisions if d.state == "queued"]
    assert len(accepted) == 100, f"Expected exact 100 accepted, got {len(accepted)}"
    assert len(queued) == 50, f"Expected 50 queued, got {len(queued)}"
    # Verify FIFO positions 1..50 are unique without gaps or collisions
    assert sorted(d.position for d in queued) == list(range(1, 51))
    assert ctrl.metrics()["active_slots_used"] == 100


def test_15_strict_fail_closed_when_redis_unavailable(client, db_session):
    admin, pw = make_user(db_session, role=RoleEnum.admin)
    csrf = login_and_get_csrf(client, admin.email, pw)

    # Simulate Redis outage -> MUST NOT fall back to in-memory limiter; MUST return 503
    with patch("backend.app.core.ai_limiter.get_redis", return_value=None):
        resp = client.post(
            "/api/v1/copilot/chat",
            json={"message": "What tests are available?"},
            headers={"X-CSRF-Token": csrf},
        )
        assert resp.status_code == 503, f"Expected fail-closed 503, got {resp.status_code} {resp.text}"


def test_16_multi_replica_shared_global_100_limit_across_processes(test_redis, db_session):
    """Launch TWO separate uvicorn processes sharing local Redis 127.0.0.1:6380/1 and verify global 100 limit."""
    admin, pw = make_user(db_session, role=RoleEnum.admin)
    admin_email = admin.email
    db_session.rollback()
    db_session.close()
    p1 = _free_port()
    p2 = _free_port()

    env = os.environ.copy()
    env["DATABASE_URL"] = os.environ["DATABASE_URL"]
    env["REDIS_URL"] = os.environ["REDIS_URL"]
    env["REDIS_ENABLED"] = "true"
    env["ENVIRONMENT"] = "development"
    env["ENABLE_RECAPTCHA"] = "false"
    env["LOGIN_RATE_LIMIT"] = "1000/minute"
    env["GROQ_API_KEY"] = ""
    env["NVIDIA_API_KEY"] = ""

    # Flush AI keys cleanly before test
    for k in test_redis.keys("ai:*"):
        test_redis.delete(k)

    proc1 = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1", "--port", str(p1)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc2 = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.app.main:app", "--host", "127.0.0.1", "--port", str(p2)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Wait for both replicas ready
        for port in (p1, p2):
            ready = False
            for _ in range(80):
                try:
                    if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0).status_code == 200:
                        ready = True
                        break
                except Exception:
                    time.sleep(0.25)
            assert ready, f"Uvicorn replica on port {port} failed to become ready"

        with httpx.Client(base_url=f"http://127.0.0.1:{p1}", timeout=10.0) as c1:
            r_login = c1.post("/api/v1/auth/login", json={"email": admin_email, "password": pw})
            assert r_login.status_code == 200
            cookies = dict(r_login.cookies)
            csrf = r_login.json()["csrf_token"]

        # Send 50 deterministic AI queries to Replica 1 + 50 to Replica 2 = 100 global slots
        def hit_replica(port: int, idx: int) -> str:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", cookies=cookies, timeout=15.0) as cx:
                with cx.stream(
                    "POST",
                    "/api/v1/copilot/chat",
                    json={"message": f"How many tests are in catalog? ({idx})"},
                    headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"multi-{idx}-{uuid.uuid4().hex[:6]}"},
                ) as resp:
                    assert resp.status_code == 200
                    return resp.headers.get("X-AI-Admission-State", "")

        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
            futs = [pool.submit(hit_replica, p1 if i < 50 else p2, i) for i in range(100)]
            states = [f.result() for f in futs]

        assert states.count("accepted") == 100

        # Request #101 hitting Replica 2 MUST observe shared global count == 100 and enter queue!
        with httpx.Client(base_url=f"http://127.0.0.1:{p2}", cookies=cookies, timeout=5.0) as c2:
            # Verify via controller submission/header right at 101st call (or cancel right after queued header)
            with c2.stream(
                "POST",
                "/api/v1/copilot/chat",
                json={"message": "101st across replicas"},
                headers={"X-CSRF-Token": csrf, "Idempotency-Key": f"multi-101-{uuid.uuid4().hex[:6]}"},
            ) as r101:
                assert r101.status_code == 200
                assert r101.headers.get("X-AI-Admission-State") == "queued"
                req_id = r101.headers.get("X-AI-Request-Id")
                assert req_id
                c2.post(f"/api/v1/copilot/chat/{req_id}/cancel", headers={"X-CSRF-Token": csrf})
    finally:
        proc1.terminate()
        proc2.terminate()
        proc1.wait(timeout=5)
        proc2.wait(timeout=5)
        for k in test_redis.keys("ai:*"):
            test_redis.delete(k)
