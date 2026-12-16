"""Store users and access history (spec section 14)."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound
from src.db.models import Receipt, StoreAccessHistory, User, WalletLedger
from src.stores.dependencies import StoreScopeDep
from src.stores.metrics import store_user_balance, store_user_ids


def _fmt_dt(value: datetime | None, date_only: bool = False) -> str:
    if value is None:
        return ""
    return value.strftime("%d %b %Y" if date_only else "%d %b %Y, %H:%M")


def _initials(name: str) -> str:
    return "".join(p[0].upper() for p in name.split()[:2]) or "ST"


def _tone(user_id: uuid.UUID) -> str:
    return f"avatar-{['green', 'blue', 'purple'][int(user_id.int) % 3]}"


def _user_item(db: Session, store_id: uuid.UUID, user: User, visits: int) -> dict:
    receipts = db.scalars(select(Receipt).where(Receipt.user_id == user.id, Receipt.store_id == store_id)).all()
    cashback = db.scalars(select(WalletLedger).where(WalletLedger.user_id == user.id, WalletLedger.store_id == store_id)).all()
    granted = sum(r.amount_cents for r in cashback if r.amount_cents > 0)
    access = db.scalars(
        select(StoreAccessHistory)
        .where(StoreAccessHistory.store_id == store_id, StoreAccessHistory.user_id == user.id)
        .order_by(StoreAccessHistory.accessed_at)
    ).all()
    # "accessed" = receipt activity in this store; "registered" = store-scoped wallet activity.
    relation = "registered" if cashback else "accessed"
    status = "suspended" if user.deactivated_at is not None or user.deleted_at is not None else "active"
    return {
        "id": str(user.id),
        "initials": _initials(user.full_name or user.email),
        "name": user.full_name or user.email,
        "email": user.email,
        "status": status,
        "firstAccess": _fmt_dt(access[0].accessed_at, date_only=True) if access else "",
        "lastAccess": _fmt_dt(access[-1].accessed_at) if access else "",
        "visits": visits,
        "receipts": len(receipts),
        "approvedReceipts": sum(1 for r in receipts if r.status in ("APPROVED", "PAID")),
        "rejectedReceipts": sum(1 for r in receipts if r.status == "REJECTED"),
        "cashbackCents": int(granted),
        "balanceCents": store_user_balance(db, store_id, user.id),
        "tone": _tone(user.id),
        "relation": relation,
    }


router = APIRouter(prefix="/stores/{store_id}/users", tags=["store-users"])


@router.get("")
def list_store_users(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    ids = store_user_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))
    stmt = select(User).where(User.id.in_(ids))
    if search.strip():
        like = f"%{search.strip()}%"
        condition = or_(User.full_name.ilike(like), User.email.ilike(like))
        try:
            parsed_id = uuid.UUID(search.strip())
        except ValueError:
            pass
        else:
            condition = or_(condition, User.id == parsed_id)
        stmt = stmt.where(condition)
    if status:
        if status.lower() == "suspended":
            stmt = stmt.where(or_(User.deactivated_at.is_not(None), User.deleted_at.is_not(None)))
        elif status.lower() == "active":
            stmt = stmt.where(User.deactivated_at.is_(None), User.deleted_at.is_(None))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    users = db.scalars(stmt.order_by(User.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    visit_counts = {
        row[0]: int(row[1])
        for row in db.execute(
            select(StoreAccessHistory.user_id, func.count())
            .where(StoreAccessHistory.store_id == store.id, StoreAccessHistory.user_id.in_(ids))
            .group_by(StoreAccessHistory.user_id)
        ).all()
    }
    items = [_user_item(db, store.id, user, visit_counts.get(user.id, 0)) for user in users]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))


@router.get("/{user_id}")
def get_store_user(user_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if user is None:
        raise NotFound("User not found.")
    visits = (
        db.scalar(
            select(func.count())
            .select_from(StoreAccessHistory)
            .where(StoreAccessHistory.store_id == store.id, StoreAccessHistory.user_id == user_id)
        )
        or 0
    )
    return ok(_user_item(db, store.id, user, int(visits)))


@router.get("/{user_id}/receipts")
def get_store_user_receipts(
    user_id: uuid.UUID,
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    stmt = select(Receipt).where(Receipt.store_id == store.id, Receipt.user_id == user_id)
    if search.strip():
        like = f"%{search.strip()}%"
        stmt = stmt.where(or_(Receipt.merchant_name.ilike(like), Receipt.receipt_number.ilike(like)))
    if status:
        stmt = stmt.where(Receipt.status == status.upper())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(Receipt.submitted_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    items = [
        {
            "id": str(r.id),
            "customer": str(r.user_id),
            "merchant": r.merchant_name,
            "offer": "",
            "amountCents": r.total_cents,
            "cashbackCents": r.cashback_cents,
            "submitted": _fmt_dt(r.submitted_at),
            "status": r.status.lower(),
        }
        for r in rows
    ]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))


@router.get("/{user_id}/cashback")
def get_store_user_cashback(user_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    rows = db.scalars(
        select(WalletLedger)
        .where(WalletLedger.store_id == store.id, WalletLedger.user_id == user_id)
        .order_by(WalletLedger.created_at.desc())
    ).all()
    granted = sum(r.amount_cents for r in rows if r.amount_cents > 0)
    revoked = sum(-r.amount_cents for r in rows if r.amount_cents < 0)
    available = store_user_balance(db, store.id, user_id)
    return ok(
        {
            "grantedCents": int(granted),
            "pendingCents": 0,
            "availableCents": available,
            "redeemedCents": max(0, int(granted) - int(revoked) - available),
            "revokedCents": int(revoked),
            "transactions": [
                {
                    "id": str(r.id),
                    "type": "grant" if r.amount_cents > 0 else "revoke",
                    "amountCents": abs(r.amount_cents),
                    "reason": r.description or "",
                    "createdAt": _fmt_dt(r.created_at),
                }
                for r in rows
            ],
        }
    )
