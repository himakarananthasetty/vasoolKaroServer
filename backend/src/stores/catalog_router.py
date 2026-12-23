"""Store-scoped offers, retailers and payouts (spec sections 16-18)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import String, case, cast, func, or_, select
from sqlalchemy.orm import Session, aliased

from src.auth.dependencies import csrf_protect
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import Conflict, NotFound
from src.db.models import AuditLog, CashbackTransaction, Offer, Payout, PayoutEntry, Receipt, User, WalletLedger
from src.stores.dependencies import AdminUserDep, StoreScopeDep
from src.stores.metrics import receipt_store_condition, store_offer_ids, store_retailer_ids
from src.stores.query import clean_search, resolve_sort, resolve_status

router = APIRouter(tags=["store-catalog"])

OFFER_STATUSES = ("active", "inactive")
OFFER_SORTS = ("title", "cashback_cents", "redemptions", "ends_at", "status")
RETAILER_STATUSES = ("active", "pending", "suspended")
RETAILER_SORTS = ("name", "cashback_issued_cents", "cashback_balance_cents", "status")
PAYOUT_STATUSES = ("requested", "paid", "cancelled")
PAYOUT_SORTS = ("amount_cents", "requested_at", "status")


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


def _offer_status(offer: Offer, now: datetime) -> str:
    # Contract 1.11: status is active | inactive; expired/draft/paused windows
    # are all reported as inactive.
    if offer.active and offer.starts_at <= now < offer.ends_at:
        return "active"
    return "inactive"


def _offer_item(db: Session, offer: Offer, store_id: uuid.UUID | None = None, claims: int | None = None) -> dict:
    now = datetime.now(UTC)
    if claims is None:
        count_stmt = select(func.count()).select_from(Receipt).where(Receipt.offer_id == offer.id)
        if store_id is not None:
            count_stmt = count_stmt.where(receipt_store_condition(store_id))
        claims = db.scalar(count_stmt) or 0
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
        "status": _offer_status(offer, now),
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
    sort_by: str = Query(default=""),
    sort_order: str = Query(default="desc"),
    db: Session = Depends(get_db),
):
    sort_field, sort_direction = resolve_sort(sort_by, sort_order, OFFER_SORTS, "ends_at")
    status_filter = resolve_status(status, OFFER_STATUSES)
    needle = clean_search(search)
    ids = store_offer_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))

    now = datetime.now(UTC)
    owner = aliased(User, name="offer_owner")
    retailer_name = func.coalesce(owner.business_name, owner.full_name, Offer.merchant_name)
    claims_sub = (
        select(
            Receipt.offer_id.label("offer_id"),
            func.count(Receipt.id).label("claims"),
        )
        .where(receipt_store_condition(store.id), Receipt.offer_id.in_(ids))
        .group_by(Receipt.offer_id)
        .subquery()
    )
    claims_expr = func.coalesce(claims_sub.c.claims, 0)

    stmt = (
        select(Offer, claims_expr.label("claims"))
        .select_from(Offer)
        .outerjoin(claims_sub, claims_sub.c.offer_id == Offer.id)
        .outerjoin(owner, owner.id == Offer.owner_id)
        .where(Offer.id.in_(ids))
    )
    if status_filter == "active":
        stmt = stmt.where(Offer.active.is_(True), Offer.ends_at > now, Offer.starts_at <= now)
    elif status_filter == "inactive":
        stmt = stmt.where(or_(Offer.active.is_(False), Offer.ends_at <= now, Offer.starts_at > now))
    if needle:
        like = f"%{needle}%"
        stmt = stmt.where(
            or_(
                Offer.title.ilike(like),
                Offer.category.ilike(like),
                retailer_name.ilike(like),
                cast(Offer.id, String).ilike(like),
            )
        )

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    status_rank = case(
        (Offer.active.is_(True) & (Offer.ends_at > now) & (Offer.starts_at <= now), 0),
        else_=1,
    )
    sort_map = {
        "title": Offer.title,
        "cashback_cents": Offer.cashback_cents,
        "redemptions": claims_expr,
        "ends_at": Offer.ends_at,
        "status": status_rank,
    }
    sort_column = sort_map[sort_field]
    order = sort_column.asc() if sort_direction == "asc" else sort_column.desc()
    rows = db.execute(stmt.order_by(order, Offer.id.asc()).offset((page - 1) * page_size).limit(page_size)).all()
    items = [_offer_item(db, offer, store.id, claims=int(claims or 0)) for offer, claims in rows]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))


@router.get("/stores/{store_id}/offers/{offer_id}")
def get_store_offer(offer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    if offer_id not in store_offer_ids(db, store.id):
        raise NotFound("Offer not found in this store.")
    offer = db.get(Offer, offer_id)
    if offer is None:
        raise NotFound("Offer not found.")
    item = _offer_item(db, offer, store.id)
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
            .where(receipt_store_condition(store.id), Receipt.offer_id == offer.id)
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
    if offer is None or offer.deleted_at is not None:
        raise NotFound("Offer not found.")
    target_active = body.resolved_active
    now = datetime.now(UTC)
    if target_active:
        if offer.ends_at <= now:
            raise Conflict("Offer has expired and cannot be enabled.")
        if offer.budget_cents > 0 and offer.spent_cents >= offer.budget_cents:
            raise Conflict("Offer budget is exhausted and cannot be enabled.")
    before = offer.active
    offer.active = target_active
    offer.version = int(offer.version or 1) + 1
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
    return ok(_offer_item(db, offer, store.id), message="Offer status updated successfully")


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


def _bulk_retailer_items(db: Session, store_id: uuid.UUID, offer_ids: list[uuid.UUID], users: list[User]) -> list[dict]:
    if not users:
        return []
    ids = [user.id for user in users]
    offer_counts: dict[uuid.UUID, int] = {}
    if offer_ids:
        offer_counts = {
            row[0]: int(row[1])
            for row in db.execute(
                select(Offer.owner_id, func.count(Offer.id))
                .where(Offer.owner_id.in_(ids), Offer.id.in_(offer_ids))
                .group_by(Offer.owner_id)
            ).all()
        }
    ledger_rows = db.execute(
        select(
            WalletLedger.user_id,
            func.coalesce(func.sum(case((WalletLedger.amount_cents > 0, WalletLedger.amount_cents), else_=0)), 0).label(
                "issued"
            ),
            func.coalesce(func.sum(WalletLedger.amount_cents), 0).label("balance"),
        )
        .where(WalletLedger.store_id == store_id, WalletLedger.user_id.in_(ids))
        .group_by(WalletLedger.user_id)
    ).all()
    ledger_map = {row.user_id: row for row in ledger_rows}

    items: list[dict] = []
    for user in users:
        name = user.business_name or user.full_name or user.email
        contact = " · ".join(part for part in (user.phone_number, user.email) if part)
        ledger_row = ledger_map.get(user.id)
        items.append(
            {
                "id": str(user.id),
                "initials": _initials(name),
                "name": name,
                "owner": user.full_name or "",
                "contact": contact,
                "location": user.address or "",
                "status": "suspended" if (user.deactivated_at or user.deleted_at) else "active",
                "offers": offer_counts.get(user.id, 0),
                "cashbackCents": int(ledger_row.issued) if ledger_row else 0,
                "cashbackIssuedCents": int(ledger_row.issued) if ledger_row else 0,
                "cashbackBalanceCents": int(ledger_row.balance) if ledger_row else 0,
                "reach": "",
                "tone": "avatar-blue",
            }
        )
    return items


@router.get("/stores/{store_id}/retailers")
def list_store_retailers(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    sort_by: str = Query(default=""),
    sort_order: str = Query(default="desc"),
    db: Session = Depends(get_db),
):
    sort_field, sort_direction = resolve_sort(sort_by, sort_order, RETAILER_SORTS, "name")
    status_filter = resolve_status(status, RETAILER_STATUSES)
    needle = clean_search(search)
    ids = store_retailer_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))

    stmt = select(User).where(User.id.in_(ids))
    if status_filter == "suspended":
        stmt = stmt.where(or_(User.deactivated_at.is_not(None), User.deleted_at.is_not(None)))
    elif status_filter == "active":
        stmt = stmt.where(User.deactivated_at.is_(None), User.deleted_at.is_(None))
    elif status_filter == "pending":
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))
    if needle:
        like = f"%{needle}%"
        condition = or_(
            User.business_name.ilike(like),
            User.full_name.ilike(like),
            User.email.ilike(like),
            User.phone_number.ilike(like),
            User.address.ilike(like),
        )
        try:
            parsed_id = uuid.UUID(needle)
        except ValueError:
            pass
        else:
            condition = or_(condition, User.id == parsed_id)
        stmt = stmt.where(condition)

    users = list(db.scalars(stmt).all())
    items = _bulk_retailer_items(db, store.id, store_offer_ids(db, store.id), users)
    if sort_field == "name":
        items.sort(key=lambda item: item["name"].casefold(), reverse=sort_direction == "desc")
    elif sort_field == "cashback_issued_cents":
        items.sort(key=lambda item: item["cashbackIssuedCents"], reverse=sort_direction == "desc")
    elif sort_field == "cashback_balance_cents":
        items.sort(key=lambda item: item["cashbackBalanceCents"], reverse=sort_direction == "desc")
    else:
        items.sort(key=lambda item: item["status"], reverse=sort_direction == "desc")

    total = len(items)
    start = (page - 1) * page_size
    return ok(
        {"items": items[start : start + page_size], "total": total},
        meta=page_meta(page, page_size, total),
    )


@router.get("/stores/{store_id}/retailers/{retailer_id}")
def get_store_retailer(retailer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    if retailer_id not in store_retailer_ids(db, store.id):
        raise NotFound("Retailer not found in this store.")
    user = db.get(User, retailer_id)
    if user is None:
        raise NotFound("Retailer not found.")
    item = _retailer_item(db, store.id, store_offer_ids(db, store.id), user)
    item["joinedAt"] = user.created_at.strftime("%d %b %Y") if user.created_at else None
    retailer_offers = select(Offer.id).where(Offer.owner_id == user.id)
    item["receiptsCount"] = int(
        db.scalar(
            select(func.count())
            .select_from(Receipt)
            .where(Receipt.offer_id.in_(retailer_offers), receipt_store_condition(store.id))
        )
        or 0
    )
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
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    sort_by: str = Query(default=""),
    sort_order: str = Query(default="desc"),
    db: Session = Depends(get_db),
):
    sort_field, sort_direction = resolve_sort(sort_by, sort_order, PAYOUT_SORTS, "requested_at")
    status_filter = resolve_status(status, PAYOUT_STATUSES)
    needle = clean_search(search)

    scoped_ids = (
        select(Payout.id)
        .select_from(Payout)
        .join(PayoutEntry, PayoutEntry.payout_id == Payout.id)
        .join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
        .where(WalletLedger.store_id == store.id)
        .distinct()
        .subquery()
    )
    stmt = (
        select(Payout, User)
        .select_from(Payout)
        .join(User, User.id == Payout.user_id)
        .where(Payout.id.in_(select(scoped_ids.c.id)))
    )
    if status_filter:
        stmt = stmt.where(Payout.status == status_filter.upper())
    if needle:
        like = f"%{needle}%"
        condition = or_(
            User.full_name.ilike(like),
            User.email.ilike(like),
            Payout.payment_reference.ilike(like),
            Payout.upi_id.ilike(like),
            cast(Payout.id, String).ilike(like),
        )
        try:
            parsed_id = uuid.UUID(needle)
        except ValueError:
            pass
        else:
            condition = or_(condition, Payout.id == parsed_id)
        stmt = stmt.where(condition)

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    sort_map = {
        "amount_cents": Payout.amount_cents,
        "requested_at": Payout.requested_at,
        "status": Payout.status,
    }
    sort_column = sort_map[sort_field]
    order = sort_column.asc() if sort_direction == "asc" else sort_column.desc()
    rows = db.execute(stmt.order_by(order, Payout.id.asc()).offset((page - 1) * page_size).limit(page_size)).all()
    items = [
        {
            "id": str(payout.id),
            "customer": str(payout.user_id),
            "customerName": (user.full_name or user.email) if user else "",
            "method": payout.method,
            "amountCents": payout.amount_cents,
            "requested": payout.requested_at.strftime("%d %b %Y, %H:%M"),
            "status": payout.status.lower(),
            "reference": payout.payment_reference or "",
            "paymentReference": payout.payment_reference or "",
            "upiId": payout.upi_id or "",
        }
        for payout, user in rows
    ]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))
