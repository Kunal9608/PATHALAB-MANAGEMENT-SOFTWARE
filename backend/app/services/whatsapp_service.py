"""
PathLab OS — WhatsApp Service Client
Manages communication between FastAPI backend and the internal Node.js WhatsApp microservice.
Enforces admin-only operations, token authentication, error handling, and timeout limits.
"""
import logging
import hashlib
import httpx
import base64
import threading
from typing import Optional, Dict, Any
from backend.app.config import settings

logger = logging.getLogger("akriti.whatsapp.service")


class WhatsAppServiceClient:
    def __init__(self):
        self.service_url = settings.WHATSAPP_SERVICE_URL.rstrip("/")
        self.service_token = settings.WHATSAPP_SERVICE_TOKEN
        self.timeout = float(settings.WHATSAPP_MESSAGE_TIMEOUT_SECONDS)
        self._effective_url: Optional[str] = None
        self._client_lock = threading.Lock()
        self._http_client: Optional[httpx.Client] = None

    def _get_client(self) -> httpx.Client:
        if self._http_client is None or self._http_client.is_closed:
            with self._client_lock:
                if self._http_client is None or self._http_client.is_closed:
                    self._http_client = httpx.Client(
                        timeout=httpx.Timeout(max(self.timeout * 2, 15.0), connect=2.0),
                        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
                    )
        return self._http_client

    def close(self) -> None:
        with self._client_lock:
            if self._http_client is not None and not self._http_client.is_closed:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None

    def _get_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.service_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "PathLabOS-FastAPI-Client/1.0"
        }

    def _candidate_urls(self) -> list:
        from urllib.parse import urlparse
        parsed = urlparse(self.service_url or "")
        is_local = (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1", "whatsapp")
        # Never broadcast IPC Bearer secret / PHI to fallback hosts in production or for non-local URLs
        if settings.is_production or (self.service_url and not is_local):
            return [self.service_url]
        urls = []
        if self._effective_url:
            urls.append(self._effective_url)
        if self.service_url and self.service_url not in urls:
            urls.append(self.service_url)
        port = settings.WHATSAPP_SERVICE_PORT
        local_only = [f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://whatsapp:{port}"]
        for candidate in local_only:
            if candidate not in urls:
                urls.append(candidate)
        return urls

    def get_status(self) -> Dict[str, Any]:
        """Fetch current connection status of the WhatsApp client."""
        if not settings.WHATSAPP_ENABLED:
            return {
                "enabled": False,
                "connected": False,
                "status": "disabled",
                "message": "WhatsApp service is disabled in configuration"
            }

        last_error = None
        client = self._get_client()
        for candidate in self._candidate_urls():
            try:
                resp = client.get(f"{candidate}/status", headers=self._get_headers(), timeout=httpx.Timeout(4.0, connect=2.0))
                if resp.status_code == 200:
                    self._effective_url = candidate
                    data = resp.json().get("data", {})
                    user_data = data.get("user") or {}
                    phone_val = user_data.get("phone") or (user_data.get("id", "").split(":")[0] if isinstance(user_data, dict) else "")
                    return {
                        "enabled": True,
                        "service_online": True,
                        "connected": data.get("connected", False),
                        "status": data.get("status", "disconnected"),
                        "user": user_data,
                        "phone": phone_val,
                        "name": user_data.get("name", "PATHLAB WhatsApp") if isinstance(user_data, dict) else "PATHLAB WhatsApp",
                        "connected_at": data.get("lastConnectedAt"),
                        "lastConnectedAt": data.get("lastConnectedAt"),
                        "lastDisconnectedAt": data.get("lastDisconnectedAt"),
                        "lastError": data.get("lastError"),
                        "hasSavedSession": data.get("hasSavedSession", False)
                    }
                else:
                    last_error = f"Service responded with status {resp.status_code}"
            except Exception as e:
                last_error = str(e)
                continue

        logger.error(f"WhatsApp service offline or unreachable on all candidates: {last_error}")
        return {
            "enabled": True,
            "service_online": False,
            "connected": False,
            "status": "service_offline",
            "message": "WhatsApp microservice is offline or unreachable"
        }

    def connect(self, force: bool = False) -> Dict[str, Any]:
        """Trigger connection initialization to generate a QR code."""
        if not settings.WHATSAPP_ENABLED:
            return {"success": False, "error": "WhatsApp integration is disabled in configuration"}

        last_err = None
        client = self._get_client()
        for candidate in self._candidate_urls():
            try:
                resp = client.post(
                    f"{candidate}/connect",
                    json={"force": force},
                    headers=self._get_headers(),
                    timeout=httpx.Timeout(12.0, connect=2.0),
                )
                if resp.status_code == 200:
                    self._effective_url = candidate
                    return resp.json()
                last_err = f"Service responded with status {resp.status_code}"
            except httpx.ReadTimeout:
                self._effective_url = candidate
                return {"success": True, "status": "connecting", "message": "Connection initialization in progress"}
            except Exception as e:
                last_err = str(e)
                continue

        return {"success": False, "error": f"Failed to connect: {last_err or 'WhatsApp service unreachable'}"}

    def get_qr(self) -> Dict[str, Any]:
        """Retrieve the current QR code data URL."""
        if not settings.WHATSAPP_ENABLED:
            return {"success": False, "error": "WhatsApp integration is disabled"}

        client = self._get_client()
        for candidate in self._candidate_urls():
            try:
                resp = client.get(f"{candidate}/qr", headers=self._get_headers(), timeout=httpx.Timeout(5.0, connect=2.0))
                if resp.status_code == 200:
                    self._effective_url = candidate
                    return resp.json().get("data", {})
            except Exception:
                continue

        return {"success": False, "error": "WhatsApp microservice is offline"}

    def disconnect(self) -> Dict[str, Any]:
        """Log out and clear the active WhatsApp session."""
        client = self._get_client()
        for candidate in self._candidate_urls():
            try:
                resp = client.post(f"{candidate}/disconnect", headers=self._get_headers(), timeout=httpx.Timeout(10.0, connect=2.0))
                if resp.status_code == 200:
                    self._effective_url = candidate
                    return resp.json()
            except Exception:
                continue

        return {"success": False, "error": "WhatsApp service unreachable"}

    def send_text(self, to: str, text: str, idempotency_key: Optional[str] = None) -> bool:
        """Send a standard text message."""
        if not settings.WHATSAPP_ENABLED:
            logger.info("WhatsApp disabled — skipping text send")
            return False

        payload = {
            "to": to,
            "text": text,
            "idempotencyKey": idempotency_key
        }

        last_err = None
        client = self._get_client()
        for candidate in self._candidate_urls():
            try:
                resp = client.post(
                    f"{candidate}/messages/send",
                    json=payload,
                    headers=self._get_headers(),
                    timeout=httpx.Timeout(self.timeout, connect=2.0),
                )
                if resp.status_code == 200 and resp.json().get("success"):
                    self._effective_url = candidate
                    print(f"  [WHATSAPP OK] Text sent to {to} via {candidate}")
                    logger.info(f"WhatsApp text message sent successfully to {to}")
                    return True
                else:
                    last_err = f"{resp.status_code} - {resp.text}"
                    print(f"  [WHATSAPP ERROR] Text send failed on {candidate}: {last_err}")
                    logger.error(f"WhatsApp send failed on {candidate}: {last_err}")
                    if 400 <= resp.status_code < 500:
                        return False
            except Exception as e:
                last_err = str(e)
                continue

        if last_err:
            logger.error(f"WhatsApp text send failed on all candidates for {to}: {last_err}")
        return False

    def send_document(
        self,
        to: str,
        document_bytes: bytes,
        file_name: str,
        caption: str = "",
        mimetype: str = "application/pdf",
        idempotency_key: Optional[str] = None
    ) -> bool:
        """Send a document (e.g. PDF Report) with optional caption."""
        if not settings.WHATSAPP_ENABLED:
            logger.info("WhatsApp disabled — skipping document send")
            return False

        b64_doc = base64.b64encode(document_bytes).decode("utf-8")
        payload = {
            "to": to,
            "type": "document",
            "document": b64_doc,
            "fileName": file_name,
            "caption": caption,
            "mimetype": mimetype,
            "idempotencyKey": idempotency_key
        }

        last_err = None
        client = self._get_client()
        for candidate in self._candidate_urls():
            try:
                resp = client.post(
                    f"{candidate}/messages/send",
                    json=payload,
                    headers=self._get_headers(),
                    timeout=httpx.Timeout(self.timeout * 2, connect=2.0),
                )
                if resp.status_code == 200 and resp.json().get("success"):
                    self._effective_url = candidate
                    print(f"  [WHATSAPP OK] Document sent to {to}: {file_name} via {candidate}")
                    logger.info(f"WhatsApp document sent successfully to {to}: {file_name}")
                    return True
                else:
                    last_err = f"{resp.status_code} - {resp.text}"
                    print(f"  [WHATSAPP ERROR] Document send failed on {candidate}: {last_err}")
                    logger.error(f"WhatsApp document send failed on {candidate}: {last_err}")
                    if 400 <= resp.status_code < 500:
                        return False
            except Exception as e:
                last_err = str(e)
                continue

        if last_err:
            logger.error(f"WhatsApp document send failed on all candidates for {to}: {last_err}")
        return False

    def send_otp(self, mobile: str, otp_code: str, name: Optional[str] = None) -> bool:
        """Deliver a 6-digit OTP to patient's mobile number via WhatsApp."""
        clean_mobile = "".join(filter(str.isdigit, str(mobile)))
        from backend.app.core.lab_settings import get_effective_lab_settings
        lab_name = get_effective_lab_settings().get("lab_name") or settings.LAB_NAME or "PATHLAB"
        greeting = f"Hello *{name}*," if name else "Hello,"
        message = (
            f"🏥 *{lab_name}*\n"
            f"_Security Verification Code_\n"
            f"──────────────────────\n\n"
            f"{greeting}\n"
            f"Your One-Time Password (OTP) is: `{otp_code}`\n\n"
            f"⏳ Valid for *5 minutes*. Never share this code with anyone.\n\n"
            f"_{lab_name}_"
        )
        return self.send_text(clean_mobile, message, idempotency_key=f"otp:{clean_mobile}:{otp_code}")

    def send_report(
        self,
        mobile: str,
        patient_name: str,
        patient_code: str,
        pdf_bytes: Optional[bytes] = None,
        file_name: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> bool:
        """Deliver diagnostic report via WhatsApp to patient's mobile number."""
        clean_mobile = "".join(filter(str.isdigit, str(mobile)))
        if not clean_mobile:
            logger.warning("No valid mobile number for WhatsApp report delivery")
            return False

        from backend.app.core.lab_settings import get_effective_lab_settings
        lab_name = get_effective_lab_settings().get("lab_name") or settings.LAB_NAME or "PATHLAB"
        caption = (
            f"🏥 *{lab_name}*\n"
            f"_Official Digital Pathology Report_\n"
            f"──────────────────────\n\n"
            f"Dear *{patient_name}*,\n"
            f"Please find your verified diagnostic lab report attached.\n\n"
            f"• Patient ID: `{patient_code}`\n"
            f"• Patient Name: *{patient_name}*\n\n"
            f"🩺 _Kindly consult your physician for clinical interpretation._\n"
            f"_Thank you for choosing {lab_name}!_"
        )

        fname = file_name or f"Report_{patient_code}.pdf"

        if pdf_bytes:
            content_digest = hashlib.sha256(pdf_bytes).hexdigest()[:12]
            return self.send_document(
                to=clean_mobile,
                document_bytes=pdf_bytes,
                file_name=fname,
                caption=caption,
                mimetype="application/pdf",
                idempotency_key=idempotency_key or f"report:{patient_code}:{content_digest}:{clean_mobile}"
            )
        else:
            # Fallback text notification if no direct bytes
            return self.send_text(
                to=clean_mobile,
                text=caption,
                idempotency_key=idempotency_key or f"report_text:{patient_code}:{clean_mobile}"
            )


whatsapp_service = WhatsAppServiceClient()
