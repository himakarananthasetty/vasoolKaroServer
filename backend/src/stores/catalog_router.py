"""Store-scoped offers, retailers and payouts (spec sections 16-18)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound
from src.db.models import AuditLog, CashbackTransaction, Offer, Payout, PayoutEntry, Receipt, User, WalletLedger
from src.stores.dependencies import AdminUserDep, StoreScopeDep
from src.stores.metrics import store_offer_ids, store_retailer_ids

router = APIRouter(tags=["store-catalog"])


class OfferStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool | None = None
    status: str | None = None

    @model_validator(mode="after")
    def _validate(self) -> OfferStatusIn:
        if (self.active is None) == (self.status is None):
            raise ValueError("Provide exactly one of 'active' or 'status'.")
        if self.status is not None and self.status not in ("active", "inactive"):
            raise ValueError("status must be 'active' or 'inactive'.")
        return self

    @property
    def resolved_active(self) -> bool:
        return bool(self.active) if self.active is not None else self.status == "active"


def _initials(name: str) -> str:
    parts = [part for part in name.split() if part]
    return "".join(part[0].upper() for part in parts[:2]) or "ST"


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
        "active": bool(offer.active),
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
    ids = store_offer_ids(db, store.id)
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
    if offer_id not in store_offer_ids(db, store.id):
        raise NotFound("Offer not found in this store.")
    offer = db.get(Offer, offer_id)
    if offer is None:
        raise NotFound("Offer not found.")
    item = _offer_item(db, offer)
    item["receipts"] = [
        {
            "id": str(receipt.id),
            "customer": str(receipt.user_id),
            "amountCents": receipt.total_cents,
            "cashbackCents": receipt.cashback_cents,
            "submitted": receipt.submitted_at.strftime("%d %b %Y, %H:%M"),
            "status": receipt.status.lower(),
        }
        for receipt in db.scalars(
            select(Receipt)
            .where(Receipt.store_id == store.id, Receipt.offer_id == offer.id)
            .order_by(Receipt.submitted_at.desc())
            .limit(20)
        ).all()
    ]
    return ok(item)


@router.patch("/stores/{store_id}/offers/{offer_id}/status", dependencies=[Depends(csrf_protect)])
def set_store_offer_status(
    offer_id: uuid.UUID,
    body: OfferStatusIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    if offer_id not in store_offer_ids(db, store.id):
        raise NotFound("Offer not found in this store.")
    offer = db.get(Offer, offer_id)
    if offer is None:
        raise NotFound("Offer not found.")
    before = offer.active
    offer.active = body.resolved_active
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


def _retailer_item(db: Session, store_id: uuid.UUID, offer_ids: list[uuid.UUID], user: User) -> dict:
    store_offer_id_set = set(offer_ids)
    offers = [
        offer for offer in db.scalars(select(Offer).where(Offer.owner_id == user.id)).all() if offer.id in store_offer_id_set
    ]
    cashback = db.scalars(select(WalletLedger).where(WalletLedger.user_id == user.id, WalletLedger.store_id == store_id)).all()
    issued = sum(row.amount_cents for row in cashback if row.amount_cents > 0)
    balance = sum(row.amount_cents for row in cashback)
    name = user.business_name or user.full_name or user.email
    contact = " · ".join(part for part in (user.phone_number, user.email) if part)
    return {
        "id": str(user.id),
        "initials": _initials(name),
        "name": name,
        "owner": user.full_name or "",
        "contact": contact,
        "location": user.address or "",
        "status": "suspended" if (user.deactivated_at or user.deleted_at) else "active",
        "offers": len(offers),
        "cashbackCents": int(issued),
        "cashbackIssuedCents": int(issued),
        "cashbackBalanceCents": int(balance),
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
    ids = store_retailer_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))
    offer_ids = store_offer_ids(db, store.id)
    stmt = select(User).where(User.id.in_(ids))
    if search.strip():
        needle = search.strip()
        stmt = stmt.where(User.business_name.ilike(f"%{needle}%") | User.email.ilike(f"%{needle}%"))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    return ok(
        {"items": [_retailer_item(db, store.id, offer_ids, user) for user in rows], "total": int(total)},
        meta=page_meta(page, page_size, int(total)),
    )


@router.get("/stores/{store_id}/retailers/{retailer_id}")
def get_store_retailer(retailer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    if retailer_id not in store_retailer_ids(db, store.id):
        raise NotFound("Retailer not found in this store.")
    user = db.get(User, retailer_id)
    if user is None:
        raise NotFound("Retailer not found.")
    item = _retailer_item(db, store.id, store_offer_ids(db, store.id), user)
    item["transactions"] = [
        {
            "id": str(tx.id),
            "type": tx.direction,
            "recipientType": tx.recipient_type,
            "recipientId": str(tx.recipient_id),
            "amountCents": tx.amount_cents,
            "previousBalanceCents": tx.previous_balance_cents,
            "balanceCents": tx.balance_cents,
            "reason": tx.reason,
            "storeId": str(tx.store_id),
            "createdAt": tx.created_at.strftime("%d %b %Y, %H:%M"),
            "status": "posted",
        }
        for tx in db.scalars(
            select(CashbackTransaction)
            .where(
                CashbackTransaction.store_id == store.id,
                CashbackTransaction.recipient_type == "retailer",
                CashbackTransaction.recipient_id == retailer_id,
            )
            .order_by(CashbackTransaction.created_at.desc())
            .limit(50)
        ).all()
    ]
    return ok(item)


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
