"""Store cashback summaries, transactions, balances and grant/revoke (spec §15)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound, ValidationError
from src.db.models import CashbackTransaction, User
from src.stores import cashback_service
from src.stores.dependencies import AdminUserDep, StoreScopeDep
from src.stores.schemas import CashbackGrantIn, CashbackRevokeIn

router = APIRouter(tags=["store-cashback"])
balances_router = APIRouter(tags=["store-cashback"])
grants_router = APIRouter(tags=["store-cashback"])


@router.get("/stores/{store_id}/cashback/summary")
def cashback_summary(store: StoreScopeDep, db: Session = Depends(get_db)):
    return ok(cashback_service.summary(db, store.id))


@router.get("/stores/{store_id}/cashback/transactions")
def cashback_transactions(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user_id: uuid.UUID | None = Query(default=None),
    retailer_id: uuid.UUID | None = Query(default=None),
    type: str | None = Query(default=None),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    stmt = select(CashbackTransaction).where(CashbackTransaction.store_id == store.id)
    if user_id or retailer_id:
        stmt = stmt.where(CashbackTransaction.recipient_id == (user_id or retailer_id))
        stmt = stmt.where(CashbackTransaction.recipient_type == ("retailer" if retailer_id else "user"))
    if type:
        stmt = stmt.where(CashbackTransaction.direction == type.strip().lower())
    if start_date:
        stmt = stmt.where(CashbackTransaction.created_at >= datetime.combine(start_date, time.min, tzinfo=UTC))
    if end_date:
        stmt = stmt.where(CashbackTransaction.created_at < datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(
        stmt.order_by(CashbackTransaction.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    return ok(
        {"items": [cashback_service.tx_item(db, tx) for tx in rows], "total": int(total)},
        meta=page_meta(page, page_size, int(total)),
    )


@balances_router.get("/stores/{store_id}/users/{user_id}/cashback/balance")
def user_cashback_balance(user_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    available = cashback_service._balance(db, store.id, user_id)
    return ok({"availableCents": available, "pendingCents": 0, "redeemableCents": available})


@balances_router.get("/stores/{store_id}/retailers/{retailer_id}/cashback/balance")
def retailer_cashback_balance(retailer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    available = cashback_service._balance(db, store.id, retailer_id)
    return ok({"availableCents": available, "pendingCents": 0, "redeemableCents": available})


def _recipient(db: Session, recipient_type: str, recipient_id: uuid.UUID) -> User:
    user = db.get(User, recipient_id)
    if user is None or user.deleted_at is not None:
        raise NotFound("Recipient not found.")
    if recipient_type == "retailer" and user.account_type != "retailer":
        raise ValidationError("Recipient is not a retailer.")
    return user


@grants_router.post("/stores/{store_id}/users/{user_id}/cashback/grant", dependencies=[Depends(csrf_protect)])
def grant_user_cashback(
    user_id: uuid.UUID,
    body: CashbackGrantIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    _recipient(db, "user", user_id)
    tx = cashback_service.grant(db, actor, store.id, "user", user_id, body.amountCents, body.reason, body.idempotency_key)
    db.commit()
    return ok(tx, message="Cashback granted successfully")


@grants_router.post("/stores/{store_id}/users/{user_id}/cashback/revoke", dependencies=[Depends(csrf_protect)])
def revoke_user_cashback(
    user_id: uuid.UUID,
    body: CashbackRevokeIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    _recipient(db, "user", user_id)
    tx = cashback_service.revoke(
        db,
        actor,
        store.id,
        "user",
        user_id,
        body.amountCents,
        body.source_transaction_id,
        body.reason,
        body.idempotency_key,
    )
    db.commit()
    return ok(tx, message="Cashback revoked successfully")


@grants_router.post("/stores/{store_id}/retailers/{retailer_id}/cashback/grant", dependencies=[Depends(csrf_protect)])
def grant_retailer_cashback(
    retailer_id: uuid.UUID,
    body: CashbackGrantIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    _recipient(db, "retailer", retailer_id)
    tx = cashback_service.grant(
        db, actor, store.id, "retailer", retailer_id, body.amountCents, body.reason, body.idempotency_key
    )
    db.commit()
    return ok(tx, message="Cashback granted successfully")


@grants_router.post("/stores/{store_id}/retailers/{retailer_id}/cashback/revoke", dependencies=[Depends(csrf_protect)])
def revoke_retailer_cashback(
    retailer_id: uuid.UUID,
    body: CashbackRevokeIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    _recipient(db, "retailer", retailer_id)
    tx = cashback_service.revoke(
        db,
        actor,
        store.id,
        "retailer",
        retailer_id,
        body.amountCents,
        body.source_transaction_id,
        body.reason,
        body.idempotency_key,
    )
    db.commit()
    return ok(tx, message="Cashback revoked successfully")
