"""Authentication service — login, OTP, password reset, lockouts."""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid
import logging
import secrets
import string

from sqlalchemy.orm import Session

from fastapi import HTTPException

from backend.app.core.security import (
    verify_password, hash_password, create_access_token,
    create_refresh_token, create_short_lived_token, decode_token,
    generate_otp, hash_otp, verify_otp, hash_token,
    validate_password_policy, verify_dummy_password
)
from backend.app.core.redis_client import get_redis
from backend.app.repositories import user_repo, session_repo
from backend.app.models.otp_request import OtpRequest, OtpPurposeEnum
from backend.app.models.user import User
from backend.app.services import audit_service, notification_service

logger = logging.getLogger(__name__)

import threading
import time

# Thread-safe bounded in-memory fallback for lockouts and failed attempts
_auth_lock = threading.Lock()
_MAX_INMEM_SECURITY_ENTRIES = 4096
_fail_counts: dict[str, tuple[float, int]] = {}   # email -> (expire_timestamp, count)
_lockouts: dict[str, float] = {}                  # email -> expire_timestamp
_otp_req_counts: dict[str, list] = {}
_otp_fail_counts: dict = {}
_otp_id_fail_counts: dict = {}
_otp_cooldowns: dict[str, float] = {}             # f"{email}:{purpose}" -> expire_timestamp
_consumed_reset_tokens: dict[str, float] = {}     # token_identifier -> expire_timestamp


def _cap_security_dict(store: dict, max_size: int = _MAX_INMEM_SECURITY_ENTRIES, now_ts: Optional[float] = None) -> None:
    """Prune expired entries and enforce bounded memory growth (caller must hold _auth_lock)."""
    if len(store) < max_size:
        return
    ts = now_ts if now_ts is not None else time.time()
    expired = []
    for k, v in list(store.items()):
        if isinstance(v, (int, float)) and ts >= v:
            expired.append(k)
        elif isinstance(v, tuple) and v and isinstance(v[0], (int, float)) and ts >= v[0]:
            expired.append(k)
        elif isinstance(v, list) and not v:
            expired.append(k)
    for k in expired:
        store.pop(k, None)
    while len(store) >= max_size:
        try:
            store.pop(next(iter(store)))
        except StopIteration:
            break


class ServiceUnavailableError(Exception):
    """Raised when shared security storage (e.g. Redis) is unavailable in production."""
    pass


# Redis Lua scripts for atomic ownership-verified mutations
RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""

FINALIZE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    redis.call('set', KEYS[1], 'consumed', 'EX', ARGV[2])
    return 1
else
    return 0
end
"""


def _acquire_reset_token_reservation(token_identifier: str, duration_seconds: int = 600, owner_id: Optional[str] = None) -> Optional[str]:
    """
    Atomically acquire a single-use reservation for a password-reset token.
    Associates the reservation with a unique, unpredictable owner identifier.
    Uses Redis atomic SET NX EX across workers if available.
    When Redis is unavailable or unconfigured, falls back to thread-safe local store,
    while PostgreSQL database transaction row locking (with_for_update) and persistent
    OtpRequest consumption markers guarantee distributed mutual exclusion and replay defense.
    Returns the owner identifier on success, or None if already reserved or consumed.
    """
    if not owner_id:
        owner_id = str(uuid.uuid4())

    now = time.time()
    r = get_redis()
    key = f"used_reset_token:{token_identifier}"
    if r:
        try:
            # SET with nx=True and ex=duration_seconds is atomic in Redis
            # Exactly one concurrent caller receives True; all others receive None/False
            acquired = r.set(key, owner_id, nx=True, ex=duration_seconds)
            if not acquired:
                return None
            with _auth_lock:
                _consumed_reset_tokens[token_identifier] = (now + float(duration_seconds), owner_id)
            return owner_id
        except Exception as e:
            logger.warning(f"Redis error during reset token acquisition: {e}. Falling back to database/in-memory lock.")

    # Graceful fallback: thread-safe local store + PostgreSQL row-level lock
    with _auth_lock:
        stored = _consumed_reset_tokens.get(token_identifier)
        if stored is not None:
            if isinstance(stored, tuple) and len(stored) == 2:
                exp, _ = stored
            else:
                exp = stored
            if now < exp:
                return None
            else:
                _consumed_reset_tokens.pop(token_identifier, None)
        _consumed_reset_tokens[token_identifier] = (now + float(duration_seconds), owner_id)
        return owner_id


def _release_reset_token_reservation(token_identifier: str, owner_id: Optional[str] = None) -> bool:
    """
    Atomically release reset token reservation only if caller still holds ownership.
    Prevents a stale worker whose reservation expired from releasing a reservation
    re-acquired by another worker.
    """
    if not owner_id:
        return False

    r = get_redis()
    key = f"used_reset_token:{token_identifier}"
    released = False
    if r:
        try:
            res = r.eval(RELEASE_LUA, 1, key, owner_id)
            released = bool(res)
        except Exception as e:
            logger.warning(f"Redis error releasing reset token reservation: {e}")

    now = time.time()
    with _auth_lock:
        stored = _consumed_reset_tokens.get(token_identifier)
        if stored is not None:
            if isinstance(stored, tuple) and len(stored) == 2:
                stored_exp, stored_owner = stored
                if stored_owner == owner_id:
                    _consumed_reset_tokens.pop(token_identifier, None)
                    released = True
            elif stored == owner_id:
                _consumed_reset_tokens.pop(token_identifier, None)
                released = True
    return released


def _finalize_reset_token_consumption(token_identifier: str, owner_id: Optional[str] = None, duration_seconds: int = 600) -> bool:
    """
    Atomically finalize consumption in Redis only if caller still holds ownership.
    If the reservation expired and was acquired by another owner, finalization fails
    and does not overwrite the newer reservation.
    """
    r = get_redis()
    key = f"used_reset_token:{token_identifier}"
    finalized = False
    if r:
        try:
            if owner_id:
                res = r.eval(FINALIZE_LUA, 1, key, owner_id, str(duration_seconds))
                finalized = bool(res)
            else:
                r.set(key, "consumed", ex=duration_seconds)
                finalized = True
        except Exception as e:
            logger.warning(f"Redis error finalizing reset token consumption: {e}")

    now = time.time()
    with _auth_lock:
        stored = _consumed_reset_tokens.get(token_identifier)
        if stored is not None:
            if isinstance(stored, tuple) and len(stored) == 2:
                stored_exp, stored_owner = stored
                if owner_id is None or stored_owner == owner_id:
                    _consumed_reset_tokens[token_identifier] = (now + float(duration_seconds), "consumed")
                    finalized = True
            else:
                _consumed_reset_tokens[token_identifier] = (now + float(duration_seconds), "consumed")
                finalized = True
        elif owner_id is None:
            _consumed_reset_tokens[token_identifier] = (now + float(duration_seconds), "consumed")
            finalized = True
    return finalized


def verify_short_lived_verification_token(token: str, expected_purpose: str, expected_user_id: uuid.UUID) -> tuple[str, int]:
    """Decode and validate a short-lived single-use verification token bound to actor and purpose."""
    if not token or not str(token).strip():
        raise PermissionError("OTP verification is required before proceeding.")
    try:
        payload = decode_token(token)
        if payload.get("type") != "short" or payload.get("purpose") != expected_purpose:
            raise ValueError("Invalid verification token type or purpose")
        if str(payload.get("sub") or "") != str(expected_user_id):
            raise ValueError("Verification token does not belong to current user")
    except Exception:
        raise PermissionError("Invalid or expired OTP verification token. Please verify a fresh OTP.")

    jti = payload.get("jti")
    token_identifier = f"{expected_purpose}:{jti or hash_token(token)}"
    exp_claim = payload.get("exp")
    if exp_claim:
        duration = max(60, int(float(exp_claim) - datetime.now(timezone.utc).timestamp()))
    else:
        duration = 600

    # Check if already consumed/reserved without reserving yet
    r = get_redis()
    if r:
        try:
            if r.get(f"used_reset_token:{token_identifier}") is not None:
                raise PermissionError("OTP verification token has already been used. Please verify a fresh OTP.")
        except PermissionError:
            raise
        except Exception:
            pass
    else:
        now = time.time()
        with _auth_lock:
            stored = _consumed_reset_tokens.get(token_identifier)
            if stored is not None:
                exp = stored[0] if isinstance(stored, tuple) else stored
                if now < exp:
                    raise PermissionError("OTP verification token has already been used. Please verify a fresh OTP.")

    return token_identifier, duration


def acquire_single_use_token_reservation(token_identifier: str, duration_seconds: int = 600) -> Optional[str]:
    """Reserve a verified short-lived token for atomic single-use consumption."""
    return _acquire_reset_token_reservation(token_identifier, duration_seconds=duration_seconds)


def release_single_use_token_reservation(token_identifier: str, owner_id: Optional[str]) -> bool:
    """Release an unconsumed reservation if validation/persistence failed before commit."""
    return _release_reset_token_reservation(token_identifier, owner_id)


def finalize_single_use_token_consumption(token_identifier: str, owner_id: Optional[str], duration_seconds: int = 600) -> bool:
    """Finalize single-use token consumption after commit."""
    return _finalize_reset_token_consumption(token_identifier, owner_id, duration_seconds=duration_seconds)


def _is_reservation_held_by(token_identifier: str, owner_id: str) -> bool:
    """
    Verify whether the reservation is actively held by owner_id in Redis/memory.
    Used before committing to ensure the reservation has not expired.
    """
    if not owner_id:
        return False

    r = get_redis()
    key = f"used_reset_token:{token_identifier}"
    if r:
        try:
            val = r.get(key)
            if val == owner_id:
                return True
            if val is not None:
                return False
        except Exception as e:
            logger.warning(f"Redis error checking reservation ownership: {e}")

    now = time.time()
    with _auth_lock:
        stored = _consumed_reset_tokens.get(token_identifier)
        if stored is not None:
            if isinstance(stored, tuple) and len(stored) == 2:
                stored_exp, stored_owner = stored
                if now < stored_exp and stored_owner == owner_id:
                    return True
            elif stored == owner_id:
                return True
    return False


def _is_reset_token_consumed(token_identifier: str) -> bool:
    r = get_redis()
    key = f"used_reset_token:{token_identifier}"
    if r:
        try:
            return r.get(key) is not None
        except Exception:
            pass

    now = time.time()
    with _auth_lock:
        stored = _consumed_reset_tokens.get(token_identifier)
        if stored is not None:
            if isinstance(stored, tuple) and len(stored) == 2:
                stored_exp, _ = stored
                if now < stored_exp:
                    return True
                _consumed_reset_tokens.pop(token_identifier, None)
            elif isinstance(stored, (int, float)):
                if now < stored:
                    return True
                _consumed_reset_tokens.pop(token_identifier, None)
    return False


def _mark_reset_token_consumed(token_identifier: str, duration_seconds: int = 600):
    _finalize_reset_token_consumption(token_identifier, owner_id=None, duration_seconds=duration_seconds)



def _redis_incr_fail(email: str, ip: str = "0.0.0.0") -> int:
    pair = f"{email}:{ip or '0.0.0.0'}"
    r = get_redis()
    key = f"fail_pair:{pair}"
    if r:
        try:
            count = r.incr(key)
            r.expire(key, 900)
            return int(count)
        except Exception as e:
            logger.warning(f"Redis fail incr error: {e}")

    now = time.time()
    with _auth_lock:
        if pair in _fail_counts:
            exp, count = _fail_counts[pair]
            if now < exp:
                new_count = count + 1
                _fail_counts[pair] = (now + 900.0, new_count)
                return new_count
        _fail_counts[pair] = (now + 900.0, 1)
        return 1


def _redis_incr_ip_fail(ip: str = "0.0.0.0") -> int:
    ip_key = f"fail_ip:{ip or '0.0.0.0'}"
    r = get_redis()
    if r:
        try:
            count = r.incr(ip_key)
            r.expire(ip_key, 900)
            return int(count)
        except Exception:
            pass
    now = time.time()
    with _auth_lock:
        exp, count = _fail_counts.get(ip_key, (now + 900.0, 0))
        new_count = (count + 1) if now < exp else 1
        _fail_counts[ip_key] = (now + 900.0, new_count)
        return new_count


def _redis_set_lockout(email: str, ip: str = "0.0.0.0", duration_seconds: int = 900):
    pair = f"{email}:{ip or '0.0.0.0'}"
    r = get_redis()
    key = f"lockout_pair:{pair}"
    if r:
        try:
            r.set(key, "1", ex=duration_seconds)
        except Exception as e:
            logger.warning(f"Redis set lockout error: {e}")

    now = time.time()
    with _auth_lock:
        _lockouts[pair] = now + float(duration_seconds)


def _redis_check_lockout(email: str, ip: str = "0.0.0.0") -> bool:
    pair = f"{email}:{ip or '0.0.0.0'}"
    r = get_redis()
    key = f"lockout_pair:{pair}"
    if r:
        try:
            val = r.get(key)
            if val is not None:
                return True
        except Exception as e:
            logger.warning(f"Redis check lockout error: {e}")

    now = time.time()
    with _auth_lock:
        exp = _lockouts.get(pair)
        if exp is not None:
            if now < exp:
                return True
            else:
                _lockouts.pop(pair, None)
    return False


def _redis_clear_fail(email: str, ip: str = "0.0.0.0"):
    pair = f"{email}:{ip or '0.0.0.0'}"
    r = get_redis()
    if r:
        try:
            r.delete(f"fail_pair:{pair}", f"lockout_pair:{pair}")
        except Exception as e:
            logger.warning(f"Redis clear fail error: {e}")

    with _auth_lock:
        _fail_counts.pop(pair, None)
        _lockouts.pop(pair, None)


def login(db: Session, email: str, password: str, ip: str,
          user_agent: Optional[str] = None) -> dict:
    email = user_repo.normalize_email(email)
    if _redis_check_lockout(email, ip):
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts from this connection. Please wait 15 minutes or login via OTP.",
            headers={"Retry-After": "900"},
        )

    user = user_repo.get_by_email(db, email)

    if user is None:
        verify_dummy_password(password)
        _redis_incr_ip_fail(ip)
        session_repo.record_login(db, email, "unknown_email", ip, user_agent)
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid credentials")

    is_valid, needs_rehash = verify_password(password, user.password_hash)
    if not is_valid:
        pair_count = _redis_incr_fail(email, ip)
        ip_count = _redis_incr_ip_fail(ip)
        if pair_count >= 5 or ip_count >= 20:
            _redis_set_lockout(email, ip, 900)
            session_repo.record_login(db, email, "locked_out", ip, user_agent, user.id)
            db.commit()
            raise HTTPException(
                status_code=429,
                detail="Too many failed login attempts from this device/IP. Please wait 15 minutes or login via OTP.",
                headers={"Retry-After": "900"},
            )
        session_repo.record_login(db, email, "bad_password", ip, user_agent, user.id)
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Check lock / inactive state ONLY AFTER password succeeds to prevent pre-auth account enumeration
    if getattr(user, "is_locked", False):
        session_repo.record_login(db, email, "locked_out", ip, user_agent, user.id)
        db.commit()
        raise PermissionError("Account is locked by administrator. Please contact administrator.")

    if not user.is_active or getattr(user, "deactivated_at", None) is not None:
        raise PermissionError("Account is inactive. Contact the administrator.")

    if needs_rehash:
        user.password_hash = hash_password(password)
        db.commit()

    _redis_clear_fail(email, ip)

    # Duplicate login block: auto-logout older sessions on other devices
    session_repo.revoke_all_user_sessions(db, user.id)

    session_repo.record_login(db, email, "success", ip, user_agent, user.id)

    if user.must_reset_password:
        reset_token = create_short_lived_token(str(user.id), "password_reset")
        db.commit()
        try:
            from backend.app.dependencies import invalidate_cached_user_sessions
            invalidate_cached_user_sessions(db, user.id)
        except Exception:
            pass
        return {
            "requires_password_reset": True,
            "reset_token": reset_token,
            "role": user.role,
            "user": {"id": str(user.id), "name": user.name, "role": user.role},
        }

    sid = uuid.uuid4()
    refresh_token = create_refresh_token(str(user.id), session_id=str(sid))
    token_hash = hash_token(refresh_token)

    # Parse user agent for device label
    device_label = _parse_device_label(user_agent or "")
    session = session_repo.create_session(db, user.id, token_hash, device_label, ip, session_id=sid)
    access_token = create_access_token(str(user.id), user.role, session_id=str(session.id))
    db.commit()
    try:
        from backend.app.dependencies import invalidate_cached_user_sessions
        invalidate_cached_user_sessions(db, user.id)
    except Exception:
        pass

    return {
        "requires_password_reset": False,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "role": user.role,
        "user": {
            "id": str(user.id),
            "name": user.name,
            "role": user.role,
            "email": user.email,
        },
    }


def request_otp(db: Session, email: str, purpose: str, ip: str) -> bool:
    valid_purposes = {e.value for e in OtpPurposeEnum}
    purpose_val = getattr(purpose, "value", purpose)
    if purpose_val not in valid_purposes:
        raise ValueError(f"Invalid or unauthorized OTP purpose: {purpose}")
    purpose = purpose_val
    email = user_repo.normalize_email(email)
    r = get_redis()
    now_ts = time.time()
    cooldown_key = f"otp_cooldown:{email}:{purpose}"

    # 1. 60-second cooldown enforcement per (email, purpose)
    redis_cooldown_checked = False
    if r:
        try:
            ttl = r.ttl(cooldown_key)
            redis_cooldown_checked = True
            if ttl and ttl > 0:
                raise PermissionError(f"Please wait {ttl} seconds before requesting another OTP.")
        except PermissionError:
            raise
        except Exception as e:
            logger.warning(f"Redis cooldown check warning: {e}")
    if not redis_cooldown_checked:
        with _auth_lock:
            _cap_security_dict(_otp_cooldowns, now_ts=now_ts)
            exp_ts = _otp_cooldowns.get(f"{email}:{purpose}", 0)
            if now_ts < exp_ts:
                remaining = int(exp_ts - now_ts) + 1
                raise PermissionError(f"Please wait {max(1, remaining)} seconds before requesting another OTP.")

    # 2. Rate limiting: max 3 OTPs per 10 min per email
    redis_rl_ok = False
    if r:
        try:
            rl_key = f"otp_rate:{email}"
            cur = r.incr(rl_key)
            if cur == 1:
                r.expire(rl_key, 600)
            redis_rl_ok = True
            if cur > 3:
                raise PermissionError("Too many OTP requests. Please wait 10 minutes.")
        except PermissionError:
            raise
        except Exception as e:
            logger.warning(f"Redis OTP rate check warning: {e}")
    if not redis_rl_ok:
        # Thread-safe bounded in-memory fallback
        now = datetime.now()
        with _auth_lock:
            _cap_security_dict(_otp_req_counts, now_ts=now_ts)
            reqs = _otp_req_counts.get(email, [])
            reqs = [t for t in reqs if (now - t).total_seconds() < 600]
            if len(reqs) >= 3:
                _otp_req_counts[email] = reqs
                raise PermissionError("Too many OTP requests. Please wait 10 minutes.")
            reqs.append(now)
            _otp_req_counts[email] = reqs

    user = user_repo.get_by_email(db, email)
    if not user:
        # Prevent account enumeration: set cooldown and return True silently without creating OTP
        cooldown_stored = False
        if r:
            try:
                r.setex(cooldown_key, 60, "1")
                cooldown_stored = True
            except Exception:
                pass
        if not cooldown_stored:
            with _auth_lock:
                _cap_security_dict(_otp_cooldowns, now_ts=now_ts)
                _otp_cooldowns[f"{email}:{purpose}"] = now_ts + 60.0
        return True

    target_email = (user.email or email).lower().strip()
    otp = generate_otp()
    otp_hash_val = hash_otp(otp, purpose=purpose, email=target_email)
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)

    otp_obj = OtpRequest(
        email=target_email,
        otp_hash=otp_hash_val,
        purpose=purpose,
        expires_at=expires,
        requesting_ip=ip,
    )
    db.add(otp_obj)
    db.commit()

    # Map OTP purpose to appropriate notification template
    event_type_map = {
        "login": "otp",
        "password_reset": "password_reset",
        "password_change": "password_change",
        "delete_verify": "delete_verify",
        "admin_create": "admin_create",
    }
    event_type = event_type_map.get(purpose, "otp")

    # Send notification synchronously so failures throw an error instead of silent failing
    try:
        notification_service.notify(event_type, target_email, {"otp": otp, "name": user.name})
    except Exception as e:
        logger.error(f"Failed to send OTP to {target_email}: {e}")
        # Delete the unused OTP request if sending failed
        db.delete(otp_obj)
        db.commit()
        raise PermissionError("Failed to send OTP. Please check service configuration.")

    # Set 60-second cooldown after successful dispatch
    cooldown_stored = False
    if r:
        try:
            r.setex(cooldown_key, 60, "1")
            cooldown_stored = True
        except Exception as e:
            logger.warning(f"Failed to set Redis cooldown: {e}")
    if not cooldown_stored:
        with _auth_lock:
            _cap_security_dict(_otp_cooldowns, now_ts=now_ts)
            _otp_cooldowns[f"{email}:{purpose}"] = now_ts + 60.0

    # Reset OTP failure counters
    if r:
        try:
            r.delete(f"otp_fail_pair:{email}:{ip or '0.0.0.0'}")
        except Exception as e:
            logger.warning(f"Failed to reset Redis OTP fail counter: {e}")
    with _auth_lock:
        _otp_fail_counts.pop(f"{email}:{ip or '0.0.0.0'}", None)

    return True


def _check_otp_throttle(email: str, ip: str) -> None:
    """Enforce per-IP and per-(email, IP) throttling for OTP attempts without global user DoS lockout."""
    pair = f"{email}:{ip or '0.0.0.0'}"
    r = get_redis()
    if r:
        try:
            if r.get(f"otp_throttle_pair:{pair}") or r.get(f"otp_throttle_ip:{ip or '0.0.0.0'}"):
                raise HTTPException(
                    status_code=429,
                    detail="Too many incorrect OTP attempts from this connection. Please wait 15 minutes before retrying.",
                    headers={"Retry-After": "900"},
                )
            return
        except HTTPException:
            raise
        except Exception:
            pass
    now_ts = time.time()
    with _auth_lock:
        exp = _lockouts.get(f"otp:{pair}", 0.0)
        if now_ts < exp:
            raise HTTPException(
                status_code=429,
                detail="Too many incorrect OTP attempts from this connection. Please wait 15 minutes before retrying.",
                headers={"Retry-After": "900"},
            )


def _record_otp_failure(email: str, ip: str) -> int:
    pair = f"{email}:{ip or '0.0.0.0'}"
    ip_addr = ip or "0.0.0.0"
    r = get_redis()
    pair_cnt = 1
    ip_cnt = 1
    if r:
        try:
            pair_cnt = int(r.incr(f"otp_fail_pair:{pair}"))
            r.expire(f"otp_fail_pair:{pair}", 300)
            ip_cnt = int(r.incr(f"otp_fail_ip:{ip_addr}"))
            r.expire(f"otp_fail_ip:{ip_addr}", 300)
            if pair_cnt >= 5:
                r.setex(f"otp_throttle_pair:{pair}", 900, "1")
            if ip_cnt >= 25:
                r.setex(f"otp_throttle_ip:{ip_addr}", 900, "1")
            return pair_cnt
        except Exception:
            pass
    now_ts = time.time()
    with _auth_lock:
        exp, cnt = _otp_fail_counts.get(pair, (now_ts + 300.0, 0))
        pair_cnt = (cnt + 1) if now_ts < exp else 1
        _otp_fail_counts[pair] = (now_ts + 300.0, pair_cnt)
        if pair_cnt >= 5:
            _lockouts[f"otp:{pair}"] = now_ts + 900.0
    return pair_cnt


def _record_otp_obj_failure(otp_id: uuid.UUID) -> int:
    """Global per-OtpRequest.id brute-force counter across all IPs (stops distributed IP rotation)."""
    oid = str(otp_id)
    r = get_redis()
    if r:
        try:
            key = f"otp_fail_oid:{oid}"
            cnt = int(r.incr(key))
            r.expire(key, 900)
            return cnt
        except Exception:
            pass
    now_ts = time.time()
    with _auth_lock:
        _cap_security_dict(_otp_id_fail_counts, now_ts=now_ts)
        exp, cnt = _otp_id_fail_counts.get(oid, (now_ts + 900.0, 0))
        new_cnt = (cnt + 1) if now_ts < exp else 1
        _otp_id_fail_counts[oid] = (now_ts + 900.0, new_cnt)
        return new_cnt


def _clear_otp_failure(email: str, ip: str) -> None:
    pair = f"{email}:{ip or '0.0.0.0'}"
    r = get_redis()
    if r:
        try:
            r.delete(f"otp_fail_pair:{pair}", f"otp_throttle_pair:{pair}")
        except Exception:
            pass
    with _auth_lock:
        _otp_fail_counts.pop(pair, None)
        _lockouts.pop(f"otp:{pair}", None)


def verify_otp_code(db: Session, email: str, otp_code: str, purpose: str,
                    ip: Optional[str] = None, user_agent: Optional[str] = None) -> dict:
    from sqlalchemy import text as _sql_text

    valid_purposes = {e.value for e in OtpPurposeEnum}
    purpose_val = getattr(purpose, "value", purpose)
    if purpose_val not in valid_purposes:
        raise ValueError(f"Invalid or unauthorized OTP purpose: {purpose}")

    if not otp_code or not str(otp_code).strip().isdigit():
        raise ValueError("OTP must contain only numeric characters")

    email = user_repo.normalize_email(email)
    client_ip = ip or "0.0.0.0"
    _check_otp_throttle(email, client_ip)
    now = datetime.now(timezone.utc)
    stored_user = user_repo.get_by_email(db, email)
    otp_email = (stored_user.email.lower().strip() if stored_user and stored_user.email else email)

    # Acquire row-level lock on latest active OTP request so concurrent verifications serialize
    otp_q = (
        db.query(OtpRequest)
        .filter(
            OtpRequest.email == otp_email,
            OtpRequest.purpose == purpose_val,
            OtpRequest.used_at.is_(None),
            OtpRequest.expires_at > now,
        )
        .order_by(OtpRequest.created_at.desc())
    )
    try:
        otp_obj = otp_q.with_for_update().first()
    except Exception:
        otp_obj = otp_q.first()

    if not otp_obj or not verify_otp(otp_code, otp_obj.otp_hash, purpose=purpose_val, email=otp_email):
        session_repo.record_login(db, email, "bad_otp", client_ip, user_agent)
        fail_count = _record_otp_failure(email, client_ip)
        obj_fail_count = _record_otp_obj_failure(otp_obj.id) if otp_obj else 0
        if otp_obj and obj_fail_count >= 5:
            otp_obj.used_at = now
        if fail_count >= 5 or obj_fail_count >= 5:
            db.commit()
            raise HTTPException(
                status_code=429,
                detail="Too many incorrect OTP attempts. Please wait 15 minutes and request a new OTP.",
                headers={"Retry-After": "900"},
            )
        db.commit()
        raise ValueError("Invalid or expired OTP")

    # Conditional atomic update prevents double consumption even across dialect quirks
    consumed_row = db.execute(
        _sql_text(
            "UPDATE otp_requests SET used_at = :now_ts "
            "WHERE id = :oid AND used_at IS NULL AND expires_at > :now_ts "
            "RETURNING id"
        ),
        {"now_ts": now, "oid": otp_obj.id},
    ).fetchone()
    if not consumed_row:
        db.rollback()
        raise ValueError("Invalid or already consumed OTP")

    _clear_otp_failure(email, client_ip)
    user = user_repo.get_by_email(db, email)
    if not user or not user.is_active:
        db.commit()
        raise ValueError("User inactive or not found")

    # Respect only explicit admin-set locks, never unauthenticated OTP brute-force DoS
    if getattr(user, "is_locked", False):
        db.commit()
        raise PermissionError("Account is locked by administrator. Please contact support.")

    # Strict OTP Purpose Allowlist (HIGH-01 Remediation)
    VALID_OTP_PURPOSES = {"login", "password_reset", "delete_verify", "password_change", "admin_create"}
    if purpose_val not in VALID_OTP_PURPOSES:
        db.commit()
        raise ValueError(f"Invalid or unauthorized OTP purpose: '{purpose_val}'")

    if purpose_val == "password_reset":
        reset_token = create_short_lived_token(str(user.id), "password_reset")
        db.commit()
        return {
            "requires_password_reset": True,
            "reset_token": reset_token,
            "role": user.role,
            "user": {"id": str(user.id), "name": user.name, "role": user.role},
        }

    if purpose_val in ("delete_verify", "password_change", "admin_create"):
        verification_token = create_short_lived_token(str(user.id), purpose_val)
        db.commit()
        return {
            "verified": True,
            "purpose": purpose_val,
            "verification_token": verification_token,
            "user": {"id": str(user.id), "name": user.name, "role": user.role},
        }

    # Strictly purpose == "login": duplicate login revokes prior sessions
    session_repo.revoke_all_user_sessions(db, user.id)

    if user.must_reset_password:
        reset_token = create_short_lived_token(str(user.id), "password_reset")
        db.commit()
        try:
            from backend.app.dependencies import invalidate_cached_user_sessions
            invalidate_cached_user_sessions(db, user.id)
        except Exception:
            pass
        return {
            "requires_password_reset": True,
            "reset_token": reset_token,
            "role": user.role,
            "user": {"id": str(user.id), "name": user.name, "role": user.role},
        }

    sid = uuid.uuid4()
    refresh_token = create_refresh_token(str(user.id), session_id=str(sid))
    token_hash = hash_token(refresh_token)
    device_label = _parse_device_label(user_agent or "")
    session = session_repo.create_session(db, user.id, token_hash, device_label, client_ip, session_id=sid)
    access_token = create_access_token(str(user.id), user.role, session_id=str(session.id))
    db.commit()
    try:
        from backend.app.dependencies import invalidate_cached_user_sessions
        invalidate_cached_user_sessions(db, user.id)
    except Exception:
        pass
    return {
        "requires_password_reset": False,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "role": user.role,
        "user": {
            "id": str(user.id),
            "name": user.name,
            "role": user.role,
            "email": user.email,
        },
    }


def reset_password(db: Session, reset_token: str, new_password: str) -> bool:
    try:
        payload = decode_token(reset_token)
        if payload.get("type") != "short" or payload.get("purpose") != "password_reset":
            raise ValueError("Invalid token")
        user_id = payload.get("sub")
        if not user_id:
            raise ValueError("Invalid token")
    except Exception:
        raise ValueError("Invalid or expired reset token")

    jti = payload.get("jti")
    token_identifier = jti or hash_token(reset_token)

    exp_claim = payload.get("exp")
    if exp_claim:
        now_ts = datetime.now(timezone.utc).timestamp()
        duration = max(60, int(exp_claim - now_ts))
    else:
        duration = 600

    # 1. Atomically reserve reset token across workers with unique ownership
    owner_id = _acquire_reset_token_reservation(token_identifier, duration)
    if not owner_id:
        raise ValueError("Reset token has already been used")

    # 2. Database update wrapped in atomic transaction with row locking and replay defense
    try:
        if not validate_password_policy(new_password):
            raise ValueError("Password must be 8–128 characters and not a common or weak password")

        uid_obj = uuid.UUID(user_id)

        user = db.query(User).filter(User.id == uid_obj).with_for_update().first()
        if not user:
            raise ValueError("User not found")

        if getattr(user, "is_locked", False):
            raise PermissionError("Account is temporarily locked. Please contact the administrator.")

        if not user.is_active or getattr(user, "deactivated_at", None) is not None:
            raise PermissionError("Account is inactive. Contact the administrator.")

        # Check DB-level consumption marker (guarantees resiliency against Redis finalization failure)
        consumed_in_db = db.query(OtpRequest).filter(
            OtpRequest.otp_hash == f"reset_token:{token_identifier}",
            OtpRequest.purpose == OtpPurposeEnum.password_reset,
            OtpRequest.used_at.isnot(None)
        ).first()
        if consumed_in_db:
            raise ValueError("Reset token has already been used")

        # Expiration safety check: verify worker still owns active reservation before committing
        if not _is_reservation_held_by(token_identifier, owner_id):
            raise ValueError("Password reset reservation expired or ownership lost; please retry")

        new_hash = hash_password(new_password)
        user_repo.update_user(db, user.id,
                              password_hash=new_hash,
                              must_reset_password=False)

        # Atomically record token consumption marker in PostgreSQL transaction
        db_marker = OtpRequest(
            email=user.email,
            otp_hash=f"reset_token:{token_identifier}",
            purpose=OtpPurposeEnum.password_reset,
            expires_at=datetime.fromtimestamp(exp_claim, tz=timezone.utc) if exp_claim else (datetime.now(timezone.utc) + timedelta(minutes=15)),
            used_at=datetime.now(timezone.utc)
        )
        db.add(db_marker)

        # Revoke all existing sessions for security
        session_repo.revoke_all_user_sessions(db, user.id)

        audit_service.log(db, "auth.password_reset", actor_user_id=user.id,
                          entity_type="user", entity_id=user.id)
        db.commit()
        try:
            from backend.app.dependencies import invalidate_cached_user_sessions
            invalidate_cached_user_sessions(db, user.id)
        except Exception:
            pass
    except Exception:
        db.rollback()
        # Atomic ownership-verified release: stale worker will never release another worker's reservation
        _release_reset_token_reservation(token_identifier, owner_id)
        raise

    # 3. Finalize consumption in shared store with atomic ownership check
    _finalize_reset_token_consumption(token_identifier, owner_id, duration)
    return True


def refresh_access_token(db: Session, refresh_token: str) -> Optional[dict]:
    """Rotate refresh token atomically with row lock & reuse detection."""
    import hmac as _hmac
    try:
        payload = decode_token(refresh_token)
        if payload.get("type") != "refresh":
            return None
        user_id = payload.get("sub")
        if not user_id:
            return None
    except Exception:
        return None

    try:
        uid_obj = uuid.UUID(user_id)
    except Exception:
        return None

    token_hash = hash_token(refresh_token)
    sid_claim = payload.get("sid")
    from backend.app.models.active_session import ActiveSession

    session = None
    if sid_claim:
        try:
            sid_obj = uuid.UUID(str(sid_claim))
            session = (
                db.query(ActiveSession)
                .filter(ActiveSession.id == sid_obj, ActiveSession.user_id == uid_obj)
                .with_for_update()
                .first()
            )
        except Exception:
            session = None
        if session is not None and (
            session.revoked_at is not None
            or not _hmac.compare_digest(session.refresh_token_hash or "", token_hash)
        ):
            logger.warning(
                f"Security event [refresh_token_reuse]: session_id={session.id}, "
                f"user_id={session.user_id}, event=token_reuse_detected"
            )
            session_repo.revoke_all_user_sessions(db, uid_obj)
            db.commit()
            try:
                from backend.app.dependencies import invalidate_cached_user_sessions
                invalidate_cached_user_sessions(db, uid_obj)
            except Exception:
                pass
            return None
    else:
        session = (
            db.query(ActiveSession)
            .filter(
                ActiveSession.refresh_token_hash == token_hash,
                ActiveSession.user_id == uid_obj,
            )
            .with_for_update()
            .first()
        )
        if not session or session.revoked_at is not None:
            if session:
                logger.warning(
                    f"Security event [revoked_token_reuse]: session_id={session.id}, "
                    f"user_id={session.user_id}, event=token_reuse_detected"
                )
                session_repo.revoke_all_user_sessions(db, uid_obj)
                db.commit()
                try:
                    from backend.app.dependencies import invalidate_cached_user_sessions
                    invalidate_cached_user_sessions(db, uid_obj)
                except Exception:
                    pass
            return None

    if not session or session.user_id != uid_obj or session.revoked_at is not None:
        return None

    user = user_repo.get_by_id(db, uid_obj)
    if not user or not user.is_active or getattr(user, "is_locked", False):
        return None

    # Rotate refresh token on every valid refresh
    new_refresh_token = create_refresh_token(str(user.id), session_id=str(session.id))
    session.refresh_token_hash = hash_token(new_refresh_token)
    session.last_active_at = datetime.now(timezone.utc)
    new_access_token = create_access_token(str(user.id), user.role, session_id=str(session.id))
    db.commit()
    return {
        "access_token": new_access_token,
        "refresh_token": new_refresh_token,
        "user_id": str(user.id),
        "role": user.role,
    }


def generate_temp_password(length: int = 16) -> str:
    from backend.app.core.security import generate_temp_password as _gen_temp_pw
    return _gen_temp_pw(max(12, length))


def _parse_device_label(user_agent: str) -> str:
    ua = user_agent.lower()
    if "mobile" in ua or "android" in ua:
        return "Mobile Device"
    elif "ipad" in ua or "tablet" in ua:
        return "Tablet"
    elif "chrome" in ua:
        return "Chrome Browser"
    elif "firefox" in ua:
        return "Firefox Browser"
    elif "safari" in ua:
        return "Safari Browser"
    return "Unknown Device"
