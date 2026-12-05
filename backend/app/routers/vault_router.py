import json
import logging
import uuid
from typing import Optional, List
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, UploadFile, File, Form, Response, status
from sqlalchemy.orm import Session

from backend.app.core.db import get_db
from backend.app.core.limiter import limiter, require_prod_limiter_ready
from backend.app.dependencies import require_admin
from backend.app.models.user import User
from backend.app.schemas.vault import VaultNoteCreate, VaultItemUpdate, VaultItemResponse
from backend.app.services import vault_service, audit_service

logger = logging.getLogger(__name__)

from pydantic import BaseModel, Field

router = APIRouter(prefix="/admin/vault", tags=["Admin Important Documents Vault"])


def _extract_request_session_id(request: Request) -> str:
    """Extract caller's active JWT session ID (`sid`) to bind vault step-up unlock tokens."""
    from backend.app.core.security import decode_token
    auth_hdr = request.headers.get("Authorization") or ""
    raw_tok = ""
    if auth_hdr.lower().startswith("bearer "):
        raw_tok = auth_hdr[7:].strip()
    if not raw_tok:
        raw_tok = request.cookies.get("access_token") or ""
    if not raw_tok:
        return ""
    try:
        claims = decode_token(raw_tok)
        if claims.get("type") == "access" and claims.get("sid"):
            return str(claims["sid"])
    except Exception:
        pass
    return ""


def require_vault_unlock(
    request: Request,
    x_vault_unlock_token: Optional[str] = Header(default=None, alias="X-Vault-Unlock-Token"),
    current_user: User = Depends(require_admin),
) -> User:
    """Enforce server-verified step-up vault unlock token bound to user and active session."""
    from backend.app.core.security import decode_token
    if not x_vault_unlock_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Vault is locked. Please unlock with your password.",
        )
    try:
        claims = decode_token(x_vault_unlock_token.strip())
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Vault unlock session expired. Please re-enter your password.",
        )
    if (
        claims.get("type") != "short"
        or claims.get("purpose") != "vault_unlock"
        or str(claims.get("sub") or "") != str(current_user.id)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid vault unlock token. Please re-enter your password.",
        )
    expected_sid = str(claims.get("sid") or "")
    current_sid = _extract_request_session_id(request)
    if expected_sid and current_sid and expected_sid != current_sid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Vault unlock token does not match current session.",
        )
    return current_user


class VaultUnlockVerifySchema(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)


@router.post("/verify-unlock")
@limiter.limit("10/minute")
def verify_vault_unlock(
    payload: VaultUnlockVerifySchema,
    request: Request,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Verify the administrator's account password and mint a 15-minute session-bound
    step-up unlock token (`vault_unlock`) required for all Vault read/write endpoints.
    """
    require_prod_limiter_ready()
    from backend.app.core.security import create_short_lived_token, verify_password
    from backend.app.repositories import user_repo

    db_user = user_repo.get_by_id(db, current_user.id)
    is_valid, _ = verify_password(payload.password, db_user.password_hash if db_user else "")
    if not is_valid:
        raise HTTPException(status_code=400, detail="Incorrect account password")
    sid = _extract_request_session_id(request)
    unlock_token = create_short_lived_token(
        str(current_user.id),
        purpose="vault_unlock",
        minutes=15,
        extra_claims={"sid": sid},
    )
    audit_service.log(db, "vault.unlock", actor_user_id=current_user.id, entity_type="admin_vault", entity_id=current_user.id)
    db.commit()
    return {
        "status": "ok",
        "message": "Password verified successfully",
        "unlock_token": unlock_token,
        "expires_in": 900,
    }


@router.get("", response_model=List[VaultItemResponse])
def list_vault_items(
    category: Optional[str] = Query(None, description="Optional category filter"),
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """
    List all encrypted vault items for the authenticated admin only.
    Strict creator-level ownership: Admin A sees only Admin A's items.
    """
    return vault_service.list_items(db, admin_id=current_user.id, category=category)


@router.post("/notes", response_model=VaultItemResponse, status_code=status.HTTP_201_CREATED)
def create_vault_note(
    payload: VaultNoteCreate,
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """
    Store an encrypted note for the authenticated admin.
    Client encrypts title and content before transmission.
    """
    return vault_service.create_note(db, admin_id=current_user.id, payload=payload)


@router.post("/documents", response_model=VaultItemResponse, status_code=status.HTTP_201_CREATED)
async def upload_vault_document(
    ciphertext_file: UploadFile = File(...),
    title_encrypted: str = Form(...),
    original_filename_encrypted: Optional[str] = Form(None),
    mime_type: Optional[str] = Form("application/octet-stream"),
    category: Optional[str] = Form("General"),
    encryption_metadata: str = Form("{}"),
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """
    Upload an encrypted document to the private admin vault.
    Security Architecture & E2EE Boundary:
    - File content is encrypted client-side in the browser (AES-256-GCM); the server receives ONLY ciphertext bytes.
    - True Zero-Knowledge server storage: The server does NOT possess the vault key and cannot decrypt or parse the content.
    - The server does NOT claim to scan ciphertext with plaintext antivirus scanners (preserving true E2EE).
    - Enforces:
        1. Strict Administrator-only role gate
        2. Streaming read bounded to 15MB (DoS prevention)
        3. Encryption envelope metadata schema validation
        4. Strict isolation: stored at vault/{admin_id}/{item_id}.enc
        5. Zero execution/parsing of ciphertext bytes
    """
    # 1. Parse and validate encryption metadata envelope with size bounds
    if len(encryption_metadata or "") > 16384:
        raise HTTPException(status_code=400, detail="encryption_metadata exceeds maximum size limit")
    if original_filename_encrypted and len(original_filename_encrypted) > 4096:
        raise HTTPException(status_code=400, detail="original_filename_encrypted exceeds maximum size limit")
    try:
        metadata_dict = json.loads(encryption_metadata) if encryption_metadata else {}
        if not isinstance(metadata_dict, dict):
            raise ValueError("encryption_metadata must be a JSON object")
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid encryption_metadata JSON envelope")

    # 2. Bounded streaming read (max 15MB)
    from backend.app.core.upload_security import read_upload_file_bounded
    max_vault_size = 15 * 1024 * 1024  # 15 MB
    try:
        ciphertext_bytes = await read_upload_file_bounded(ciphertext_file, max_size=max_vault_size)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    file_size_bytes = len(ciphertext_bytes)
    if file_size_bytes == 0:
        raise HTTPException(status_code=400, detail="Uploaded ciphertext document is empty (0 bytes)")

    # 3. Validate metadata constraints
    if not title_encrypted or len(title_encrypted.strip()) == 0:
        raise HTTPException(status_code=400, detail="Encrypted title is required")
    if len(title_encrypted) > 4096:
        raise HTTPException(status_code=400, detail="Encrypted title length exceeds safe limit")

    clean_category = (category or "General").strip()[:50]

    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(
        vault_service.create_document,
        db=db,
        admin_id=current_user.id,
        title_encrypted=title_encrypted,
        original_filename_encrypted=original_filename_encrypted,
        mime_type=mime_type,
        file_size_bytes=file_size_bytes,
        ciphertext_bytes=ciphertext_bytes,
        encryption_metadata=metadata_dict,
        category=clean_category,
    )


@router.get("/{item_id}", response_model=VaultItemResponse)
def get_vault_item(
    item_id: uuid.UUID,
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """Retrieve metadata of a specific vault item belonging strictly to the current admin."""
    item = vault_service.get_item(db, admin_id=current_user.id, item_id=item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Vault item not found")
    return item


@router.get("/{item_id}/content")
def download_vault_document_ciphertext(
    item_id: uuid.UUID,
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """
    Download raw ciphertext bytes of an encrypted vault document.
    Access Control & Safe Download:
    - Restricted to the owning administrator with active step-up unlock token.
    - Client decrypts ciphertext in-memory using its local vault key.
    - Protected with nosniff, CSP default-src 'none', X-Frame-Options DENY, and no-store caching.
    """
    item, ciphertext_bytes = vault_service.download_document(db, admin_id=current_user.id, item_id=item_id)
    audit_service.log(db, "vault.download", actor_user_id=current_user.id, entity_type="admin_vault_item", entity_id=item_id)
    db.commit()
    return Response(
        content=ciphertext_bytes,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="{item_id}.enc"',
            "Content-Type": "application/octet-stream",
            "X-Item-Type": item.item_type,
            "X-Encrypted-Original-Mime": item.mime_type or "application/octet-stream",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none';",
            "X-Frame-Options": "DENY",
            "Cache-Control": "private, no-cache, no-store, must-revalidate",
            "Pragma": "no-cache"
        }
    )


@router.put("/{item_id}", response_model=VaultItemResponse)
def update_vault_item(
    item_id: uuid.UUID,
    payload: VaultItemUpdate,
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """Update title, category, or note content of an existing vault item."""
    return vault_service.update_item(db, admin_id=current_user.id, item_id=item_id, payload=payload)


@router.delete("/{item_id}", status_code=status.HTTP_200_OK)
def delete_vault_item(
    item_id: uuid.UUID,
    current_user: User = Depends(require_vault_unlock),
    db: Session = Depends(get_db)
):
    """
    Permanently delete a vault item (cryptographic erasure).
    Removes ciphertext from Joy S3 and deletes the database record.
    """
    success = vault_service.delete_item(db, admin_id=current_user.id, item_id=item_id)
    if not success:
        raise HTTPException(status_code=404, detail="Vault item not found")
    return {"message": "Vault item permanently deleted"}
