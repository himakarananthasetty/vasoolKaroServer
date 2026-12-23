"""Submission review and ticket/chat API routes."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect, get_current_user, require_roles
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.db.models import User
from src.submissions import service
from src.submissions.service import SubmissionRejectIn, TicketMessageIn, TicketPatchIn

router = APIRouter(tags=["submissions"])

_reviewer = Depends(require_roles("admin", "super_admin", "reviewer"))


@router.post("/submissions", status_code=201, dependencies=[Depends(csrf_protect)])
def create_submission(
    image: UploadFile = File(...),
    offer_id: uuid.UUID = Form(...),
    amount_cents: int = Form(...),
    metadata: str | None = Form(default=None),
    idempotency_key: str = Header(min_length=1, max_length=128, alias="Idempotency-Key"),
    user: User = Depends(require_roles("shopper", "retailer")),
    db: Session = Depends(get_db),
):
    row, created = service.create_submission(
        db,
        user,
        upload=image,
        offer_id=offer_id,
        amount_cents=amount_cents,
        metadata=metadata,
        idempotency_key=idempotency_key,
    )
    db.commit()
    return ok(
        service._submission_out(row),
        message="Submission created successfully" if created else "Submission retrieved successfully",
    )


@router.get("/submissions/{submission_id}")
def get_submission(submission_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ok(service.get_submission(db, user, submission_id), message="Submission fetched successfully")


@router.post("/submissions/{submission_id}/cancel", dependencies=[Depends(csrf_protect)])
def cancel_submission(submission_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = service.cancel_submission(db, user, submission_id)
    db.commit()
    return ok(row, message="Submission cancelled successfully")


@router.get("/admin/submissions")
def list_admin_submissions(
    status: str | None = Query(default=None, pattern="^(pending|in_review|approved|rejected|cancelled)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    data = service.list_admin_submissions(db, user, status=status, page=page, page_size=page_size)
    return ok(
        {"items": data["items"], "total": data["total"]},
        message="Submissions fetched successfully",
        meta=page_meta(page, page_size, int(data["total"])),
    )


@router.post("/admin/submissions/{submission_id}/start-review", dependencies=[Depends(csrf_protect)])
def start_submission_review(submission_id: uuid.UUID, user: User = _reviewer, db: Session = Depends(get_db)):
    row = service.start_review(db, user, submission_id)
    db.commit()
    return ok(row, message="Submission moved to in review")


@router.post("/admin/submissions/{submission_id}/approve", dependencies=[Depends(csrf_protect)])
def approve_submission(submission_id: uuid.UUID, user: User = _reviewer, db: Session = Depends(get_db)):
    row = service.approve_submission(db, user, submission_id)
    db.commit()
    return ok(row, message="Submission approved")


@router.post("/admin/submissions/{submission_id}/reject", dependencies=[Depends(csrf_protect)])
def reject_submission(
    submission_id: uuid.UUID,
    body: SubmissionRejectIn,
    user: User = _reviewer,
    db: Session = Depends(get_db),
):
    row = service.reject_submission(db, user, submission_id, body.reason)
    db.commit()
    return ok(row, message="Submission rejected")


@router.post("/submissions/{submission_id}/ticket", dependencies=[Depends(csrf_protect)])
def create_ticket(
    submission_id: uuid.UUID,
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row, created = service.create_ticket_for_submission(db, user, submission_id)
    db.commit()
    response.status_code = 201 if created else 200
    return ok(row, message="Ticket created successfully" if created else "Ticket fetched successfully")


@router.get("/tickets")
def list_tickets(
    assigned_to: str | None = Query(default=None, max_length=80),
    status: str | None = Query(default=None, pattern="^(open|in_progress|resolved)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = service.list_tickets(db, user, assigned_to=assigned_to, status=status, page=page, page_size=page_size)
    return ok(
        {"items": data["items"], "total": data["total"]},
        message="Tickets fetched successfully",
        meta=page_meta(page, page_size, int(data["total"])),
    )


@router.get("/tickets/{ticket_id}")
def get_ticket(ticket_id: uuid.UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ok(service.get_ticket(db, user, ticket_id), message="Ticket fetched successfully")


@router.patch("/tickets/{ticket_id}", dependencies=[Depends(csrf_protect)])
def patch_ticket(
    ticket_id: uuid.UUID,
    body: TicketPatchIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = service.patch_ticket(db, user, ticket_id, body)
    db.commit()
    return ok(row, message="Ticket updated successfully")


@router.get("/tickets/{ticket_id}/messages")
def list_ticket_messages(
    ticket_id: uuid.UUID,
    after: uuid.UUID | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    data = service.list_messages(db, user, ticket_id, after=after)
    return ok(data, message="Ticket messages fetched successfully")


@router.post("/tickets/{ticket_id}/messages", status_code=201, dependencies=[Depends(csrf_protect)])
def create_ticket_message(
    ticket_id: uuid.UUID,
    body: TicketMessageIn,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    row = service.create_message(db, user, ticket_id, body)
    db.commit()
    return ok(row, message="Message sent successfully")
