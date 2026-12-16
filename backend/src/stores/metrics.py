"""Store-scoped analytics helpers shared by the store routers."""

from __future__ import annotations

import uuid

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from src.db.models import Offer, Payout, PayoutEntry, Receipt, WalletLedger


def store_offer_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    """Offers linked to a store through receipts attributed to that store."""
    return list(db.scalars(select(Receipt.offer_id).where(Receipt.store_id == store_id).distinct()).all())


def store_retailer_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    offer_ids = store_offer_ids(db, store_id)
    if not offer_ids:
        return []
    owner_ids = db.scalars(select(Offer.owner_id).where(Offer.id.in_(offer_ids), Offer.owner_id.is_not(None)).distinct()).all()
    return [owner_id for owner_id in owner_ids if owner_id is not None]


def store_user_ids(db: Session, store_id: uuid.UUID) -> list[uuid.UUID]:
    return list(db.scalars(select(Receipt.user_id).where(Receipt.store_id == store_id).distinct()).all())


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
