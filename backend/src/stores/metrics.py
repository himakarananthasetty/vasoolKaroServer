"""Store-scoped analytics helpers shared by the store routers."""

from __future__ import annotations

import uuid

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.db.models import (
    Offer,
    Payout,
    PayoutEntry,
    Receipt,
    StoreAccessHistory,
    User,
    WalletLedger,
)


def receipt_store_condition(store_id: uuid.UUID) -> ColumnElement[bool]:
    """Attribution rule: a receipt belongs to a store when it is directly
    attributed (set at insert) or through its offer's retailer store link."""
    retailer_offer_ids = (
        select(Offer.id)
        .join(User, User.id == Offer.owner_id)
        .where(User.store_id == store_id)
    )
    return or_(Receipt.store_id == store_id, Receipt.offer_id.in_(retailer_offer_ids))


def store_offer_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    """Offers owned by retailers of this store (plus legacy receipt-attributed offers)."""
    retailer_offer_ids = (
        select(Offer.id)
        .join(User, User.id == Offer.owner_id)
        .where(User.store_id == store_id, Offer.deleted_at.is_(None))
    )
    receipt_offer_ids = select(Receipt.offer_id).where(Receipt.store_id == store_id)
    return list(
        db.scalars(
            select(Offer.id)
            .where(Offer.deleted_at.is_(None), or_(Offer.id.in_(retailer_offer_ids), Offer.id.in_(receipt_offer_ids)))
            .distinct()
        ).all()
    )


def store_retailer_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    owner_ids: set[uuid.UUID] = set(
        db.scalars(
            select(User.id).where(User.store_id == store_id, User.account_type == "retailer")
        ).all()
    )
    offer_ids = store_offer_ids(db, store_id)
    if offer_ids:
        owners = db.scalars(
            select(Offer.owner_id).where(Offer.id.in_(offer_ids), Offer.owner_id.is_not(None)).distinct()
        ).all()
        owner_ids.update(owner_id for owner_id in owners if owner_id is not None)
    return list(owner_ids)


def store_user_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    receipt_users = select(Receipt.user_id).where(receipt_store_condition(store_id))
    ledger_users = select(WalletLedger.user_id).where(WalletLedger.store_id == store_id)
    return list(
        db.scalars(
            select(User.id)
            .where(
                User.account_type == "shopper",
                or_(User.id.in_(receipt_users), User.id.in_(ledger_users)),
            )
            .distinct()
        ).all()
    )


def user_in_store(db: Session, store_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    receipt = db.scalar(
        select(Receipt.id).where(Receipt.user_id == user_id, receipt_store_condition(store_id)).limit(1)
    )
    if receipt is not None:
        return True
    ledger = db.scalar(
        select(WalletLedger.id).where(WalletLedger.store_id == store_id, WalletLedger.user_id == user_id).limit(1)
    )
    if ledger is not None:
        return True
    access = db.scalar(
        select(StoreAccessHistory.id)
        .where(StoreAccessHistory.store_id == store_id, StoreAccessHistory.user_id == user_id)
        .limit(1)
    )
    return access is not None


def retailer_in_store(db: Session, store_id: uuid.UUID, retailer_id: uuid.UUID) -> bool:
    user = db.get(User, retailer_id)
    if user is None or user.account_type != "retailer":
        return False
    if user.store_id == store_id:
        return True
    offer = db.scalar(
        select(Offer.id)
        .join(Receipt, Receipt.offer_id == Offer.id)
        .where(Offer.owner_id == retailer_id, Receipt.store_id == store_id)
        .limit(1)
    )
    return offer is not None


def store_counts(db: Session, store_id: uuid.UUID) -> dict[str, int]:
    return {
        "retailers": len(store_retailer_ids(db, store_id)),
        "users": len(store_user_ids(db, store_id)),
        "offers": len(store_offer_ids(db, store_id)),
    }


def _payout_totals(db: Session, store_id: uuid.UUID) -> dict[str, int]:
    rows = db.execute(
        select(Payout.status, func.coalesce(func.sum(WalletLedger.amount_cents), 0))
        .join(PayoutEntry, PayoutEntry.payout_id == Payout.id)
        .join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
        .where(WalletLedger.store_id == store_id, WalletLedger.amount_cents > 0)
        .group_by(Payout.status)
    ).all()
    return {str(status): int(total) for status, total in rows}


def cashback_totals(db: Session, store_id: uuid.UUID) -> dict[str, int]:
    granted = (
        db.scalar(
            select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
                WalletLedger.store_id == store_id, WalletLedger.amount_cents > 0
            )
        )
        or 0
    )
    revoked = (
        db.scalar(
            select(func.coalesce(func.sum(-WalletLedger.amount_cents), 0)).where(
                WalletLedger.store_id == store_id, WalletLedger.amount_cents < 0
            )
        )
        or 0
    )
    payouts = _payout_totals(db, store_id)
    pending = payouts.get("REQUESTED", 0)
    redeemed = payouts.get("PAID", 0)
    available = max(0, int(granted) - int(revoked) - pending - redeemed)
    return {
        "grantedCents": int(granted),
        "pendingCents": pending,
        "availableCents": available,
        "redeemedCents": redeemed,
        "revokedCents": int(revoked),
    }


def store_user_balance(db: Session, store_id: uuid.UUID, user_id: uuid.UUID) -> int:
    """Unallocated store-scoped ledger balance (mirrors wallet get_balance)."""
    total = db.scalar(
        select(
            func.coalesce(
                func.sum(case((PayoutEntry.ledger_id.is_(None), WalletLedger.amount_cents), else_=0)),
                0,
            )
        )
        .select_from(WalletLedger)
        .outerjoin(PayoutEntry, PayoutEntry.ledger_id == WalletLedger.id)
        .where(WalletLedger.store_id == store_id, WalletLedger.user_id == user_id)
    )
    return int(total or 0)
