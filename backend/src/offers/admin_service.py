"""Admin offer CRUD: store-scoped, optimistic versioning, soft delete, audit."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.core.errors import Conflict, Forbidden, NotFound, OfferVersionConflict, ValidationError
from src.db.models import (
    AdminStoreAssignment,
    AuditLog,
    Offer,
    Receipt,
    Submission,
    User,
    UserRole,
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AdminOfferCreateIn(_StrictModel):
    title: str = Field(min_length=3, max_length=120)
    retailer: str = Field(min_length=2, max_length=120)
    category: str = Field(min_length=2, max_length=40)
    cashback_cents: int = Field(gt=0, le=5000)
    budget_cents: int = Field(gt=0)
    end_date: str | None = Field(default=None, max_length=10)
    status: str = Field(default="active", pattern="^(active|inactive)$")

    @field_validator("title", "retailer", "category", "end_date")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v

    @field_validator("title")
    @classmethod
    def _title_len(cls, v: str) -> str:
        if not (3 <= len(v) <= 120):
            raise ValueError("title must be 3-120 characters")
        return v

    @field_validator("category")
    @classmethod
    def _category_len(cls, v: str) -> str:
        if not (2 <= len(v) <= 40):
            raise ValueError("category must be 2-40 characters")
        return v


class AdminOfferUpdateIn(_StrictModel):
    title: str | None = Field(default=None, min_length=3, max_length=120)
    retailer: str | None = Field(default=None, min_length=2, max_length=120)
    category: str | None = Field(default=None, min_length=2, max_length=40)
    cashback_cents: int | None = Field(default=None, gt=0, le=5000)
    budget_cents: int | None = Field(default=None, gt=0)
    end_date: str | None = Field(default=None, max_length=10)
    status: str | None = Field(default=None, pattern="^(active|inactive)$")
    version: int = Field(ge=1)

    @field_validator("title", "retailer", "category", "end_date")
    @classmethod
    def _strip(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v

    @field_validator("title")
    @classmethod
    def _title_len(cls, v: str | None) -> str | None:
        if v is not None and not (3 <= len(v) <= 120):
            raise ValueError("title must be 3-120 characters")
        return v

    @field_validator("category")
    @classmethod
    def _category_len(cls, v: str | None) -> str | None:
        if v is not None and not (2 <= len(v) <= 40):
            raise ValueError("category must be 2-40 characters")
        return v


def _roles(db: Session, user: User) -> set[str]:
    return set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())


def _is_super(db: Session, user: User) -> bool:
    return "super_admin" in _roles(db, user)


def _assigned_store_ids(db: Session, user: User) -> list[uuid.UUID] | None:
    if _is_super(db, user):
        return None
    return list(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == user.id)).all())


def _in_scope(db: Session, user: User, offer: Offer) -> bool:
    allowed = _assigned_store_ids(db, user)
    if allowed is None:
        return True
    if not allowed:
        return False
    if offer.store_id is not None and offer.store_id in allowed:
        return True
    if offer.owner_id is not None:
        owner = db.get(User, offer.owner_id)
        return owner is not None and owner.store_id in allowed
    return False


def _resolve_retailer_and_store(db: Session, user: User, retailer_name: str) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    allowed = _assigned_store_ids(db, user)
    stmt = select(User).where(
        User.account_type == "retailer",
        or_(
            func.lower(User.business_name) == retailer_name.lower(),
            func.lower(User.full_name) == retailer_name.lower(),
        ),
    )
    if allowed is not None:
        if not allowed:
            raise Forbidden("No store is assigned to this admin.")
        stmt = stmt.where(User.store_id.in_(allowed))
    candidates = db.scalars(stmt.order_by(User.created_at.asc())).all()
    if candidates:
        owner = candidates[0]
        return owner.id, owner.store_id
    if allowed is None:
        return None, None
    if len(allowed) == 1:
        return None, allowed[0]
    raise ValidationError("Could not resolve retailer/store for this offer; supply a retailer belonging to an assigned store.")


def _parse_end_date(value: str | None) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("end_date must be YYYY-MM-DD.") from exc
    return datetime.combine(parsed, time(23, 59, 59), tzinfo=UTC)


def _offer_status(offer: Offer, now: datetime) -> str:
    if not offer.active:
        return "inactive"
    if offer.ends_at <= now:
        return "expired"
    if offer.starts_at > now:
        return "pending"
    return "active"


def offer_row(db: Session, offer: Offer) -> dict:
    owner = db.get(User, offer.owner_id) if offer.owner_id else None
    retailer_name = (
        (owner.business_name or owner.full_name)
        if owner is not None and (owner.business_name or owner.full_name)
        else offer.merchant_name
    )
    claims = (
        db.scalar(
            select(func.count())
            .select_from(Receipt)
            .where(Receipt.offer_id == offer.id, Receipt.status.in_(["APPROVED", "PAID"]))
        )
        or 0
    )
    now = datetime.now(UTC)
    status = _offer_status(offer, now)
    cashback = int(offer.cashback_cents)
    budget = int(offer.budget_cents)
    spent = int(offer.spent_cents)
    return {
        "id": str(offer.id),
        "title": offer.title,
        "retailer": retailer_name,
        "category": offer.category,
        "cashbackCents": cashback,
        "budgetCents": budget,
        "spentCents": spent,
        "claims": int(claims),
        "status": status,
        "ends": offer.ends_at.strftime("%d %b %Y"),
        "version": int(offer.version or 1),
        # snake_case aliases matching the handoff contract
        "cashback_cents": cashback,
        "budget_cents": budget,
        "spent_cents": spent,
    }


def _audit_offer(db: Session, actor: User, action: str, offer: Offer, detail: dict) -> None:
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=offer.store_id,
            actor_kind="admin",
            action=action,
            entity_type="offer",
            entity_id=str(offer.id),
            detail=detail,
        )
    )


def list_offers(
    db: Session,
    actor: User,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    status: str | None = None,
    sort_by: str | None = None,
    sort_order: str | None = None,
) -> dict:
    stmt = select(Offer).where(Offer.deleted_at.is_(None))
    allowed = _assigned_store_ids(db, actor)
    if allowed is not None:
        if not allowed:
            return {"items": [], "page": page, "page_size": page_size, "total": 0}
        owner_ids = select(User.id).where(User.store_id.in_(allowed))
        stmt = stmt.where(or_(Offer.store_id.in_(allowed), Offer.owner_id.in_(owner_ids)))
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Offer.title.ilike(like),
                Offer.merchant_name.ilike(like),
                Offer.category.ilike(like),
            )
        )
    rows = list(db.scalars(stmt.order_by(Offer.ends_at.asc(), Offer.id.asc())).all())
    items = [offer_row(db, o) for o in rows]
    if status:
        wanted = status.strip().lower()
        items = [item for item in items if item["status"] == wanted]
    sort_key = (sort_by or "ends").strip()
    aliases = {
        "cashbackCents": "cashback_cents",
        "budgetCents": "budget_cents",
        "spentCents": "spent_cents",
        "ends_at": "ends",
        "end_date": "ends",
    }
    sort_key = aliases.get(sort_key, sort_key)
    sort_fields = {
        "cashback_cents",
        "budget_cents",
        "spent_cents",
        "title",
        "retailer",
        "category",
        "status",
        "ends",
        "version",
    }
    if sort_key not in sort_fields:
        sort_key = "ends"
    reverse = (sort_order or "asc").lower() == "desc"

    def _sort_value(item: dict) -> str:
        value = item.get(sort_key)
        if isinstance(value, str):
            return value.lower()
        if isinstance(value, int):
            return f"{value:020d}"
        return ""

    items.sort(key=_sort_value, reverse=reverse)
    total = len(items)
    start = (page - 1) * page_size
    return {"items": items[start : start + page_size], "page": page, "page_size": page_size, "total": total}


def get_offer(db: Session, actor: User, offer_id: uuid.UUID) -> dict:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound("Offer not found.")
    if not _in_scope(db, actor, offer):
        raise Forbidden("Offer is outside your store scope.")
    return offer_row(db, offer)


def create_offer(db: Session, actor: User, body: AdminOfferCreateIn) -> dict:
    if body.budget_cents < body.cashback_cents:
        raise ValidationError("Budget must cover the cashback amount.")
    now = datetime.now(UTC)
    end_at = _parse_end_date(body.end_date)
    if end_at is None:
        end_at = now + timedelta(days=365)
    if end_at <= now:
        raise ValidationError("end_date must be in the future.")
    owner_id, store_id = _resolve_retailer_and_store(db, actor, body.retailer)
    offer = Offer(
        owner_id=owner_id,
        store_id=store_id,
        merchant_name=body.retailer,
        title=body.title,
        description=body.title,
        category=body.category,
        cashback_cents=body.cashback_cents,
        budget_cents=body.budget_cents,
        min_purchase_cents=0,
        per_user_limit=1,
        starts_at=now,
        ends_at=end_at,
        active=body.status == "active",
        version=1,
    )
    db.add(offer)
    db.flush()
    _audit_offer(db, actor, "admin.offer.create", offer, {"offer_id": str(offer.id), "title": offer.title, "version": 1})
    return offer_row(db, offer)


def update_offer(db: Session, actor: User, offer_id: uuid.UUID, body: AdminOfferUpdateIn) -> dict:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound("Offer not found.")
    if not _in_scope(db, actor, offer):
        raise Forbidden("Offer is outside your store scope.")
    if int(offer.version or 1) != body.version:
        raise OfferVersionConflict(offer_row(db, offer))
    data = body.model_dump(exclude_unset=True)
    if "retailer" in data and data["retailer"] is not None:
        owner_id, store_id = _resolve_retailer_and_store(db, actor, data["retailer"])
        offer.owner_id = owner_id
        if store_id is not None:
            offer.store_id = store_id
        offer.merchant_name = data["retailer"]
    if "title" in data and data["title"] is not None:
        offer.title = data["title"]
        if not offer.description:
            offer.description = data["title"]
    if "category" in data and data["category"] is not None:
        offer.category = data["category"]
    if "cashback_cents" in data and data["cashback_cents"] is not None:
        offer.cashback_cents = data["cashback_cents"]
    if "budget_cents" in data and data["budget_cents"] is not None:
        if data["budget_cents"] < offer.cashback_cents:
            raise ValidationError("Budget must cover the cashback amount.")
        if data["budget_cents"] < offer.reserved_cents + offer.spent_cents:
            raise ValidationError("Budget cannot be lower than reserved + spent.")
        offer.budget_cents = data["budget_cents"]
    if offer.budget_cents < offer.cashback_cents:
        raise ValidationError("Budget must cover the cashback amount.")
    if "end_date" in data and data["end_date"]:
        end_at = _parse_end_date(data["end_date"])
        if end_at is None or end_at <= offer.starts_at:
            raise ValidationError("end_date must be after starts_at.")
        offer.ends_at = end_at
    if "status" in data and data["status"] is not None:
        offer.active = data["status"] == "active"
    offer.version = int(offer.version or 1) + 1
    db.flush()
    _audit_offer(
        db,
        actor,
        "admin.offer.update",
        offer,
        {"offer_id": str(offer.id), "version": offer.version, "fields": sorted(data.keys())},
    )
    return offer_row(db, offer)


def delete_offer(db: Session, actor: User, offer_id: uuid.UUID) -> dict:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        if offer is not None and offer.deleted_at is not None:
            raise Conflict("Offer is already deleted.")
        raise NotFound("Offer not found.")
    if not _in_scope(db, actor, offer):
        raise Forbidden("Offer is outside your store scope.")
    open_receipt = db.scalar(
        select(Receipt.id).where(Receipt.offer_id == offer.id, Receipt.status.in_(["SUBMITTED", "REVIEWING"])).limit(1)
    )
    open_submission = db.scalar(
        select(Submission.id).where(Submission.offer_id == offer.id, Submission.status.in_(["pending", "in_review"])).limit(1)
    )
    if open_receipt is not None or open_submission is not None:
        raise Conflict("Offer has open claims/submissions and cannot be deleted.")
    now = datetime.now(UTC)
    offer.deleted_at = now
    offer.version = int(offer.version or 1) + 1
    db.flush()
    _audit_offer(
        db,
        actor,
        "admin.offer.delete",
        offer,
        {"offer_id": str(offer.id), "deleted_at": now.isoformat(), "version": offer.version},
    )
    return {"id": str(offer.id), "deleted": True, "version": offer.version}
