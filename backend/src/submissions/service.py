"""Mobile submissions, review workflow, and support tickets/chat."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.claims.images import ALLOWED_RECEIPT_IMAGE_TYPES, detect_receipt_image_type
from src.common.rate_limit import check_rate_limit
from src.common.receipt_storage import get_receipt_image_storage
from src.core.config import get_settings
from src.core.errors import (
    Conflict,
    Forbidden,
    NotFound,
    PayloadTooLarge,
    RateLimited,
    UnsupportedMediaType,
    ValidationError,
)
from src.db.models import (
    AdminStoreAssignment,
    AuditLog,
    Offer,
    Submission,
    SupportMessage,
    SupportRequest,
    User,
    UserRole,
)

REVIEW_ROLES = {"admin", "super_admin", "reviewer"}
SUBMISSION_STATUSES = ("pending", "in_review", "approved", "rejected", "cancelled")
TICKET_TO_DB = {"open": "OPEN", "in_progress": "IN_PROGRESS", "resolved": "RESOLVED"}
DB_TO_TICKET = {
    "OPEN": "open",
    "IN_PROGRESS": "in_progress",
    "RESOLVED": "resolved",
    "ANSWERED": "in_progress",
    "CLOSED": "resolved",
}


class SubmissionValidationError(ValidationError):
    status_code = 422
    code = "validation_error"


class SubmissionRejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not (3 <= len(v) <= 500):
            raise ValueError("reason must be 3-500 characters")
        return v


class TicketPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assigned_to: uuid.UUID | None = None
    status: str | None = Field(default=None, pattern="^(open|in_progress|resolved)$")


class TicketMessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=4000)

    @field_validator("body")
    @classmethod
    def _body_len(cls, v: str) -> str:
        if not (1 <= len(v) <= 4000):
            raise ValueError("body must be 1-4000 characters")
        return v


def _roles(db: Session, user: User) -> set[str]:
    return set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())


def _is_super(db: Session, user: User) -> bool:
    return "super_admin" in _roles(db, user)


def _is_reviewer(db: Session, user: User) -> bool:
    return bool(_roles(db, user) & REVIEW_ROLES)


def _assigned_store_ids(db: Session, user: User) -> list[uuid.UUID] | None:
    if _is_super(db, user):
        return None
    return list(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == user.id)).all())


def _can_manage_store(db: Session, user: User, store_id: uuid.UUID | None) -> bool:
    if _is_super(db, user):
        return True
    allowed = _assigned_store_ids(db, user) or []
    return store_id is not None and store_id in allowed


def _submission_out(row: Submission) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(row.id),
        "user_id": str(row.user_id),
        "offer_id": str(row.offer_id),
        "store_id": str(row.store_id) if row.store_id else None,
        "amount_cents": int(row.amount_cents),
        "status": row.status,
        "reason": row.reason,
        "metadata": row.metadata_json or {},
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "reviewed_by": str(row.reviewed_by) if row.reviewed_by else None,
        "reviewed_at": row.reviewed_at,
    }
    if row.image_storage_key:
        data["image"] = {
            "content_type": row.image_content_type,
            "size_bytes": int(row.image_size_bytes or 0),
            "sha256": row.image_sha256,
            "original_filename": row.image_original_filename,
        }
    return data


def _ticket_out(row: SupportRequest) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "submission_id": str(row.submission_id) if row.submission_id else None,
        "user_id": str(row.user_id),
        "store_id": str(row.store_id) if row.store_id else None,
        "assigned_to": str(row.assigned_to) if row.assigned_to else None,
        "status": DB_TO_TICKET.get(str(row.status), str(row.status).lower()),
        "topic": row.topic,
        "message": row.message,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _message_out(row: SupportMessage) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "ticket_id": str(row.ticket_id),
        "sender_id": str(row.sender_id),
        "sender_role": row.sender_role,
        "body": row.body,
        "created_at": row.created_at,
    }


def _offer_store_id(db: Session, offer: Offer) -> uuid.UUID | None:
    if offer.store_id is not None:
        return offer.store_id
    if offer.owner_id is None:
        return None
    owner = db.get(User, offer.owner_id)
    return owner.store_id if owner is not None else None


def _parse_metadata(raw: str | None) -> dict[str, Any]:
    if raw is None or raw.strip() == "":
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SubmissionValidationError("metadata must be valid JSON.") from exc
    if not isinstance(value, dict):
        raise SubmissionValidationError("metadata must be a JSON object.")
    return value


def _read_image(upload: UploadFile) -> tuple[bytes, str, str]:
    settings = get_settings()
    content = upload.file.read(settings.receipt_image_max_bytes + 1)
    if len(content) > settings.receipt_image_max_bytes:
        raise PayloadTooLarge("Submission image exceeds the size limit.")
    if not content:
        raise UnsupportedMediaType("Submission image is empty.")
    content_type = detect_receipt_image_type(content)
    if content_type is None:
        raise UnsupportedMediaType("Submission image must be a valid JPEG, PNG, WebP, or PDF file.")
    return content, content_type, ALLOWED_RECEIPT_IMAGE_TYPES[content_type]


def _safe_filename(filename: str | None) -> str | None:
    if not filename:
        return None
    name = Path(filename.replace("\\", "/")).name.strip()
    return name[:255] or None


def create_submission(
    db: Session,
    user: User,
    *,
    upload: UploadFile,
    offer_id: uuid.UUID,
    amount_cents: int,
    metadata: str | None,
    idempotency_key: str,
) -> tuple[Submission, bool]:
    if amount_cents <= 0:
        raise SubmissionValidationError("amount_cents must be positive.")
    key = idempotency_key.strip()
    if not key:
        raise SubmissionValidationError("Idempotency-Key is required.")
    existing = db.scalar(select(Submission).where(Submission.user_id == user.id, Submission.idempotency_key == key))
    if existing is not None:
        return existing, False
    check_rate_limit(
        db,
        action="submission_create",
        subject_kind="user",
        subject_id=str(user.id),
        limit=12,
        window_seconds=3600,
        error_factory=lambda wait: RateLimited("Too many submissions.", retry_after_seconds=wait),
    )
    meta = _parse_metadata(metadata)
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise SubmissionValidationError("Offer does not exist.")
    if not offer.active or offer.ends_at <= datetime.now(UTC) or offer.starts_at > datetime.now(UTC):
        raise SubmissionValidationError("Offer is not available.")
    content, content_type, suffix = _read_image(upload)
    submission_id = uuid.uuid4()
    storage = get_receipt_image_storage()
    storage_key = storage.save(content, suffix=suffix, subdir=f"submissions/{submission_id}")
    try:
        row = Submission(
            id=submission_id,
            user_id=user.id,
            offer_id=offer.id,
            store_id=_offer_store_id(db, offer),
            amount_cents=amount_cents,
            status="pending",
            metadata_json=meta,
            idempotency_key=key,
            image_storage_key=storage_key,
            image_original_filename=_safe_filename(upload.filename),
            image_content_type=content_type,
            image_size_bytes=len(content),
            image_sha256=hashlib.sha256(content).hexdigest(),
        )
        db.add(row)
        db.flush()
        db.add(
            AuditLog(
                actor_user_id=user.id,
                store_id=row.store_id,
                actor_kind="user",
                action="submission.create",
                entity_type="submission",
                entity_id=str(row.id),
                detail={"offer_id": str(row.offer_id), "amount_cents": int(row.amount_cents), "idempotency_key": key},
            )
        )
        return row, True
    except IntegrityError:
        db.rollback()
        storage.delete(storage_key)
        existing = db.scalar(select(Submission).where(Submission.user_id == user.id, Submission.idempotency_key == key))
        if existing is not None:
            return existing, False
        raise
    except Exception:
        storage.delete(storage_key)
        raise


def _get_submission_for_actor(db: Session, user: User, submission_id: uuid.UUID) -> Submission:
    row = db.get(Submission, submission_id)
    if row is None:
        raise NotFound("Submission not found.")
    if row.user_id == user.id:
        return row
    if _is_reviewer(db, user):
        if _is_super(db, user) or _can_manage_store(db, user, row.store_id):
            return row
        raise Forbidden("Submission is outside your store scope.")
    raise NotFound("Submission not found.")


def get_submission(db: Session, user: User, submission_id: uuid.UUID) -> dict[str, Any]:
    return _submission_out(_get_submission_for_actor(db, user, submission_id))


def cancel_submission(db: Session, user: User, submission_id: uuid.UUID) -> dict[str, Any]:
    row = db.get(Submission, submission_id)
    if row is None:
        raise NotFound("Submission not found.")
    if row.user_id != user.id:
        raise Forbidden("You cannot cancel another user's submission.")
    if row.status != "pending":
        raise Conflict("Only pending submissions can be cancelled.")
    row.status = "cancelled"
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=user.id,
            store_id=row.store_id,
            actor_kind="user",
            action="submission.cancel",
            entity_type="submission",
            entity_id=str(row.id),
            detail={"status": "cancelled"},
        )
    )
    return _submission_out(row)


def _review_submission(db: Session, actor: User, submission_id: uuid.UUID) -> Submission:
    row = db.get(Submission, submission_id)
    if row is None:
        raise NotFound("Submission not found.")
    if not (_is_super(db, actor) or _can_manage_store(db, actor, row.store_id)):
        raise Forbidden("Submission is outside your store scope.")
    if row.user_id == actor.id:
        raise Forbidden("You cannot review your own submission.")
    return row


def start_review(db: Session, actor: User, submission_id: uuid.UUID) -> dict[str, Any]:
    row = _review_submission(db, actor, submission_id)
    if row.status != "pending":
        raise Conflict("Submission is not pending.")
    row.status = "in_review"
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=row.store_id,
            actor_kind="admin",
            action="submission.in_review",
            entity_type="submission",
            entity_id=str(row.id),
            detail={"status": "in_review"},
        )
    )
    return _submission_out(row)


def approve_submission(db: Session, actor: User, submission_id: uuid.UUID) -> dict[str, Any]:
    row = _review_submission(db, actor, submission_id)
    if row.status != "in_review":
        raise Conflict("Submission is not in review.")
    row.status = "approved"
    row.reason = None
    row.reviewed_by = actor.id
    row.reviewed_at = datetime.now(UTC)
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=row.store_id,
            actor_kind="admin",
            action="submission.approve",
            entity_type="submission",
            entity_id=str(row.id),
            detail={"status": "approved"},
        )
    )
    return _submission_out(row)


def reject_submission(db: Session, actor: User, submission_id: uuid.UUID, reason: str) -> dict[str, Any]:
    row = _review_submission(db, actor, submission_id)
    if row.status != "in_review":
        raise Conflict("Submission is not in review.")
    row.status = "rejected"
    row.reason = reason
    row.reviewed_by = actor.id
    row.reviewed_at = datetime.now(UTC)
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=row.store_id,
            actor_kind="admin",
            action="submission.reject",
            entity_type="submission",
            entity_id=str(row.id),
            detail={"status": "rejected", "reason": reason},
        )
    )
    return _submission_out(row)


def list_admin_submissions(db: Session, actor: User, *, status: str | None, page: int, page_size: int) -> dict[str, Any]:
    stmt = select(Submission).order_by(Submission.created_at.desc())
    if status:
        stmt = stmt.where(Submission.status == status)
    if not _is_super(db, actor):
        allowed = _assigned_store_ids(db, actor) or []
        if not allowed:
            return {"items": [], "page": page, "page_size": page_size, "total": 0}
        stmt = stmt.where(Submission.store_id.in_(allowed))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [_submission_out(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


def _ticket_get(db: Session, ticket_id: uuid.UUID) -> SupportRequest:
    row = db.get(SupportRequest, ticket_id)
    if row is None or row.submission_id is None:
        raise NotFound("Ticket not found.")
    return row


def _is_owner(row: SupportRequest, user: User) -> bool:
    return row.user_id == user.id


def _agent_can_view(db: Session, user: User, row: SupportRequest) -> bool:
    if _is_super(db, user):
        return True
    roles = _roles(db, user)
    if not (roles & REVIEW_ROLES):
        return False
    if row.assigned_to == user.id:
        return True
    return False


def create_ticket_for_submission(db: Session, user: User, submission_id: uuid.UUID) -> tuple[dict[str, Any], bool]:
    sub = db.get(Submission, submission_id)
    if sub is None:
        raise NotFound("Submission not found.")
    if sub.user_id != user.id and not (
        _is_reviewer(db, user) and (_is_super(db, user) or _can_manage_store(db, user, sub.store_id))
    ):
        raise Forbidden("You cannot access this submission's ticket.")
    existing = db.scalar(select(SupportRequest).where(SupportRequest.submission_id == sub.id))
    if existing is not None:
        return _ticket_out(existing), False
    row = SupportRequest(
        user_id=sub.user_id,
        topic="OTHER",
        message=f"Support ticket for submission {sub.id}",
        status="OPEN",
        submission_id=sub.id,
        store_id=sub.store_id,
    )
    db.add(row)
    db.flush()
    return _ticket_out(row), True


def list_tickets(
    db: Session,
    user: User,
    *,
    assigned_to: str | None,
    status: str | None,
    page: int,
    page_size: int,
) -> dict[str, Any]:
    roles = _roles(db, user)
    is_agent = bool(roles & REVIEW_ROLES)
    if not is_agent and user.account_type not in ("shopper", "retailer"):
        raise Forbidden("Not allowed to list tickets.")
    stmt = select(SupportRequest).where(SupportRequest.submission_id.is_not(None)).order_by(SupportRequest.created_at.desc())
    if not is_agent:
        stmt = stmt.where(SupportRequest.user_id == user.id)
    elif not _is_super(db, user):
        allowed = _assigned_store_ids(db, user) or []
        if not allowed:
            return {"items": [], "page": page, "page_size": page_size, "total": 0}
        stmt = stmt.where(SupportRequest.store_id.in_(allowed))
    if assigned_to:
        if assigned_to == "me":
            stmt = stmt.where(SupportRequest.assigned_to == user.id)
        elif is_agent:
            try:
                target = uuid.UUID(assigned_to)
            except ValueError as exc:
                raise SubmissionValidationError("assigned_to must be 'me' or a UUID.") from exc
            stmt = stmt.where(SupportRequest.assigned_to == target)
        else:
            stmt = stmt.where(SupportRequest.assigned_to == user.id)
    if status:
        stmt = stmt.where(SupportRequest.status == TICKET_TO_DB[status])
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [_ticket_out(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


def get_ticket(db: Session, user: User, ticket_id: uuid.UUID) -> dict[str, Any]:
    row = _ticket_get(db, ticket_id)
    if _is_owner(row, user) or _agent_can_view(db, user, row):
        return _ticket_out(row)
    if _is_super(db, user):
        return _ticket_out(row)
    raise Forbidden("You do not have access to this ticket.")


def patch_ticket(db: Session, user: User, ticket_id: uuid.UUID, body: TicketPatchIn) -> dict[str, Any]:
    row = _ticket_get(db, ticket_id)
    roles = _roles(db, user)
    is_super = "super_admin" in roles
    assigned_agent = row.assigned_to == user.id and bool(roles & REVIEW_ROLES)
    if not (is_super or assigned_agent):
        raise Forbidden("Only the assigned agent or Super Admin may update this ticket.")
    if body.assigned_to is not None and not is_super:
        raise Forbidden("Only Super Admin may assign tickets.")
    if body.status is not None:
        current = DB_TO_TICKET.get(str(row.status), str(row.status).lower())
        if current not in TICKET_TO_DB or body.status not in TICKET_TO_DB:
            raise Conflict("Ticket status transition is not allowed.")
        allowed = {
            "open": {"in_progress", "resolved"},
            "in_progress": {"resolved"},
            "resolved": set(),
        }
        if body.status not in allowed.get(current, set()):
            raise Conflict("Ticket status transition is not allowed.")
        row.status = TICKET_TO_DB[body.status]
    if body.assigned_to is not None:
        target = db.get(User, body.assigned_to)
        if target is None or target.deleted_at is not None:
            raise NotFound("Assigned agent not found.")
        target_roles = _roles(db, target)
        if not (target_roles & REVIEW_ROLES):
            raise SubmissionValidationError("assigned_to must be an admin/reviewer account.")
        if row.store_id is not None and not (
            "super_admin" in target_roles or db.get(AdminStoreAssignment, (target.id, row.store_id)) is not None
        ):
            raise SubmissionValidationError("Assigned agent is outside the ticket store scope.")
        row.assigned_to = target.id
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=user.id,
            store_id=row.store_id,
            actor_kind="admin",
            action="ticket.update",
            entity_type="support_request",
            entity_id=str(row.id),
            detail={
                "status": DB_TO_TICKET.get(str(row.status), str(row.status).lower()),
                "assigned_to": str(row.assigned_to) if row.assigned_to else None,
            },
        )
    )
    return _ticket_out(row)


def _message_access(db: Session, user: User, row: SupportRequest) -> bool:
    return _is_owner(row, user) or _agent_can_view(db, user, row) or _is_super(db, user)


def list_messages(db: Session, user: User, ticket_id: uuid.UUID, *, after: uuid.UUID | None) -> dict[str, Any]:
    row = _ticket_get(db, ticket_id)
    if not _message_access(db, user, row):
        raise Forbidden("You do not have access to this ticket.")
    stmt = (
        select(SupportMessage)
        .where(SupportMessage.ticket_id == row.id)
        .order_by(SupportMessage.created_at.asc(), SupportMessage.id.asc())
    )
    if after is not None:
        anchor = db.scalar(select(SupportMessage).where(SupportMessage.id == after, SupportMessage.ticket_id == row.id))
        if anchor is None:
            raise SubmissionValidationError("after message does not belong to this ticket.")
        stmt = stmt.where(
            or_(
                SupportMessage.created_at > anchor.created_at,
                and_(SupportMessage.created_at == anchor.created_at, SupportMessage.id > anchor.id),
            )
        )
    rows = db.scalars(stmt).all()
    return {"items": [_message_out(m) for m in rows]}


def create_message(db: Session, user: User, ticket_id: uuid.UUID, body: TicketMessageIn) -> dict[str, Any]:
    row = _ticket_get(db, ticket_id)
    if not _message_access(db, user, row):
        raise Forbidden("You do not have access to this ticket.")
    if body.body.strip() == "":
        raise SubmissionValidationError("Message body is required.")
    check_rate_limit(
        db,
        action="ticket_message",
        subject_kind="user",
        subject_id=str(user.id),
        limit=60,
        window_seconds=60,
        error_factory=lambda wait: RateLimited("Too many messages.", retry_after_seconds=wait),
    )
    roles = _roles(db, user)
    if "super_admin" in roles:
        sender_role = "super_admin"
    elif roles & {"admin", "reviewer"}:
        sender_role = "admin"
    else:
        sender_role = "user"
    msg = SupportMessage(ticket_id=row.id, sender_id=user.id, sender_role=sender_role, body=body.body)
    db.add(msg)
    db.flush()
    return _message_out(msg)
