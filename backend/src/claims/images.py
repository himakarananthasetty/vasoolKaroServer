"""Receipt evidence image validation, storage persistence and authorization."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.common.receipt_storage import ReceiptImageStorage, get_receipt_image_storage
from src.core.config import get_settings
from src.core.errors import NotFound, ValidationError
from src.db.models import AdminStoreAssignment, AuditLog, Receipt, ReceiptImage, User
from src.stores.dependencies import is_super_admin
from src.stores.metrics import receipt_store_condition

ALLOWED_RECEIPT_IMAGE_TYPES: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "application/pdf": ".pdf",
}

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ReceiptImageOut(BaseModel):
    id: uuid.UUID
    receipt_id: uuid.UUID
    content_type: str
    size_bytes: int
    sha256: str
    original_filename: str | None
    uploaded_at: datetime


def _valid_jpeg(content: bytes) -> bool:
    return content.startswith(b"\xff\xd8\xff") and content.rstrip().endswith(b"\xff\xd9")


def _valid_png(content: bytes) -> bool:
    return len(content) >= 20 and content.startswith(PNG_SIGNATURE) and b"IEND" in content[-32:]


def _valid_webp(content: bytes) -> bool:
    if len(content) < 12 or content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        return False
    declared = int.from_bytes(content[4:8], "little")
    return declared + 8 == len(content)


def _valid_pdf(content: bytes) -> bool:
    return len(content) >= 20 and content.startswith(b"%PDF-") and b"%%EOF" in content[-1024:]


def detect_receipt_image_type(content: bytes) -> str | None:
    """Validate real file structure from bytes (never trust client filename/type)."""
    if not content:
        return None
    if _valid_jpeg(content):
        return "image/jpeg"
    if _valid_png(content):
        return "image/png"
    if _valid_webp(content):
        return "image/webp"
    if _valid_pdf(content):
        return "application/pdf"
    return None


def validate_receipt_image(content: bytes, *, max_bytes: int | None = None) -> str:
    limit = max_bytes if max_bytes is not None else get_settings().receipt_image_max_bytes
    if not content:
        raise ValidationError("Receipt image file is empty.")
    if len(content) > limit:
        limit_mb = max(1, limit // (1024 * 1024))
        raise ValidationError(f"Receipt image exceeds the {limit_mb} MB size limit.")
    content_type = detect_receipt_image_type(content)
    if content_type is None:
        raise ValidationError("Receipt image must be a valid JPEG, PNG, WebP, or PDF file.")
    return content_type


def _safe_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    name = Path(filename.replace("\\", "/")).name.strip()
    if not name:
        return None
    return name[:255]


def receipt_image_out(row: ReceiptImage) -> ReceiptImageOut:
    return ReceiptImageOut(
        id=row.id,
        receipt_id=row.receipt_id,
        content_type=row.content_type,
        size_bytes=int(row.size_bytes),
        sha256=row.sha256,
        original_filename=row.original_filename,
        uploaded_at=row.created_at or datetime.now(UTC),
    )


def upload_receipt_image(
    db: Session,
    user: User,
    receipt_id: uuid.UUID,
    upload: UploadFile,
    *,
    storage: ReceiptImageStorage | None = None,
) -> ReceiptImage:
    """Store/replace the owner's receipt evidence image atomically with metadata."""
    receipt = db.scalar(select(Receipt).where(Receipt.id == receipt_id, Receipt.user_id == user.id))
    if receipt is None:
        raise NotFound("Receipt not found.")
    settings = get_settings()
    storage = storage or get_receipt_image_storage()
    content = upload.file.read(settings.receipt_image_max_bytes + 1)
    content_type = validate_receipt_image(content, max_bytes=settings.receipt_image_max_bytes)
    suffix = ALLOWED_RECEIPT_IMAGE_TYPES[content_type]
    sha256 = hashlib.sha256(content).hexdigest()
    old = db.scalar(select(ReceiptImage).where(ReceiptImage.receipt_id == receipt.id))
    old_key = old.storage_key if old is not None else None
    new_key = storage.save(content, suffix=suffix, subdir=str(receipt.id))
    try:
        if old is None:
            row = ReceiptImage(
                receipt_id=receipt.id,
                storage_key=new_key,
                original_filename=_safe_filename(upload.filename),
                content_type=content_type,
                size_bytes=len(content),
                sha256=sha256,
                uploaded_by=user.id,
            )
            db.add(row)
        else:
            row = old
            row.storage_key = new_key
            row.original_filename = _safe_filename(upload.filename)
            row.content_type = content_type
            row.size_bytes = len(content)
            row.sha256 = sha256
            row.uploaded_by = user.id
        db.add(
            AuditLog(
                actor_user_id=user.id,
                store_id=receipt.store_id,
                actor_kind="user",
                action="receipt.image.upload",
                entity_type="receipt",
                entity_id=str(receipt.id),
                detail={
                    "receipt_id": str(receipt.id),
                    "content_type": content_type,
                    "size_bytes": len(content),
                    "sha256": sha256,
                    "replaced": old_key is not None,
                },
            )
        )
        db.flush()
    except Exception:
        storage.delete(new_key)
        raise
    if old_key and old_key != new_key:
        storage.delete(old_key)
    return row


def get_owned_receipt_image(db: Session, user: User, receipt_id: uuid.UUID) -> ReceiptImage:
    receipt = db.scalar(select(Receipt).where(Receipt.id == receipt_id, Receipt.user_id == user.id))
    if receipt is None:
        raise NotFound("Receipt not found.")
    row = db.scalar(select(ReceiptImage).where(ReceiptImage.receipt_id == receipt.id))
    if row is None:
        raise NotFound("Receipt image is not available.")
    return row


def get_receipt_image_for_staff(
    db: Session, actor: User, receipt_id: uuid.UUID, *, store_id: uuid.UUID | None = None
) -> ReceiptImage:
    """Resolve an image for store-scoped staff or admin/super_admin review."""
    if store_id is not None:
        receipt = db.scalar(
            select(Receipt).where(Receipt.id == receipt_id, receipt_store_condition(store_id))
        )
        if receipt is None:
            raise NotFound("Receipt not found in this store.")
    else:
        receipt = db.get(Receipt, receipt_id)
        if receipt is None:
            raise NotFound("Receipt not found.")
        if not is_super_admin(db, actor):
            assigned = db.scalars(
                select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == actor.id)
            ).all()
            allowed = False
            for assigned_store_id in assigned:
                if db.scalar(
                    select(Receipt.id).where(
                        Receipt.id == receipt.id,
                        receipt_store_condition(assigned_store_id),
                    )
                ) is not None:
                    allowed = True
                    break
            if not allowed:
                raise NotFound("Receipt not found.")
    row = db.scalar(select(ReceiptImage).where(ReceiptImage.receipt_id == receipt.id))
    if row is None:
        raise NotFound("Receipt image is not available.")
    return row


def receipt_image_path(row: ReceiptImage, *, storage: ReceiptImageStorage | None = None) -> Path:
    storage = storage or get_receipt_image_storage()
    return storage.path_for(row.storage_key)
