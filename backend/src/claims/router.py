from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect, get_current_user
from src.claims import images, service
from src.claims.images import ReceiptImageOut
from src.claims.service import ReceiptOut, ReceiptSubmitIn
from src.common.rate_limit import check_rate_limit
from src.core.db import get_db
from src.core.errors import ValidationError
from src.db.models import User

router = APIRouter(prefix="/claims", tags=["claims"])


@router.post("/receipts", response_model=ReceiptOut, status_code=201, dependencies=[Depends(csrf_protect)])
def submit_receipt(
    body: ReceiptSubmitIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    receipt = service.submit_receipt(db, user, body)
    db.commit()
    out = ReceiptOut.model_validate(receipt)
    return out


@router.get("/receipts")
def list_receipts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: str | None = Query(
        default=None,
        pattern="^(SUBMITTED|REVIEWING|APPROVED|PAID|REJECTED|REVERSED)$",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.list_receipts(db, user, page=page, page_size=page_size, status=status)


@router.get("/receipts/{receipt_id}", response_model=ReceiptOut)
def get_receipt(
    receipt_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.get_receipt(db, user, receipt_id)


@router.post(
    "/receipts/{receipt_id}/image",
    response_model=ReceiptImageOut,
    status_code=201,
    dependencies=[Depends(csrf_protect)],
)
def upload_receipt_image(
    receipt_id: uuid.UUID,
    image: UploadFile | None = File(default=None),
    file: UploadFile | None = File(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    upload = image or file
    if image is not None and file is not None:
        raise ValidationError("Provide exactly one receipt image file.")
    if upload is None:
        raise ValidationError("A receipt image file is required (multipart field 'image').")
    check_rate_limit(
        db,
        action="receipt_image_upload",
        subject_kind="user",
        subject_id=str(user.id),
        limit=20,
        window_seconds=3600,
    )
    row = images.upload_receipt_image(db, user, receipt_id, upload)
    db.commit()
    return images.receipt_image_out(row)


@router.get("/receipts/{receipt_id}/image")
def get_receipt_image(
    receipt_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = images.get_owned_receipt_image(db, user, receipt_id)
    path = images.receipt_image_path(row)
    return FileResponse(
        path,
        media_type=row.content_type,
        headers={"Cache-Control": "private, no-store"},
    )
