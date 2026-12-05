"""
Cashfree Payment Gateway Client (Orders, Order Payments, Terminate Order, Refunds, Webhook HMAC).
Official API Version: 2025-01-01
Zero secrets in logs or exceptions; strict timeouts and safe retry behavior.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import random
import threading
import time
import weakref
from typing import Any, Dict, List, Optional

import httpx
from starlette.concurrency import run_in_threadpool

from backend.app.config import settings

logger = logging.getLogger("akriti.cashfree")

_HTTP_CLIENT: Optional[httpx.Client] = None
_HTTP_CLIENT_LOCK = threading.Lock()
_ASYNC_CLIENTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient]" = weakref.WeakKeyDictionary()
_ASYNC_SEMS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = weakref.WeakKeyDictionary()
_ASYNC_LOCK = threading.Lock()
_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0)


def _get_http_client() -> httpx.Client:
    """Thread-safe shared persistent HTTP pool to eliminate per-request TLS handshake overhead."""
    global _HTTP_CLIENT
    client = _HTTP_CLIENT
    if client is None or client.is_closed:
        with _HTTP_CLIENT_LOCK:
            client = _HTTP_CLIENT
            if client is None or client.is_closed:
                client = httpx.Client(
                    timeout=_HTTP_TIMEOUT,
                    limits=httpx.Limits(
                        max_keepalive_connections=128,
                        max_connections=512,
                        keepalive_expiry=30.0,
                    ),
                )
                _HTTP_CLIENT = client
    return client


def _get_async_http_client() -> tuple[httpx.AsyncClient, asyncio.Semaphore]:
    """Per-event-loop shared persistent AsyncClient + bulkhead semaphore for 1,000+ TPS non-blocking I/O."""
    loop = asyncio.get_running_loop()
    client = _ASYNC_CLIENTS.get(loop)
    sem = _ASYNC_SEMS.get(loop)
    if client is None or client.is_closed or sem is None:
        with _ASYNC_LOCK:
            client = _ASYNC_CLIENTS.get(loop)
            sem = _ASYNC_SEMS.get(loop)
            if client is None or client.is_closed:
                max_inflight = max(32, int(getattr(settings, "CASHFREE_MAX_INFLIGHT", 512) or 512))
                client = httpx.AsyncClient(
                    timeout=_HTTP_TIMEOUT,
                    limits=httpx.Limits(
                        max_keepalive_connections=min(256, max_inflight),
                        max_connections=max(max_inflight * 2, 1024),
                        keepalive_expiry=30.0,
                    ),
                )
                _ASYNC_CLIENTS[loop] = client
            if sem is None:
                sem = asyncio.Semaphore(max(32, int(getattr(settings, "CASHFREE_MAX_INFLIGHT", 512) or 512)))
                _ASYNC_SEMS[loop] = sem
    return client, sem


async def aclose_http_clients() -> None:
    """Cleanly close persistent sync/async HTTP connection pools on shutdown."""
    global _HTTP_CLIENT
    for loop, client in list(_ASYNC_CLIENTS.items()):
        try:
            if client and not client.is_closed:
                await client.aclose()
        except Exception:
            pass
        _ASYNC_CLIENTS.pop(loop, None)
        _ASYNC_SEMS.pop(loop, None)
    if _HTTP_CLIENT and not _HTTP_CLIENT.is_closed:
        try:
            _HTTP_CLIENT.close()
        except Exception:
            pass
        _HTTP_CLIENT = None


class CashfreeGatewayError(Exception):
    """Normalized Cashfree gateway error (never includes credentials)."""

    def __init__(self, message: str, status_code: int = 502, code: str = "GATEWAY_ERROR", retryable: bool = False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.retryable = retryable


def _build_headers(idempotency_key: Optional[str] = None) -> Dict[str, str]:
    settings.require_cashfree_config()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "x-client-id": settings.CASHFREE_CLIENT_ID.strip(),
        "x-client-secret": settings.CASHFREE_CLIENT_SECRET.strip(),
        "x-api-version": settings.CASHFREE_API_VERSION.strip() or "2025-01-01",
    }
    if idempotency_key:
        headers["x-idempotency-key"] = idempotency_key
    return headers


def _request_gateway(
    method: str,
    path: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    max_attempts: int = 2,
) -> Any:
    url = f"{settings.cashfree_base_url}{path}"
    headers = _build_headers(idempotency_key=idempotency_key)
    can_retry = method.upper() == "GET" or bool(idempotency_key)

    last_exc: Optional[Exception] = None
    attempts = max_attempts if can_retry else 1
    client = _get_http_client()
    for attempt in range(1, attempts + 1):
        try:
            resp = client.request(method, url, headers=headers, json=json_body, timeout=_HTTP_TIMEOUT)
            if resp.status_code in (200, 201):
                return resp.json()
            if (resp.status_code >= 500 or resp.status_code == 429) and attempt < attempts:
                jitter = random.uniform(0.05, 0.25)
                time.sleep(0.25 * attempt + jitter)
                continue
            try:
                err_data = resp.json()
                err_msg = err_data.get("message") or err_data.get("error") or f"Cashfree HTTP {resp.status_code}"
                err_code = err_data.get("code") or f"CASHFREE_HTTP_{resp.status_code}"
            except Exception:
                err_msg = f"Cashfree HTTP {resp.status_code}"
                err_code = f"CASHFREE_HTTP_{resp.status_code}"
            if resp.status_code == 429:
                mapped_status = 429
            elif resp.status_code >= 500:
                mapped_status = 502
            else:
                mapped_status = 400
            raise CashfreeGatewayError(
                err_msg,
                status_code=mapped_status,
                code=err_code,
                retryable=resp.status_code >= 500 or resp.status_code == 429,
            )
        except CashfreeGatewayError:
            raise
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if attempt < attempts:
                time.sleep(0.25 * attempt + random.uniform(0.05, 0.2))
                continue
            raise CashfreeGatewayError(
                "Payment gateway temporarily unreachable or timed out",
                status_code=504 if isinstance(exc, httpx.TimeoutException) else 503,
                code="GATEWAY_TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "GATEWAY_UNAVAILABLE",
                retryable=True,
            ) from exc

    raise CashfreeGatewayError(f"Payment gateway request failed: {last_exc}", status_code=503, retryable=True)


def create_order(
    *,
    order_id: str,
    amount: float,
    currency: str,
    customer_id: str,
    customer_phone: str,
    return_url: Optional[str] = None,
    notify_url: Optional[str] = None,
    expiry_iso: Optional[str] = None,
    idempotency_key: str,
) -> Dict[str, Any]:
    """Create a Cashfree order with minimal non-medical customer metadata."""
    payload: Dict[str, Any] = {
        "order_id": order_id,
        "order_amount": round(float(amount), 2),
        "order_currency": currency,
        "customer_details": {
            "customer_id": customer_id,
            "customer_phone": customer_phone,
        },
        "order_note": "PathLab Diagnostic Registration Payment",
    }
    if expiry_iso:
        payload["order_expiry_time"] = expiry_iso

    order_meta: Dict[str, Any] = {}
    if return_url:
        order_meta["return_url"] = return_url
    if notify_url:
        order_meta["notify_url"] = notify_url
    if order_meta:
        payload["order_meta"] = order_meta

    try:
        return _request_gateway("POST", "/orders", json_body=payload, idempotency_key=idempotency_key, max_attempts=2)
    except CashfreeGatewayError as exc:
        if exc.retryable:
            # Post-timeout reconciliation: check if Cashfree actually created the order before failing
            try:
                existing = get_order(order_id)
                if existing and existing.get("payment_session_id"):
                    logger.info("Recovered Cashfree order %s after post-timeout reconciliation", order_id)
                    return existing
            except Exception:
                pass
        raise


def get_order(order_id: str) -> Dict[str, Any]:
    return _request_gateway("GET", f"/orders/{order_id}", max_attempts=2)


def get_order_payments(order_id: str) -> List[Dict[str, Any]]:
    data = _request_gateway("GET", f"/orders/{order_id}/payments", max_attempts=2)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("payments"), list):
        return data["payments"]
    return []


def terminate_order(order_id: str, *, idempotency_key: str) -> Dict[str, Any]:
    return _request_gateway(
        "PATCH",
        f"/orders/{order_id}",
        json_body={"order_status": "TERMINATED"},
        idempotency_key=idempotency_key,
        max_attempts=2,
    )


def create_refund(
    *,
    order_id: str,
    refund_id: str,
    refund_amount: float,
    refund_note: str,
    idempotency_key: str,
) -> Dict[str, Any]:
    return _request_gateway(
        "POST",
        f"/orders/{order_id}/refunds",
        json_body={
            "refund_id": refund_id,
            "refund_amount": round(float(refund_amount), 2),
            "refund_note": refund_note[:250],
        },
        idempotency_key=idempotency_key,
        max_attempts=2,
    )


def get_refunds(order_id: str) -> List[Dict[str, Any]]:
    data = _request_gateway("GET", f"/orders/{order_id}/refunds", max_attempts=2)
    return data if isinstance(data, list) else []


def create_payment_link(
    *,
    link_id: str,
    link_amount: float,
    currency: str = "INR",
    customer_name: str,
    customer_email: str,
    customer_phone: str,
    link_purpose: str,
    expiry_iso: Optional[str] = None,
    return_url: Optional[str] = None,
    notify_url: Optional[str] = None,
    idempotency_key: str,
) -> Dict[str, Any]:
    """Create a hosted Cashfree Payment Link with a fixed amount."""
    payload: Dict[str, Any] = {
        "link_id": link_id,
        "link_amount": round(float(link_amount), 2),
        "link_currency": currency,
        "link_purpose": (link_purpose or "Corporate Diagnostic Invoice Payment")[:500],
        "link_partial_payments": False,
        "customer_details": {
            "customer_name": (customer_name or "Corporate Client")[:100],
            "customer_email": customer_email[:250],
            "customer_phone": customer_phone[:15],
        },
        "link_notify": {
            "send_sms": False,
            "send_email": False,
        },
    }
    if expiry_iso:
        payload["link_expiry_time"] = expiry_iso

    link_meta: Dict[str, Any] = {}
    if return_url:
        link_meta["return_url"] = return_url
    if notify_url:
        link_meta["notify_url"] = notify_url
    if link_meta:
        payload["link_meta"] = link_meta

    try:
        return _request_gateway("POST", "/links", json_body=payload, idempotency_key=idempotency_key, max_attempts=2)
    except CashfreeGatewayError as exc:
        if exc.retryable:
            try:
                existing = get_payment_link(link_id)
                if existing and existing.get("link_url"):
                    logger.info("Recovered Cashfree payment link %s after timeout", link_id)
                    return existing
            except Exception:
                pass
        raise


def get_payment_link(link_id: str) -> Dict[str, Any]:
    return _request_gateway("GET", f"/links/{link_id}", max_attempts=2)


def get_payment_link_orders(link_id: str) -> List[Dict[str, Any]]:
    data = _request_gateway("GET", f"/links/{link_id}/orders", max_attempts=2)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        return data["orders"]
    return []


def cancel_payment_link(link_id: str, *, idempotency_key: str) -> Dict[str, Any]:
    return _request_gateway(
        "POST",
        f"/links/{link_id}/cancel",
        json_body={},
        idempotency_key=idempotency_key,
        max_attempts=2,
    )


def verify_webhook_signature(
    timestamp: str,
    raw_body: bytes,
    received_signature: str,
    secret: Optional[str] = None,
    *,
    max_age_seconds: int = 300,
) -> bool:
    """
    Verify Cashfree webhook signature and timestamp freshness window (<= 300s):
    signatureData = timestamp + rawBody
    expected = Base64(HMAC-SHA256(client_secret, signatureData))
    """
    sec = (secret if secret is not None else settings.CASHFREE_CLIENT_SECRET or "").strip()
    ts_clean = (timestamp or "").strip()
    sig_clean = (received_signature or "").strip()
    if not sec or not ts_clean or not sig_clean or raw_body is None:
        return False
    if len(ts_clean) > 40 or len(sig_clean) > 256 or len(raw_body) > 1048576:
        return False
    if max_age_seconds > 0:
        try:
            if ts_clean.isdigit():
                val = int(ts_clean)
                ts_sec = val / 1000.0 if val > 10**11 else float(val)
            else:
                from datetime import datetime, timezone
                dt = datetime.fromisoformat(ts_clean.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                ts_sec = dt.timestamp()
            if abs(time.time() - ts_sec) > max_age_seconds:
                return False
        except Exception:
            return False
    try:
        raw_text = raw_body.decode("utf-8")
    except UnicodeDecodeError:
        return False
    signature_data = f"{ts_clean}{raw_text}".encode("utf-8")
    digest = hmac.new(sec.encode("utf-8"), signature_data, hashlib.sha256).digest()
    expected_b64 = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected_b64, sig_clean)
  

def _map_gateway_http_error(resp: httpx.Response) -> CashfreeGatewayError:
    try:
        err_data = resp.json()
        err_msg = err_data.get("message") or err_data.get("error") or f"Cashfree HTTP {resp.status_code}"
        err_code = err_data.get("code") or f"CASHFREE_HTTP_{resp.status_code}"
    except Exception:
        err_msg = f"Cashfree HTTP {resp.status_code}"
        err_code = f"CASHFREE_HTTP_{resp.status_code}"
    if resp.status_code == 429:
        mapped_status = 429
    elif resp.status_code >= 500:
        mapped_status = 502
    else:
        mapped_status = 400
    return CashfreeGatewayError(
        err_msg,
        status_code=mapped_status,
        code=err_code,
        retryable=resp.status_code >= 500 or resp.status_code == 429,
    )


async def _arequest_gateway(
    method: str,
    path: str,
    *,
    json_body: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
    max_attempts: int = 2,
) -> Any:
    url = f"{settings.cashfree_base_url}{path}"
    headers = _build_headers(idempotency_key=idempotency_key)
    can_retry = method.upper() == "GET" or bool(idempotency_key)
    attempts = max_attempts if can_retry else 1
    client, sem = _get_async_http_client()
    last_exc: Optional[Exception] = None

    for attempt in range(1, attempts + 1):
        try:
            async with sem:
                resp = await client.request(method, url, headers=headers, json=json_body, timeout=_HTTP_TIMEOUT)
            if resp.status_code in (200, 201):
                return resp.json()
            if (resp.status_code >= 500 or resp.status_code == 429) and attempt < attempts:
                await asyncio.sleep(0.25 * attempt + random.uniform(0.05, 0.25))
                continue
            raise _map_gateway_http_error(resp)
        except CashfreeGatewayError:
            raise
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_exc = exc
            if attempt < attempts:
                await asyncio.sleep(0.25 * attempt + random.uniform(0.05, 0.2))
                continue
            raise CashfreeGatewayError(
                "Payment gateway temporarily unreachable or timed out",
                status_code=504 if isinstance(exc, httpx.TimeoutException) else 503,
                code="GATEWAY_TIMEOUT" if isinstance(exc, httpx.TimeoutException) else "GATEWAY_UNAVAILABLE",
                retryable=True,
            ) from exc

    raise CashfreeGatewayError(f"Payment gateway request failed: {last_exc}", status_code=503, retryable=True)


_ORIG_CREATE_ORDER = create_order
_ORIG_GET_ORDER = get_order
_ORIG_GET_ORDER_PAYMENTS = get_order_payments
_ORIG_TERMINATE_ORDER = terminate_order
_ORIG_CREATE_REFUND = create_refund
_ORIG_GET_REFUNDS = get_refunds
_ORIG_CREATE_PAYMENT_LINK = create_payment_link
_ORIG_GET_PAYMENT_LINK = get_payment_link
_ORIG_GET_PAYMENT_LINK_ORDERS = get_payment_link_orders
_ORIG_CANCEL_PAYMENT_LINK = cancel_payment_link


async def acreate_order(
    *,
    order_id: str,
    amount: float,
    currency: str,
    customer_id: str,
    customer_phone: str,
    return_url: Optional[str] = None,
    notify_url: Optional[str] = None,
    expiry_iso: Optional[str] = None,
    idempotency_key: str,
) -> Dict[str, Any]:
    if create_order is not _ORIG_CREATE_ORDER:
        return await run_in_threadpool(
            create_order,
            order_id=order_id,
            amount=amount,
            currency=currency,
            customer_id=customer_id,
            customer_phone=customer_phone,
            return_url=return_url,
            notify_url=notify_url,
            expiry_iso=expiry_iso,
            idempotency_key=idempotency_key,
        )
    payload: Dict[str, Any] = {
        "order_id": order_id,
        "order_amount": round(float(amount), 2),
        "order_currency": currency,
        "customer_details": {
            "customer_id": customer_id,
            "customer_phone": customer_phone,
        },
        "order_note": "PathLab Diagnostic Registration Payment",
    }
    if expiry_iso:
        payload["order_expiry_time"] = expiry_iso
    order_meta: Dict[str, Any] = {}
    if return_url:
        order_meta["return_url"] = return_url
    if notify_url:
        order_meta["notify_url"] = notify_url
    if order_meta:
        payload["order_meta"] = order_meta
    try:
        return await _arequest_gateway("POST", "/orders", json_body=payload, idempotency_key=idempotency_key, max_attempts=2)
    except CashfreeGatewayError as exc:
        if exc.retryable:
            try:
                existing = await aget_order(order_id)
                if existing and existing.get("payment_session_id"):
                    logger.info("Recovered Cashfree order %s after post-timeout reconciliation", order_id)
                    return existing
            except Exception:
                pass
        raise


async def aget_order(order_id: str) -> Dict[str, Any]:
    if get_order is not _ORIG_GET_ORDER:
        return await run_in_threadpool(get_order, order_id)
    return await _arequest_gateway("GET", f"/orders/{order_id}", max_attempts=2)


async def aget_order_payments(order_id: str) -> List[Dict[str, Any]]:
    if get_order_payments is not _ORIG_GET_ORDER_PAYMENTS:
        return await run_in_threadpool(get_order_payments, order_id)
    data = await _arequest_gateway("GET", f"/orders/{order_id}/payments", max_attempts=2)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("payments"), list):
        return data["payments"]
    return []


async def aterminate_order(order_id: str, *, idempotency_key: str) -> Dict[str, Any]:
    if terminate_order is not _ORIG_TERMINATE_ORDER:
        return await run_in_threadpool(terminate_order, order_id, idempotency_key=idempotency_key)
    return await _arequest_gateway(
        "PATCH",
        f"/orders/{order_id}",
        json_body={"order_status": "TERMINATED"},
        idempotency_key=idempotency_key,
        max_attempts=2,
    )


async def acreate_refund(
    *,
    order_id: str,
    refund_id: str,
    refund_amount: float,
    refund_note: str,
    idempotency_key: str,
) -> Dict[str, Any]:
    if create_refund is not _ORIG_CREATE_REFUND:
        return await run_in_threadpool(
            create_refund,
            order_id=order_id,
            refund_id=refund_id,
            refund_amount=refund_amount,
            refund_note=refund_note,
            idempotency_key=idempotency_key,
        )
    return await _arequest_gateway(
        "POST",
        f"/orders/{order_id}/refunds",
        json_body={
            "refund_id": refund_id,
            "refund_amount": round(float(refund_amount), 2),
            "refund_note": refund_note[:250],
        },
        idempotency_key=idempotency_key,
        max_attempts=2,
    )


async def aget_refunds(order_id: str) -> List[Dict[str, Any]]:
    if get_refunds is not _ORIG_GET_REFUNDS:
        return await run_in_threadpool(get_refunds, order_id)
    data = await _arequest_gateway("GET", f"/orders/{order_id}/refunds", max_attempts=2)
    return data if isinstance(data, list) else []


async def acreate_payment_link(
    *,
    link_id: str,
    link_amount: float,
    currency: str = "INR",
    customer_name: str,
    customer_email: str,
    customer_phone: str,
    link_purpose: str,
    expiry_iso: Optional[str] = None,
    return_url: Optional[str] = None,
    notify_url: Optional[str] = None,
    idempotency_key: str,
) -> Dict[str, Any]:
    if create_payment_link is not _ORIG_CREATE_PAYMENT_LINK:
        return await run_in_threadpool(
            create_payment_link,
            link_id=link_id,
            link_amount=link_amount,
            currency=currency,
            customer_name=customer_name,
            customer_email=customer_email,
            customer_phone=customer_phone,
            link_purpose=link_purpose,
            expiry_iso=expiry_iso,
            return_url=return_url,
            notify_url=notify_url,
            idempotency_key=idempotency_key,
        )
    payload: Dict[str, Any] = {
        "link_id": link_id,
        "link_amount": round(float(link_amount), 2),
        "link_currency": currency,
        "link_purpose": (link_purpose or "Corporate Diagnostic Invoice Payment")[:500],
        "link_partial_payments": False,
        "customer_details": {
            "customer_name": (customer_name or "Corporate Client")[:100],
            "customer_email": customer_email[:250],
            "customer_phone": customer_phone[:15],
        },
        "link_notify": {"send_sms": False, "send_email": False},
    }
    if expiry_iso:
        payload["link_expiry_time"] = expiry_iso
    link_meta: Dict[str, Any] = {}
    if return_url:
        link_meta["return_url"] = return_url
    if notify_url:
        link_meta["notify_url"] = notify_url
    if link_meta:
        payload["link_meta"] = link_meta
    try:
        return await _arequest_gateway("POST", "/links", json_body=payload, idempotency_key=idempotency_key, max_attempts=2)
    except CashfreeGatewayError as exc:
        if exc.retryable:
            try:
                existing = await aget_payment_link(link_id)
                if existing and existing.get("link_url"):
                    logger.info("Recovered Cashfree payment link %s after timeout", link_id)
                    return existing
            except Exception:
                pass
        raise


async def aget_payment_link(link_id: str) -> Dict[str, Any]:
    if get_payment_link is not _ORIG_GET_PAYMENT_LINK:
        return await run_in_threadpool(get_payment_link, link_id)
    return await _arequest_gateway("GET", f"/links/{link_id}", max_attempts=2)


async def aget_payment_link_orders(link_id: str) -> List[Dict[str, Any]]:
    if get_payment_link_orders is not _ORIG_GET_PAYMENT_LINK_ORDERS:
        return await run_in_threadpool(get_payment_link_orders, link_id)
    data = await _arequest_gateway("GET", f"/links/{link_id}/orders", max_attempts=2)
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("orders"), list):
        return data["orders"]
    return []


async def acancel_payment_link(link_id: str, *, idempotency_key: str) -> Dict[str, Any]:
    if cancel_payment_link is not _ORIG_CANCEL_PAYMENT_LINK:
        return await run_in_threadpool(cancel_payment_link, link_id, idempotency_key=idempotency_key)
    return await _arequest_gateway(
        "POST",
        f"/links/{link_id}/cancel",
        json_body={},
        idempotency_key=idempotency_key,
        max_attempts=2,
    )
