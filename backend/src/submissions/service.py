"""Mobile submissions, review workflow, and support tickets/chat."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from fastapi import UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.claims.images import ALLOWED_RECEIPT_IMAGE_TYPES, detect_receipt_image_type
from src.claims.service import compute_fingerprint
from src.common.rate_limit import check_rate_limit
from src.common.receipt_storage import get_receipt_image_storage
from src.core.config import get_settings
from src.core.errors import (
    Conflict,
    Forbidden,
    NotFound,
    PayloadTooLarge,
    RateLimited,
    SubmissionNotCancellable,
    ValidationError,
)
from src.db.models import (
    AdminStoreAssignment,
    AuditLog,
    Offer,
    Receipt,
    Submission,
    SupportMessage,
    SupportRequest,
    User,
    UserRole,
    WalletLedger,
)

REVIEW_ROLES = {"admin", "super_admin", "reviewer"}
TICKET_TO_DB = {"open": "OPEN", "pending": "IN_PROGRESS", "resolved": "RESOLVED", "closed": "CLOSED"}
DB_TO_TICKET = {
    "OPEN": "open",
    "IN_PROGRESS": "pending",
    "RESOLVED": "resolved",
    "CLOSED": "closed",
    "ANSWERED": "pending",
}


class SubmissionValidationError(ValidationError):
    status_code = 422
    code = "validation_error"


class SubmissionRejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=4, max_length=500)

    @field_validator("reason")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not (4 <= len(v) <= 500):
            raise ValueError("reason must be 4-500 characters")
        return v


class TicketCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str | None = Field(default=None, max_length=2000)
    body: str | None = Field(default=None, max_length=2000)


class TicketPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    assigned_to: str | None = None
    status: str | None = Field(default=None, pattern="^(open|pending|resolved|closed)$")


class TicketMessageIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not (1 <= len(v) <= 2000):
            raise ValueError("body must be 1-2000 characters")
        return v


def _roles(db: Session, user: User) -> set[str]:
    return set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())


def _is_reviewer(db: Session, user: User) -> bool:
    return bool(_roles(db, user) & REVIEW_ROLES)


def _is_super(db: Session, user: User) -> bool:
    return "super_admin" in _roles(db, user)


def _assigned_store_ids(db: Session, user: User) -> list[uuid.UUID] | None:
    if _is_super(db, user):
        return None
    return list(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == user.id)).all())


def _can_manage_store(db: Session, user: User, store_id: uuid.UUID | None) -> bool:
    if _is_super(db, user):
        return True
    allowed = _assigned_store_ids(db, user) or []
    return store_id is not None and store_id in allowed


def _reject(reason: str) -> SubmissionValidationError:
    return SubmissionValidationError("Submission validation failed.", reason=reason)


def _submission_out(row: Submission, *, image_url: str | None = None) -> dict[str, Any]:
    raw_purchase_date = row.purchase_date
    purchase_date_value = (
        raw_purchase_date.isoformat()
        if isinstance(raw_purchase_date, (date, datetime))
        else raw_purchase_date
    )
    return {
        "id": str(row.id),
        "user_id": str(row.user_id),
        "offer_id": str(row.offer_id) if row.offer_id else None,
        "merchant_name": row.merchant_name or "",
        "purchase_date": purchase_date_value,
        "total_cents": int(row.total_cents if row.total_cents is not None else row.amount_cents),
        "receipt_number": row.receipt_number or "",
        "card_last4": row.card_last4,
        "status": row.status,
        "rejection_reason": row.rejection_reason or row.reason,
        "image_url": image_url,
        "version": int(row.version or 1),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _ticket_out(row: SupportRequest) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "submission_id": str(row.submission_id) if row.submission_id else None,
        "subject": row.subject or row.message,
        "status": DB_TO_TICKET.get(str(row.status), str(row.status).lower()),
        "assigned_to": str(row.assigned_to) if row.assigned_to else None,
        "created_by": str(row.created_by or row.user_id),
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _message_out(row: SupportMessage) -> dict[str, Any]:
    return {
        "id": int(row.id),
        "ticket_id": str(row.support_request_id),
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


def _read_image(upload: UploadFile) -> tuple[bytes, str, str]:
    settings = get_settings()
    content = upload.file.read(settings.submission_image_max_bytes + 1)
    if len(content) > settings.submission_image_max_bytes:
        raise PayloadTooLarge("Submission image exceeds the size limit.")
    if not content:
        raise PayloadTooLarge("Submission image is empty.")
    content_type = detect_receipt_image_type(content)
    if content_type not in ("image/jpeg", "image/png", "image/webp"):
        raise PayloadTooLarge("Submission image must be a JPEG, PNG, or WebP file.")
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
    merchant_name: str,
    purchase_date: date,
    total_cents: int,
    receipt_number: str,
    card_last4: str | None,
    idempotency_key: str,
) -> tuple[Submission, bool]:
    key = idempotency_key.strip()
    if not key:
        raise SubmissionValidationError("Idempotency-Key is required.")
    existing = db.scalar(select(Submission).where(Submission.user_id == user.id, Submission.idempotency_key == key))
    if existing is not None:
        return existing, False
    settings = get_settings()
    now = datetime.now(UTC)
    merchant = merchant_name.strip()
    receipt_no = receipt_number.strip()
    if not (2 <= len(merchant) <= 80):
        raise _reject("invalid_merchant_name")
    if not (3 <= len(receipt_no) <= 40):
        raise _reject("invalid_receipt_number")
    if total_cents <= 0 or total_cents > 10_000_000:
        raise _reject("invalid_total_cents")
    if purchase_date > now.date():
        raise _reject("invalid_purchase_date")
    if card_last4 is not None and card_last4 != "" and not (len(card_last4) == 4 and card_last4.isdigit()):
        raise _reject("invalid_card_last4")
    content, content_type, suffix = _read_image(upload)

    offer = db.execute(
        select(Offer).where(Offer.id == offer_id, Offer.deleted_at.is_(None)).with_for_update()
    ).scalar_one_or_none()
    if offer is None:
        raise _reject("offer_not_found")
    if not offer.active:
        raise _reject("offer_inactive")
    if now < offer.starts_at or now > offer.ends_at:
        raise _reject("outside_offer_window")
    if not (offer.starts_at.date() <= purchase_date <= offer.ends_at.date()):
        raise _reject("purchase_date_outside_offer")
    if merchant.lower() != offer.merchant_name.strip().lower():
        raise _reject("merchant_name_mismatch")
    if total_cents < offer.min_purchase_cents:
        raise _reject("below_minimum_purchase")
    fingerprint = compute_fingerprint(merchant, purchase_date, total_cents, receipt_no, card_last4 or None)
    dup_receipt = db.scalar(
        select(Receipt.id).where(Receipt.fingerprint == fingerprint, Receipt.status != "REJECTED").limit(1)
    )
    dup_submission = db.scalar(
        select(Submission.id)
        .where(
            Submission.fingerprint == fingerprint,
            Submission.status.not_in(["rejected", "cancelled"]),
        )
        .limit(1)
    )
    if dup_receipt is not None or dup_submission is not None:
        raise _reject("duplicate_receipt")
    claim_count = (
        db.scalar(
            select(func.count())
            .select_from(Submission)
            .where(
                Submission.user_id == user.id,
                Submission.offer_id == offer.id,
                Submission.status.in_(["pending", "in_review", "approved"]),
            )
        )
        or 0
    )
    receipt_claim_count = (
        db.scalar(
            select(func.count())
            .select_from(Receipt)
            .where(
                Receipt.user_id == user.id,
                Receipt.offer_id == offer.id,
                Receipt.status.in_(["APPROVED", "PAID", "REVIEWING"]),
            )
        )
        or 0
    )
    if int(claim_count) + int(receipt_claim_count) >= offer.per_user_limit:
        raise _reject("user_limit_reached")
    if offer.reserved_cents + offer.spent_cents + offer.cashback_cents > offer.budget_cents:
        raise _reject("offer_budget_exhausted")

    try:
        check_rate_limit(
            db,
            action="submission_create",
            subject_kind="user",
            subject_id=str(user.id),
            limit=settings.receipt_submit_rate_limit,
            window_seconds=settings.receipt_submit_window_seconds,
            error_factory=lambda wait: RateLimited("Too many submissions.", retry_after_seconds=wait),
        )
    except RateLimited:
        raise

    submission_id = uuid.uuid4()
    storage = get_receipt_image_storage()
    storage_key = storage.save(content, suffix=suffix, subdir=f"submissions/{submission_id}")
    offer.reserved_cents += offer.cashback_cents
    try:
        row = Submission(
            id=submission_id,
            user_id=user.id,
            offer_id=offer.id,
            store_id=_offer_store_id(db, offer),
            amount_cents=total_cents,
            total_cents=total_cents,
            merchant_name=merchant,
            purchase_date=purchase_date,
            receipt_number=receipt_no,
            card_last4=card_last4 or None,
            fingerprint=fingerprint,
            cashback_cents=offer.cashback_cents,
            status="pending",
            version=1,
            metadata_json={},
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
                detail={"offer_id": str(row.offer_id), "total_cents": total_cents, "idempotency_key": key},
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
    raise Forbidden("You cannot access another user's submission.")


def get_submission(db: Session, user: User, submission_id: uuid.UUID) -> dict[str, Any]:
    row = _get_submission_for_actor(db, user, submission_id)
    return _submission_out(row)


def cancel_submission(db: Session, user: User, submission_id: uuid.UUID) -> Submission:
    row = db.execute(select(Submission).where(Submission.id == submission_id).with_for_update()).scalar_one_or_none()
    if row is None:
        raise NotFound("Submission not found.")
    if row.user_id != user.id:
        raise Forbidden("You cannot cancel another user's submission.")
    if row.status != "pending":
        raise SubmissionNotCancellable()
    offer = db.execute(select(Offer).where(Offer.id == row.offer_id).with_for_update()).scalar_one_or_none()
    if offer is not None and row.cashback_cents:
        offer.reserved_cents = max(0, offer.reserved_cents - row.cashback_cents)
    row.status = "cancelled"
    row.version = int(row.version or 1) + 1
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
    return row


def _review_submission(db: Session, actor: User, submission_id: uuid.UUID) -> Submission:
    row = db.execute(select(Submission).where(Submission.id == submission_id).with_for_update()).scalar_one_or_none()
    if row is None:
        raise NotFound("Submission not found.")
    if not (_is_super(db, actor) or _can_manage_store(db, actor, row.store_id)):
        raise Forbidden("Submission is outside your store scope.")
    if row.user_id == actor.id:
        raise Forbidden("You cannot review your own submission.")
    if row.status not in ("pending", "in_review"):
        raise Conflict("Submission is already final.")
    return row


def start_review(db: Session, actor: User, submission_id: uuid.UUID) -> Submission:
    row = _review_submission(db, actor, submission_id)
    if row.status != "pending":
        raise Conflict("Submission is not pending.")
    row.status = "in_review"
    row.version = int(row.version or 1) + 1
    db.flush()
    return row


def approve_submission(db: Session, actor: User, submission_id: uuid.UUID) -> Submission:
    row = _review_submission(db, actor, submission_id)
    now = datetime.now(UTC)
    offer = db.execute(select(Offer).where(Offer.id == row.offer_id).with_for_update()).scalar_one_or_none()
    if offer is not None and row.cashback_cents:
        offer.reserved_cents = max(0, offer.reserved_cents - row.cashback_cents)
        offer.spent_cents += row.cashback_cents
    existing_ledger = db.scalar(select(WalletLedger.id).where(WalletLedger.reference_key == f"submission:{row.id}"))
    if existing_ledger is None and row.cashback_cents > 0:
        db.add(
            WalletLedger(
                user_id=row.user_id,
                store_id=row.store_id,
                entry_type="RECEIPT_CASHBACK",
                amount_cents=row.cashback_cents,
                source_id=row.id,
                reference_key=f"submission:{row.id}",
                description=f"{row.merchant_name or 'Receipt'} cashback",
            )
        )
    row.status = "approved"
    row.rejection_reason = None
    row.reason = None
    row.reviewed_by = actor.id
    row.reviewed_at = now
    row.version = int(row.version or 1) + 1
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=row.store_id,
            actor_kind="admin",
            action="submission.approve",
            entity_type="submission",
            entity_id=str(row.id),
            detail={"status": "approved", "cashback_cents": int(row.cashback_cents)},
        )
    )
    return row


def reject_submission(db: Session, actor: User, submission_id: uuid.UUID, reason: str) -> Submission:
    row = _review_submission(db, actor, submission_id)
    now = datetime.now(UTC)
    offer = db.execute(select(Offer).where(Offer.id == row.offer_id).with_for_update()).scalar_one_or_none()
    if offer is not None and row.cashback_cents:
        offer.reserved_cents = max(0, offer.reserved_cents - row.cashback_cents)
    row.status = "rejected"
    row.rejection_reason = reason
    row.reason = reason
    row.reviewed_by = actor.id
    row.reviewed_at = now
    row.version = int(row.version or 1) + 1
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
    return row


def list_admin_submissions(
    db: Session, actor: User, *, status: str | None, page: int, page_size: int
) -> dict[str, Any]:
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
    if row is None:
        raise NotFound("Ticket not found.")
    return row


def _is_owner(row: SupportRequest, user: User) -> bool:
    return row.user_id == user.id


def _ticket_visibility(db: Session, user: User, row: SupportRequest) -> tuple[bool, bool]:
    """Return (can_view, can_manage_status)."""
    roles = _roles(db, user)
    if "super_admin" in roles:
        return True, True
    if _is_owner(row, user):
        return True, False
    if not (roles & REVIEW_ROLES):
        return False, False
    if row.store_id is not None and row.store_id not in (_assigned_store_ids(db, user) or []):
        return False, False
    if "reviewer" in roles:
        return True, True
    # admin/agent can see unassigned or own-assigned tickets in scope
    if row.assigned_to is None or row.assigned_to == user.id:
        return True, row.assigned_to == user.id
    return False, False


def create_ticket_for_submission(
    db: Session, user: User, submission_id: uuid.UUID, first_message: str | None
) -> tuple[dict[str, Any], bool]:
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
    subject = f"Submission {sub.receipt_number or sub.id}"
    row = SupportRequest(
        user_id=sub.user_id,
        topic="OTHER",
        message=subject,
        subject=subject,
        status="OPEN",
        submission_id=sub.id,
        store_id=sub.store_id,
        created_by=user.id,
    )
    db.add(row)
    db.flush()
    if first_message is not None:
        text = first_message.strip()
        if not (1 <= len(text) <= 2000):
            raise SubmissionValidationError("First message must be 1-2000 characters.")
        role = "customer"
        if user.id != sub.user_id:
            roles = _roles(db, user)
            if "super_admin" in roles:
                role = "super_admin"
            elif "reviewer" in roles:
                role = "reviewer"
            elif "admin" in roles:
                role = "agent"
        db.add(
            SupportMessage(
                support_request_id=row.id, sender_id=user.id, sender_role=role, body=text
            )
        )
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
    is_staff = bool(roles & REVIEW_ROLES)
    if not is_staff and user.account_type not in ("shopper", "retailer"):
        raise Forbidden("Not allowed to list tickets.")
    stmt = select(SupportRequest).order_by(SupportRequest.created_at.desc())
    if not is_staff:
        stmt = stmt.where(SupportRequest.user_id == user.id)
    elif "super_admin" not in roles:
        allowed = _assigned_store_ids(db, user) or []
        if not allowed:
            return {"items": [], "page": page, "page_size": page_size, "total": 0}
        stmt = stmt.where(SupportRequest.store_id.in_(allowed))
        if "reviewer" not in roles:
            stmt = stmt.where(
                or_(SupportRequest.assigned_to.is_(None), SupportRequest.assigned_to == user.id)
            )
    if assigned_to:
        if assigned_to == "me":
            stmt = stmt.where(SupportRequest.assigned_to == user.id)
        elif is_staff:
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
    can_view, _ = _ticket_visibility(db, user, row)
    if not can_view:
        raise Forbidden("You do not have access to this ticket.")
    return _ticket_out(row)


def _parse_assigned_to(db: Session, actor: User, raw: str | None, current: uuid.UUID | None) -> uuid.UUID | None:
    roles = _roles(db, actor)
    is_super = "super_admin" in roles
    if raw is None:
        if current is None:
            return None
        if not is_super:
            raise Forbidden("Only Super Admin may unassign tickets.")
        return None
    target_id = actor.id if raw == "me" else None
    if target_id is None:
        try:
            target_id = uuid.UUID(raw)
        except ValueError as exc:
            raise SubmissionValidationError("assigned_to must be a UUID or 'me'.") from exc
    if not is_super and target_id != actor.id:
        raise Forbidden("Only Super Admin may assign tickets to another user.")
    target = db.get(User, target_id)
    if target is None or target.deleted_at is not None:
        raise NotFound("Assigned agent not found.")
    if not (_roles(db, target) & REVIEW_ROLES):
        raise SubmissionValidationError("assigned_to must be an admin/reviewer account.")
    return target.id


def patch_ticket(db: Session, user: User, ticket_id: uuid.UUID, body: TicketPatchIn) -> dict[str, Any]:
    row = _ticket_get(db, ticket_id)
    roles = _roles(db, user)
    is_super = "super_admin" in roles
    can_view, can_manage = _ticket_visibility(db, user, row)
    if not can_view or not (roles & REVIEW_ROLES):
        raise Forbidden("Customers cannot update tickets.")
    data = body.model_dump(exclude_unset=True)
    updating_assign = "assigned_to" in data
    updating_status = "status" in data and data["status"] is not None
    if updating_assign:
        new_assigned = _parse_assigned_to(db, user, data["assigned_to"], row.assigned_to)
    else:
        new_assigned = row.assigned_to
    if not is_super and "reviewer" not in roles and not updating_assign and row.assigned_to != user.id:
        raise Forbidden("Only the assigned agent or reviewer may update this ticket.")
    if updating_status:
        if not is_super and "reviewer" not in roles and new_assigned != user.id:
            raise Forbidden("Only the assigned agent or reviewer may update status.")
        current = DB_TO_TICKET.get(str(row.status), str(row.status).lower())
        allowed = {
            "open": {"pending", "resolved"},
            "pending": {"open", "resolved"},
            "resolved": {"open", "closed"},
            "closed": set(),
        }
        if data["status"] not in allowed.get(current, set()):
            raise Conflict("Ticket status transition is not allowed.")
    if updating_assign:
        row.assigned_to = new_assigned
    if updating_status:
        row.status = TICKET_TO_DB[data["status"]]
    row.updated_at = datetime.now(UTC)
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
    roles = _roles(db, user)
    if _is_owner(row, user) or "super_admin" in roles:
        return True
    if not (roles & REVIEW_ROLES):
        return False
    if row.store_id is not None and row.store_id not in (_assigned_store_ids(db, user) or []):
        return False
    if "reviewer" in roles:
        return True
    return row.assigned_to == user.id


def list_messages(db: Session, user: User, ticket_id: uuid.UUID, *, after: int | None) -> list[dict[str, Any]]:
    row = _ticket_get(db, ticket_id)
    if not _message_access(db, user, row):
        raise Forbidden("You do not have access to this ticket.")
    stmt = (
        select(SupportMessage)
        .where(SupportMessage.support_request_id == row.id)
        .order_by(SupportMessage.id.asc())
    )
    if after is not None:
        stmt = stmt.where(SupportMessage.id > after)
    return [_message_out(m) for m in db.scalars(stmt).all()]


def create_message(db: Session, user: User, ticket_id: uuid.UUID, body: TicketMessageIn) -> dict[str, Any]:
    row = _ticket_get(db, ticket_id)
    if not _message_access(db, user, row):
        raise Forbidden("You do not have access to this ticket.")
    if str(row.status) == "CLOSED":
        raise Conflict("Ticket is closed.")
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
    elif "reviewer" in roles:
        sender_role = "reviewer"
    elif "admin" in roles:
        sender_role = "agent"
    else:
        sender_role = "customer"
    msg = SupportMessage(
        support_request_id=row.id, sender_id=user.id, sender_role=sender_role, body=body.body
    )
    db.add(msg)
    db.flush()
    return _message_out(msg)


def submission_image_path(db: Session, user: User, submission_id: uuid.UUID) -> tuple[Any, str]:
    row = _get_submission_for_actor(db, user, submission_id)
    if not row.image_storage_key:
        raise NotFound("Submission image not found.")
    storage = get_receipt_image_storage()
    return storage.path_for(row.image_storage_key), row.image_content_type or "application/octet-stream"
