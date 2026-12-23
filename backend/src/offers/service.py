from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.errors import Forbidden, NotFound, OfferHasClaims, OfferVersionConflict, ValidationError
from src.db.models import AdminStoreAssignment, AuditLog, Offer, OfferActivation, Receipt, Submission, User, UserRole

CATEGORIES = {
    "grocery",
    "dining",
    "retail",
    "outdoors",
    "health",
    "fuel",
    "electronics",
    "other",
}

RETAILER_EDITABLE = {"title", "description", "merchant_address", "budget_cents", "ends_at", "active"}


class OfferCreateIn(BaseModel):
    merchant_name: str = Field(min_length=2, max_length=80)
    merchant_address: str | None = Field(default=None, max_length=140)
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=2000)
    category: str = Field(max_length=40)
    cashback_cents: int = Field(gt=0, le=5000)
    budget_cents: int = Field(gt=0)
    min_purchase_cents: int = Field(default=0, ge=0, le=10_000_000)
    per_user_limit: int = Field(default=1, ge=1, le=100)
    starts_at: datetime | None = None
    ends_at: datetime

    @field_validator("merchant_name", "merchant_address", "title", "description")
    @classmethod
    def strip(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v

    @field_validator("category")
    @classmethod
    def valid_category(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in CATEGORIES:
            raise ValueError(f"category must be one of: {sorted(CATEGORIES)}")
        return v

    @field_validator("merchant_address")
    @classmethod
    def address_len(cls, v: str | None) -> str | None:
        if v is not None and v != "" and not (5 <= len(v) <= 140):
            raise ValueError("merchant_address must be 5-140 characters")
        return v or None


class OfferUpdateIn(BaseModel):
    """Field allow-list — cashback and merchant name are frozen after creation."""

    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, min_length=1, max_length=2000)
    merchant_address: str | None = Field(default=None, max_length=140)
    budget_cents: int | None = Field(default=None, gt=0)
    ends_at: datetime | None = None
    active: bool | None = None


class OfferOut(BaseModel):
    id: uuid.UUID
    merchant_name: str
    merchant_address: str | None
    title: str
    description: str
    category: str
    cashback_cents: int
    budget_cents: int
    spent_cents: int
    min_purchase_cents: int
    per_user_limit: int
    starts_at: datetime
    ends_at: datetime
    active: bool
    version: int = 1

    model_config = {"from_attributes": True}


class RetailerOfferOut(OfferOut):
    reserved_cents: int
    owner_id: uuid.UUID | None


class OfferActivationOut(BaseModel):
    id: uuid.UUID
    offer_id: uuid.UUID
    created_at: datetime

    model_config = {"from_attributes": True}


def _available(offer: Offer) -> bool:
    now = datetime.now(UTC)
    return offer.active and offer.ends_at > now and offer.reserved_cents + offer.spent_cents < offer.budget_cents


def list_public_offers(
    db: Session,
    *,
    page: int,
    page_size: int,
    category: str | None,
    q: str | None,
    sort: str,
) -> dict:
    now = datetime.now(UTC)
    stmt = select(Offer).where(
        Offer.deleted_at.is_(None),
        Offer.active.is_(True),
        Offer.ends_at > now,
        Offer.reserved_cents + Offer.spent_cents < Offer.budget_cents,
    )
    if category:
        stmt = stmt.where(Offer.category == category.lower())
    if q:
        like = f"%{q.strip()}%"
        stmt = stmt.where(Offer.merchant_name.ilike(like) | Offer.title.ilike(like))
    if sort == "cashback":
        stmt = stmt.order_by(Offer.cashback_cents.desc())
    elif sort == "newest":
        stmt = stmt.order_by(Offer.created_at.desc())
    else:
        stmt = stmt.order_by(Offer.ends_at.asc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [OfferOut.model_validate(o) for o in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


def get_public_offer(db: Session, offer_id: uuid.UUID, user: User) -> Offer:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound()
    if not _available(offer) and offer.owner_id != user.id:
        raise NotFound()
    return offer


def create_offer(db: Session, owner: User, body: OfferCreateIn) -> Offer:
    if body.budget_cents < body.cashback_cents:
        raise ValidationError("Budget must cover the cashback amount.")
    starts_at = body.starts_at or datetime.now(UTC)
    if body.ends_at <= starts_at:
        raise ValidationError("ends_at must be after starts_at.")
    offer = Offer(
        owner_id=owner.id,
        store_id=owner.store_id,
        merchant_name=body.merchant_name,
        merchant_address=body.merchant_address,
        title=body.title,
        description=body.description,
        category=body.category,
        cashback_cents=body.cashback_cents,
        budget_cents=body.budget_cents,
        min_purchase_cents=body.min_purchase_cents,
        per_user_limit=body.per_user_limit,
        starts_at=starts_at,
        ends_at=body.ends_at,
        version=1,
    )
    db.add(offer)
    db.flush()
    return offer


def update_offer(db: Session, owner: User, offer_id: uuid.UUID, body: OfferUpdateIn) -> Offer:
    offer = db.scalar(
        select(Offer).where(Offer.id == offer_id, Offer.owner_id == owner.id, Offer.deleted_at.is_(None))
    )
    if offer is None:
        raise NotFound()
    data = body.model_dump(exclude_unset=True)
    if "budget_cents" in data and data["budget_cents"] is not None:
        if data["budget_cents"] < offer.reserved_cents + offer.spent_cents:
            raise ValidationError("Budget cannot be lower than reserved + spent.")
        offer.budget_cents = data["budget_cents"]
    if "ends_at" in data and data["ends_at"] is not None:
        if data["ends_at"] <= offer.starts_at:
            raise ValidationError("ends_at must be after starts_at.")
        offer.ends_at = data["ends_at"]
    for field in ("title", "description", "active"):
        if field in data and data[field] is not None:
            setattr(offer, field, data[field])
    if "merchant_address" in data:
        # explicit null/empty clears the address
        setattr(offer, "merchant_address", data["merchant_address"] or None)
    offer.version = int(offer.version or 1) + 1
    db.flush()
    return offer


def list_retailer_offers(db: Session, owner: User) -> list[RetailerOfferOut]:
    rows = db.scalars(
        select(Offer).where(Offer.owner_id == owner.id, Offer.deleted_at.is_(None)).order_by(Offer.created_at.desc())
    ).all()
    return [RetailerOfferOut.model_validate(o) for o in rows]


def retailer_claim_stats(db: Session, owner: User) -> list[dict]:
    rows = db.execute(
        select(
            Receipt.offer_id,
            func.count().label("claims"),
            func.sum(func.cast(Receipt.status.in_(["APPROVED", "PAID"]), __import__("sqlalchemy").Integer)).label("approved"),
            func.sum(func.cast(Receipt.status == "REJECTED", __import__("sqlalchemy").Integer)).label("rejected"),
            func.coalesce(
                func.sum(
                    func.cast(Receipt.status.in_(["APPROVED", "PAID"]), __import__("sqlalchemy").Integer)
                    * Receipt.cashback_cents
                ),
                0,
            ).label("approved_total_cents"),
        )
        .join(Offer, Offer.id == Receipt.offer_id)
        .where(Offer.owner_id == owner.id)
        .group_by(Receipt.offer_id)
    ).all()
    return [
        {
            "offer_id": r.offer_id,
            "claims": r.claims,
            "approved": int(r.approved or 0),
            "rejected": int(r.rejected or 0),
            "approved_total_cents": int(r.approved_total_cents or 0),
        }
        for r in rows
    ]


def activate_offer(db: Session, user: User, offer_id: uuid.UUID) -> OfferActivation:
    """Record shopper intent to activate an offer. Idempotent; no cashback,
    ledger entry, budget reservation, or counter change."""
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound()
    if not _available(offer):
        raise ValidationError("Offer is not currently available.")
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"account:{user.id}"})  # serialize vs account deletion
    existing = db.scalar(
        select(OfferActivation).where(OfferActivation.user_id == user.id, OfferActivation.offer_id == offer_id)
    )
    if existing is not None:
        return existing  # idempotent; never create a second activation
    activation = OfferActivation(user_id=user.id, offer_id=offer_id)
    db.add(activation)
    try:
        db.flush()
    except IntegrityError:
        # Concurrent activation won the unique race; idempotent replay.
        db.rollback()
        db.begin()
        existing = db.scalar(
            select(OfferActivation).where(OfferActivation.user_id == user.id, OfferActivation.offer_id == offer_id)
        )
        if existing is not None:
            return existing
        raise
    return activation


def list_offer_activations(db: Session, user: User, *, page: int, page_size: int) -> dict:
    stmt = select(OfferActivation).where(OfferActivation.user_id == user.id).order_by(OfferActivation.created_at.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": [OfferActivationOut.model_validate(r) for r in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


class OfferCrudValidationError(ValidationError):
    status_code = 422
    code = "validation_error"


class OfferCrudUpdateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    merchant_name: str | None = Field(default=None, min_length=2, max_length=80)
    merchant_address: str | None = Field(default=None, max_length=140)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, min_length=1, max_length=2000)
    category: str | None = Field(default=None, min_length=2, max_length=40)
    cashback_cents: int | None = Field(default=None, gt=0, le=5000)
    budget_cents: int | None = Field(default=None, gt=0)
    min_purchase_cents: int | None = Field(default=None, ge=0, le=10_000_000)
    per_user_limit: int | None = Field(default=None, ge=1, le=100)
    ends_at: datetime | None = None
    active: bool | None = None
    version: int = Field(ge=1)

    @field_validator("merchant_name", "merchant_address", "title", "description", "category")
    @classmethod
    def _strip_fields(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v


def _user_roles(db: Session, user: User) -> set[str]:
    return set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())


def _assigned_store_ids(db: Session, user: User) -> list[uuid.UUID] | None:
    if "super_admin" in _user_roles(db, user):
        return None
    return list(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == user.id)).all())


def _offer_visible_to(db: Session, user: User, offer: Offer) -> bool:
    roles = _user_roles(db, user)
    if "super_admin" in roles:
        return True
    if "retailer" in roles:
        return offer.owner_id == user.id
    allowed = _assigned_store_ids(db, user)
    if allowed is None:
        return True
    if not allowed:
        return False
    if offer.store_id in allowed:
        return True
    if offer.owner_id is not None:
        owner = db.get(User, offer.owner_id)
        return owner is not None and owner.store_id in allowed
    return False


def _crud_status(offer: Offer, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    if offer.ends_at <= now:
        return "ended"
    if not offer.active:
        return "paused"
    return "active"


def crud_offer_out(offer: Offer) -> dict:
    data = RetailerOfferOut.model_validate(offer).model_dump(mode="json")
    data["status"] = _crud_status(offer)
    data["version"] = int(offer.version or 1)
    return data


def list_offers_crud(
    db: Session,
    user: User,
    *,
    page: int,
    limit: int,
    search: str | None,
    status: str | None,
) -> dict:
    roles = _user_roles(db, user)
    stmt = select(Offer).where(Offer.deleted_at.is_(None))
    if "retailer" in roles:
        stmt = stmt.where(Offer.owner_id == user.id)
    elif "super_admin" not in roles:
        allowed = _assigned_store_ids(db, user) or []
        if not allowed:
            return {"items": [], "page": page, "page_size": limit, "total": 0}
        owner_ids = select(User.id).where(User.store_id.in_(allowed))
        stmt = stmt.where(or_(Offer.store_id.in_(allowed), Offer.owner_id.in_(owner_ids)))
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(or_(Offer.title.ilike(like), Offer.merchant_name.ilike(like)))
    rows = list(db.scalars(stmt.order_by(Offer.created_at.desc())).all())
    instruments = [crud_offer_out(o) for o in rows]
    if status:
        instruments = [item for item in instruments if item["status"] == status]
    total = len(instruments)
    start = (page - 1) * limit
    return {"items": instruments[start : start + limit], "page": page, "page_size": limit, "total": total}


def get_offer_crud(db: Session, user: User, offer_id: uuid.UUID) -> dict:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound("Offer not found.")
    if not _offer_visible_to(db, user, offer):
        raise Forbidden("Offer is outside your store scope.")
    return crud_offer_out(offer)


def create_offer_crud(db: Session, user: User, body: OfferCreateIn) -> dict:
    offer = create_offer(db, user, body)
    roles = _user_roles(db, user)
    if "retailer" not in roles:
        offer.owner_id = None
        allowed = _assigned_store_ids(db, user) or []
        offer.store_id = allowed[0] if len(allowed) == 1 else None
        db.flush()
    db.add(
        AuditLog(
            actor_user_id=user.id,
            store_id=offer.store_id,
            actor_kind="admin",
            action="offer.create",
            entity_type="offer",
            entity_id=str(offer.id),
            detail={"version": int(offer.version or 1)},
        )
    )
    return crud_offer_out(offer)


def update_offer_crud(db: Session, user: User, offer_id: uuid.UUID, body: OfferCrudUpdateIn) -> dict:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound("Offer not found.")
    if not _offer_visible_to(db, user, offer):
        raise Forbidden("Offer is outside your store scope.")
    if int(offer.version or 1) != body.version:
        raise OfferVersionConflict(crud_offer_out(offer))
    data = body.model_dump(exclude_unset=True)
    data.pop("version", None)
    has_claims = bool(
        db.scalar(select(Receipt.id).where(Receipt.offer_id == offer.id).limit(1))
        or db.scalar(select(Submission.id).where(Submission.offer_id == offer.id).limit(1))
    )
    frozen = {"cashback_cents", "min_purchase_cents", "per_user_limit", "merchant_name", "category"}
    if has_claims:
        for field in frozen:
            if field in data and data[field] is not None and data[field] != getattr(offer, field):
                raise OfferCrudValidationError(f"{field} cannot change once claims exist.")
    if "budget_cents" in data and data["budget_cents"] is not None:
        if data["budget_cents"] < offer.reserved_cents + offer.spent_cents:
            raise OfferCrudValidationError("Budget cannot be lower than reserved + spent.")
        offer.budget_cents = data["budget_cents"]
    if "cashback_cents" in data and data["cashback_cents"] is not None:
        offer.cashback_cents = data["cashback_cents"]
    if offer.budget_cents < offer.cashback_cents:
        raise OfferCrudValidationError("Budget must cover the cashback amount.")
    if "ends_at" in data and data["ends_at"] is not None:
        ends_at = data["ends_at"]
        if ends_at.tzinfo is None:
            ends_at = ends_at.replace(tzinfo=UTC)
        if ends_at <= offer.starts_at:
            raise OfferCrudValidationError("ends_at must be after starts_at.")
        offer.ends_at = ends_at
    for field in (
        "merchant_name",
        "merchant_address",
        "title",
        "description",
        "category",
        "min_purchase_cents",
        "per_user_limit",
        "active",
    ):
        if field in data:
            value = data[field]
            if field == "merchant_address" and value == "":
                value = None
            if value is not None or field == "merchant_address":
                setattr(offer, field, value)
    offer.version = int(offer.version or 1) + 1
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=user.id,
            store_id=offer.store_id,
            actor_kind="admin",
            action="offer.update",
            entity_type="offer",
            entity_id=str(offer.id),
            detail={"version": offer.version, "fields": sorted(data.keys())},
        )
    )
    return crud_offer_out(offer)


def delete_offer_crud(db: Session, user: User, offer_id: uuid.UUID) -> None:
    offer = db.get(Offer, offer_id)
    if offer is None or offer.deleted_at is not None:
        raise NotFound("Offer not found.")
    if not _offer_visible_to(db, user, offer):
        raise Forbidden("Offer is outside your store scope.")
    has_claim = db.scalar(select(Receipt.id).where(Receipt.offer_id == offer.id).limit(1)) or db.scalar(
        select(Submission.id).where(Submission.offer_id == offer.id).limit(1)
    )
    if has_claim is not None:
        raise OfferHasClaims()
    now = datetime.now(UTC)
    offer.deleted_at = now
    offer.active = False
    offer.version = int(offer.version or 1) + 1
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=user.id,
            store_id=offer.store_id,
            actor_kind="admin",
            action="offer.delete",
            entity_type="offer",
            entity_id=str(offer.id),
            detail={"version": offer.version, "deleted_at": now.isoformat()},
        )
    )
