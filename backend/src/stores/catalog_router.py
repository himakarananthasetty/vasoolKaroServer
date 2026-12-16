"""Store-scoped offers, retailers and payouts (spec sections 16-18)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound
from src.db.models import AuditLog, Offer, Payout, PayoutEntry, Receipt, User, WalletLedger
from src.stores.dependencies import AdminUserDep, StoreScopeDep

router = APIRouter(tags=["store-catalog"])


class OfferStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool


def _store_offer_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    return list(db.scalars(select(Receipt.offer_id).where(Receipt.store_id == store_id).distinct()).all())


def _store_retailer_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    offer_ids = _store_offer_ids(db, store_id)
    if not offer_ids:
        return []
    owner_ids = db.scalars(select(Offer.owner_id).where(Offer.id.in_(offer_ids), Offer.owner_id.is_not(None)).distinct()).all()
    return [owner_id for owner_id in owner_ids if owner_id is not None]


def _offer_item(db: Session, offer: Offer) -> dict:
    now = datetime.now(UTC)
    claims = db.scalar(select(func.count()).select_from(Receipt).where(Receipt.offer_id == offer.id)) or 0
    status = "active" if offer.active and offer.ends_at > now else "pending" if offer.starts_at > now else "expired"
    owner = db.get(User, offer.owner_id) if offer.owner_id else None
    return {
        "id": str(offer.id),
        "title": offer.title,
        "retailer": (owner.business_name or owner.full_name) if owner else "",
        "category": offer.category,
        "cashbackCents": offer.cashback_cents,
        "budgetCents": offer.budget_cents,
        "spentCents": offer.spent_cents,
        "claims": int(claims),
        "status": status,
        "ends": offer.ends_at.strftime("%d %b %Y"),
        "description": offer.description,
        "redemptions": int(claims),
        "eligibleUsers": 0,
        "performance": {"approvalRate": 0},
        "startDate": offer.starts_at.strftime("%d %b %Y"),
        "endDate": offer.ends_at.strftime("%d %b %Y"),
    }


@router.get("/stores/{store_id}/offers")
def list_store_offers(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    ids = _store_offer_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))
    stmt = select(Offer).where(Offer.id.in_(ids))
    if search.strip():
        stmt = stmt.where(Offer.title.ilike(f"%{search.strip()}%"))
    rows = db.scalars(stmt.order_by(Offer.created_at.desc())).all()
    items = [_offer_item(db, offer) for offer in rows]
    if status:
        items = [item for item in items if item["status"] == status]
    total = len(items)
    start = (page - 1) * page_size
    return ok({"items": items[start : start + page_size], "total": total}, meta=page_meta(page, page_size, total))


@router.get("/stores/{store_id}/offers/{offer_id}")
def get_store_offer(offer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    if offer_id not in _store_offer_ids(db, store.id):
        raise NotFound("Offer not found in this store.")
    offer = db.get(Offer, offer_id)
    if offer is None:
        raise NotFound("Offer not found.")
    return ok(_offer_item(db, offer))


@router.patch("/stores/{store_id}/offers/{offer_id}/status", dependencies=[Depends(csrf_protect)])
def set_store_offer_status(
    offer_id: uuid.UUID,
    body: OfferStatusIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    if offer_id not in _store_offer_ids(db, store.id):
        raise NotFound("Offer not found in this store.")
    offer = db.get(Offer, offer_id)
    if offer is None:
        raise NotFound("Offer not found.")
    before = offer.active
    offer.active = body.active
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=store.id,
            actor_kind="admin",
            action="store.offer.status",
            entity_type="offer",
            entity_id=str(offer.id),
            detail={"before": before, "after": offer.active},
        )
    )
    db.commit()
    return ok(_offer_item(db, offer), message="Offer status updated successfully")


def _retailer_item(db: Session, user: User) -> dict:
    offers = db.scalars(select(Offer).where(Offer.owner_id == user.id)).all()
    cashback = db.scalars(select(WalletLedger).where(WalletLedger.user_id == user.id)).all()
    return {
        "id": str(user.id),
        "name": user.business_name or user.full_name or user.email,
        "owner": user.full_name or "",
        "location": user.address or "",
        "status": "suspended" if user.deactivated_at else "active",
        "offers": len(offers),
        "cashbackCents": sum(r.amount_cents for r in cashback if r.amount_cents > 0),
        "cashbackIssuedCents": sum(r.amount_cents for r in cashback if r.amount_cents > 0),
        "cashbackBalanceCents": sum(r.amount_cents for r in cashback),
        "contact": {"email": user.email, "phone": user.phone_number or ""},
        "reach": "",
        "tone": "avatar-blue",
    }


@router.get("/stores/{store_id}/retailers")
def list_store_retailers(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    db: Session = Depends(get_db),
):
    ids = _store_retailer_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))
    stmt = select(User).where(User.id.in_(ids))
    if search.strip():
        needle = search.strip()
        stmt = stmt.where(User.business_name.ilike(f"%{needle}%") | User.email.ilike(f"%{needle}%"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return ok(
        {"items": [_retailer_item(db, u) for u in rows], "total": int(total)},
        meta=page_meta(page, page_size, int(total)),
    )


@router.get("/stores/{store_id}/retailers/{retailer_id}")
def get_store_retailer(retailer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    if retailer_id not in _store_retailer_ids(db, store.id):
        raise NotFound("Retailer not found in this store.")
    user = db.get(User, retailer_id)
    if user is None:
        raise NotFound("Retailer not found.")
    return ok(_retailer_item(db, user))


@router.get("/stores/{store_id}/payouts")
def list_store_payouts(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    stmt = (
        select(Payout)
        .join(PayoutEntry, PayoutEntry.payout_id == Payout.id)
        .join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
        .where(WalletLedger.store_id == store.id)
        .distinct()
    )
    if status:
        stmt = stmt.where(Payout.status == status.upper())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(Payout.requested_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    items = [
        {
            "id": str(p.id),
            "customer": str(p.user_id),
            "method": p.method,
            "amountCents": p.amount_cents,
            "requested": p.requested_at.strftime("%d %b %Y, %H:%M"),
            "status": p.status.lower(),
            "reference": p.payment_reference or "",
        }
        for p in rows
    ]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))
