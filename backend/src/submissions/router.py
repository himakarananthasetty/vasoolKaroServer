"""Submission review and ticket/chat API routes."""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Body, Depends, File, Form, Header, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect, get_current_user, require_roles
from src.core.db import get_db
from src.db.models import User
from src.submissions import service
from src.submissions.service import (
    SubmissionRejectIn,
    TicketCreateIn,
    TicketMessageIn,
    TicketPatchIn,
)

router = APIRouter(tags=["submissions"])

_reviewer = Depends(require_roles("admin", "super_admin", "reviewer"))


def _image_url(request: Request, submission_id: object) -> str:
    return str(request.url_for("get_submission_image", submission_id=str(submission_id)))


@router.post("/submissions", status_code=201, dependencies=[Depends(csrf_protect)])
def create_submission(
    request: Request,
    file: UploadFile | None = File(default=None),
    image: UploadFile | None = File(default=None),
    offer_id: uuid.UUID = Form(...),
    merchant_name: str = Form(min_length=2, max_length=80),
    purchase_date: date = Form(...),
    total_cents: int = Form(gt=0, le=10_000_000),
    receipt_number: str = Form(min_length=3, max_length=40),
    card_last4: str | None = Form(default=None),
    idempotency_key: str = Header(min_length=1, max_length=128, alias="Idempotency-Key"),
    user: User = Depends(require_roles("shopper", "retailer")),
    db: Session = Depends(get_db),
):
    upload = file or image
    if file is not None and image is not None:
        raise service.SubmissionValidationError("Provide exactly one file field ('file' or 'image').")
    if upload is None:
        raise service.SubmissionValidationError("A submission image file is required.")
    row, _created = service.create_submission(
        db,
        user,
        upload=upload,
        offer_id=offer_id,
        merchant_name=merchant_name,
        purchase_date=purchase_date,
        total_cents=total_cents,
        receipt_number=receipt_number,
        card_last4=card_last4,
        idempotency_key=idempotency_key,
    )
    db.commit()
    return service._submission_out(row, image_url=_image_url(request, row.id) if row.image_storage_key else None)


@router.get("/submissions/{submission_id}")
def get_submission(
    submission_id: uuid.UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = service._get_submission_for_actor(db, user, submission_id)
    return service._submission_out(row, image_url=_image_url(request, row.id) if row.image_storage_key else None)


@router.get("/submissions/{submission_id}/image", name="get_submission_image")
def get_submission_image(
    submission_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    path, media_type = service.submission_image_path(db, user, submission_id)
    return FileResponse(path, media_type=media_type, headers={"Cache-Control": "private, no-store"})


@router.post("/submissions/{submission_id}/cancel", dependencies=[Depends(csrf_protect)])
def cancel_submission(
    submission_id: uuid.UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = service.cancel_submission(db, user, submission_id)
    db.commit()
    return service._submission_out(row, image_url=_image_url(request, row.id) if row.image_storage_key else None)


@router.post("/submissions/{submission_id}/approve", dependencies=[Depends(csrf_protect)])
def approve_submission(
    submission_id: uuid.UUID,
    request: Request,
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    row = service.approve_submission(db, user, submission_id)
    db.commit()
    return service._submission_out(row, image_url=_image_url(request, row.id) if row.image_storage_key else None)


@router.post("/submissions/{submission_id}/reject", dependencies=[Depends(csrf_protect)])
def reject_submission(
    submission_id: uuid.UUID,
    body: SubmissionRejectIn,
    request: Request,
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    row = service.reject_submission(db, user, submission_id, body.reason)
    db.commit()
    return service._submission_out(row, image_url=_image_url(request, row.id) if row.image_storage_key else None)


@router.get("/admin/submissions")
def list_admin_submissions(
    status: str | None = Query(default=None, pattern="^(pending|in_review|approved|rejected|cancelled)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    data = service.list_admin_submissions(db, user, status=status, page=page, page_size=page_size)
    return data


@router.post("/admin/submissions/{submission_id}/start-review", dependencies=[Depends(csrf_protect)])
def start_submission_review(
    submission_id: uuid.UUID,
    request: Request,
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    service.start_review(db, user, submission_id)
    db.commit()
    obj = db.get(service.Submission, submission_id)
    assert obj is not None
    return service._submission_out(obj, image_url=_image_url(request, obj.id) if obj.image_storage_key else None)


@router.post("/admin/submissions/{submission_id}/approve", dependencies=[Depends(csrf_protect)])
def admin_approve_submission(
    submission_id: uuid.UUID,
    request: Request,
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    service.approve_submission(db, user, submission_id)
    db.commit()
    obj = db.get(service.Submission, submission_id)
    assert obj is not None
    return service._submission_out(obj, image_url=_image_url(request, obj.id) if obj.image_storage_key else None)


@router.post("/admin/submissions/{submission_id}/reject", dependencies=[Depends(csrf_protect)])
def admin_reject_submission(
    submission_id: uuid.UUID,
    body: SubmissionRejectIn,
    request: Request,
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    service.reject_submission(db, user, submission_id, body.reason)
    db.commit()
    obj = db.get(service.Submission, submission_id)
    assert obj is not None
    return service._submission_out(obj, image_url=_image_url(request, obj.id) if obj.image_storage_key else None)


@router.post("/submissions/{submission_id}/ticket", dependencies=[Depends(csrf_protect)])
def create_ticket(
    submission_id: uuid.UUID,
    response: Response,
    body: TicketCreateIn | None = Body(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    message = None
    if body is not None:
        message = body.message if body.message is not None else body.body
    row, created = service.create_ticket_for_submission(db, user, submission_id, message)
    db.commit()
    response.status_code = 201 if created else 200
    return row


@router.get("/tickets")
def list_tickets(
    assigned_to: str | None = Query(default=None, max_length=80),
    status: str | None = Query(default=None, pattern="^(open|pending|resolved|closed)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.list_tickets(
        db, user, assigned_to=assigned_to, status=status, page=page, page_size=page_size
    )


@router.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.get_ticket(db, user, ticket_id)


@router.patch("/tickets/{ticket_id}", dependencies=[Depends(csrf_protect)])
def patch_ticket(
    ticket_id: uuid.UUID,
    body: TicketPatchIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = service.patch_ticket(db, user, ticket_id, body)
    db.commit()
    return row


@router.get("/tickets/{ticket_id}/messages")
def list_ticket_messages(
    ticket_id: uuid.UUID,
    after: int | None = Query(default=None, ge=1),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.list_messages(db, user, ticket_id, after=after)


@router.post("/tickets/{ticket_id}/messages", status_code=201, dependencies=[Depends(csrf_protect)])
def create_ticket_message(
    ticket_id: uuid.UUID,
    body: TicketMessageIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = service.create_message(db, user, ticket_id, body)
    db.commit()
    return row
