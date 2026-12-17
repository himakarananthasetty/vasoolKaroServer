"""Store cashback summaries, transactions, balances and grant/revoke (spec §15)."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import String, case, cast, false, func, or_, select
from sqlalchemy.orm import Session, aliased

from src.auth.dependencies import csrf_protect
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound, StoreQueryValidationError, StoreValidationError
from src.db.models import CashbackTransaction, User, WalletLedger
from src.stores import cashback_service
from src.stores.dependencies import AdminUserDep, StoreScopeDep
from src.stores.metrics import retailer_in_store, user_in_store
from src.stores.query import clean_search, resolve_sort
from src.stores.schemas import CashbackGrantIn, CashbackRevokeIn

router = APIRouter(tags=["store-cashback"])
balances_router = APIRouter(tags=["store-cashback"])
grants_router = APIRouter(tags=["store-cashback"])

CASHBACK_TYPES = ("grant", "revoke", "redemption", "reversal")
CASHBACK_SORTS = ("created_at", "amount_cents")
GRANT_ENTRY_TYPES = ("RECEIPT_CASHBACK", "REFERRAL_BONUS", "STORE_GRANT")


def _type_filter(raw: str | None) -> str | None:
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip().lower()
    if value not in CASHBACK_TYPES:
        raise StoreQueryValidationError(f"type must be one of {', '.join(CASHBACK_TYPES)}.")
    return value


@router.get("/stores/{store_id}/cashback/summary")
def cashback_summary(store: StoreScopeDep, db: Session = Depends(get_db)):
    return ok(cashback_service.summary(db, store.id))


@router.get("/stores/{store_id}/cashback/transactions")
def cashback_transactions(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    user_id: uuid.UUID | None = Query(default=None),
    retailer_id: uuid.UUID | None = Query(default=None),
    recipient_type: str | None = Query(default=None),
    type: str | None = Query(default=None),
    sort_by: str = Query(default=""),
    sort_order: str = Query(default="desc"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """Store ledger history: receipt cashback plus manual grants/revokes.

    Backed by the append-only ``wallet_ledger`` (the contract's source of
    truth) with ``cashback_transactions`` joined for actor/reason/revocability.
    """
    sort_field, sort_direction = resolve_sort(sort_by, sort_order, CASHBACK_SORTS, "created_at")
    type_filter = _type_filter(type)
    needle = clean_search(search)
    if recipient_type is not None and recipient_type.strip().lower() not in ("user", "retailer"):
        raise StoreQueryValidationError("recipient_type must be user or retailer.")

    running_balance = func.sum(WalletLedger.amount_cents).over(
        partition_by=WalletLedger.user_id,
        order_by=(WalletLedger.created_at, WalletLedger.id),
    )
    ledger_sub = (
        select(
            WalletLedger.id.label("ledger_id"),
            WalletLedger.user_id.label("user_id"),
            WalletLedger.entry_type.label("entry_type"),
            WalletLedger.amount_cents.label("amount_cents"),
            WalletLedger.description.label("description"),
            WalletLedger.created_at.label("created_at"),
            running_balance.label("running_balance"),
        )
        .where(WalletLedger.store_id == store.id)
        .subquery()
    )
    tx = aliased(CashbackTransaction, name="cashback_tx")
    recipient = aliased(User, name="cashback_recipient")
    actor = aliased(User, name="cashback_actor")

    type_expr = case(
        (ledger_sub.c.entry_type == "STORE_REVOKE", "revoke"),
        (ledger_sub.c.entry_type == "REVERSAL", "reversal"),
        (ledger_sub.c.entry_type.in_(GRANT_ENTRY_TYPES), "grant"),
        else_="redemption",
    )
    recipient_type_expr = case(
        (tx.recipient_type.is_not(None), tx.recipient_type),
        else_="user",
    )
    amount_expr = func.abs(ledger_sub.c.amount_cents)
    balance_expr = func.coalesce(tx.balance_cents, ledger_sub.c.running_balance)
    previous_expr = func.coalesce(
        tx.previous_balance_cents,
        ledger_sub.c.running_balance - ledger_sub.c.amount_cents,
    )
    reason_expr = func.coalesce(tx.reason, ledger_sub.c.description, "")
    recipient_name = func.coalesce(recipient.business_name, recipient.full_name, recipient.email)
    performed_by = func.coalesce(actor.full_name, actor.email)

    conditions: list = []
    if start_date:
        conditions.append(ledger_sub.c.created_at >= datetime.combine(start_date, time.min, tzinfo=UTC))
    if end_date:
        conditions.append(ledger_sub.c.created_at < datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC))

    if user_id or retailer_id:
        target_id = user_id or retailer_id
        conditions.append(ledger_sub.c.user_id == target_id)
        conditions.append(tx.recipient_type == ("retailer" if retailer_id else "user"))
    elif recipient_type:
        conditions.append(tx.recipient_type == recipient_type.strip().lower())

    if type_filter == "grant":
        conditions.append(ledger_sub.c.entry_type.in_(GRANT_ENTRY_TYPES))
    elif type_filter == "revoke":
        conditions.append(ledger_sub.c.entry_type == "STORE_REVOKE")
    elif type_filter == "reversal":
        conditions.append(ledger_sub.c.entry_type == "REVERSAL")
    elif type_filter == "redemption":
        # Payout redemptions are allocations, not ledger rows; no rows match.
        conditions.append(false())

    if needle:
        like = f"%{needle}%"
        conditions.append(
            or_(
                recipient_name.ilike(like),
                reason_expr.ilike(like),
                cast(ledger_sub.c.ledger_id, String).ilike(like),
                cast(tx.id, String).ilike(like),
            )
        )

    stmt = (
        select(
            ledger_sub.c.ledger_id.label("ledger_id"),
            tx.id.label("tx_id"),
            tx.direction.label("tx_direction"),
            type_expr.label("type"),
            recipient_type_expr.label("recipient_type"),
            ledger_sub.c.user_id.label("recipient_id"),
            recipient_name.label("recipient_name"),
            amount_expr.label("amount_cents"),
            previous_expr.label("previous_balance_cents"),
            balance_expr.label("balance_cents"),
            reason_expr.label("reason"),
            performed_by.label("performed_by"),
            ledger_sub.c.created_at.label("created_at"),
        )
        .select_from(ledger_sub)
        .outerjoin(tx, tx.ledger_id == ledger_sub.c.ledger_id)
        .join(recipient, recipient.id == ledger_sub.c.user_id)
        .outerjoin(actor, actor.id == tx.performed_by)
        .where(*conditions)
    )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    sort_column = ledger_sub.c.created_at if sort_field == "created_at" else amount_expr
    order = sort_column.asc() if sort_direction == "asc" else sort_column.desc()
    rows = db.execute(
        stmt.order_by(order, ledger_sub.c.created_at.desc(), ledger_sub.c.ledger_id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()

    revoked_by_source = {
        row[0]: int(row[1] or 0)
        for row in db.execute(
            select(
                CashbackTransaction.source_transaction_id,
                func.sum(CashbackTransaction.amount_cents),
            )
            .where(
                CashbackTransaction.store_id == store.id,
                CashbackTransaction.source_transaction_id.is_not(None),
            )
            .group_by(CashbackTransaction.source_transaction_id)
        ).all()
    }

    items = []
    for row in rows:
        amount = int(row.amount_cents)
        item_id = row.tx_id or row.ledger_id
        revocable = bool(row.tx_id and row.tx_direction == "grant" and amount - revoked_by_source.get(row.tx_id, 0) > 0)
        items.append(
            {
                "id": str(item_id),
                "type": row.type,
                "recipientType": row.recipient_type,
                "recipientId": str(row.recipient_id),
                "recipientName": row.recipient_name or "",
                "amountCents": amount,
                "previousBalanceCents": int(row.previous_balance_cents or 0),
                "balanceCents": int(row.balance_cents or 0),
                "reason": row.reason or "",
                "performedBy": row.performed_by or "System",
                "createdAt": row.created_at.strftime("%d %b %Y, %H:%M"),
                "status": "posted",
                "revocable": revocable,
            }
        )
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))


@balances_router.get("/stores/{store_id}/users/{user_id}/cashback/balance")
def user_cashback_balance(user_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    available = cashback_service._balance(db, store.id, user_id)
    return ok({"availableCents": available, "pendingCents": 0, "redeemableCents": available})


@balances_router.get("/stores/{store_id}/retailers/{retailer_id}/cashback/balance")
def retailer_cashback_balance(retailer_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    available = cashback_service._balance(db, store.id, retailer_id)
    return ok({"availableCents": available, "pendingCents": 0, "redeemableCents": available})


def _recipient(db: Session, recipient_type: str, recipient_id: uuid.UUID, store_id: uuid.UUID | None = None) -> User:
    user = db.get(User, recipient_id)
    if user is None or user.deleted_at is not None:
        raise NotFound("Recipient not found.")
    if recipient_type == "retailer" and user.account_type != "retailer":
        raise StoreValidationError("Recipient is not a retailer.")
    if store_id is not None and recipient_type == "retailer" and user.store_id is not None and user.store_id != store_id:
        raise NotFound("Retailer not found in this store.")
    return user


def _revocable_flag(raw: str | None) -> bool:
    if raw is None or raw.strip() == "":
        return False
    value = raw.strip().lower()
    if value in ("true", "1"):
        return True
    if value in ("false", "0"):
        return False
    raise StoreQueryValidationError("revocable must be true or false.")


def _grants_response(
    db: Session,
    store_id: uuid.UUID,
    recipient_type: str,
    recipient_id: uuid.UUID,
    *,
    revocable: bool,
    page: int,
    page_size: int,
    search: str,
) -> dict:
    """Manual grants for one recipient with their remaining revocable amount.

    Each row is the 1.7 transaction shape plus:
    - ``revocableCents``: grant amount minus sum of revokes against it
    - ``revocable``: ``revocableCents > 0``
    ``balanceCents`` stays the post-entry running balance (1.7 semantics).
    """
    needle = clean_search(search)
    revoked_sub = (
        select(
            CashbackTransaction.source_transaction_id.label("source_id"),
            func.coalesce(func.sum(CashbackTransaction.amount_cents), 0).label("revoked"),
        )
        .where(
            CashbackTransaction.store_id == store_id,
            CashbackTransaction.direction == "revoke",
            CashbackTransaction.source_transaction_id.is_not(None),
        )
        .group_by(CashbackTransaction.source_transaction_id)
        .subquery()
    )
    tx = aliased(CashbackTransaction, name="grant_tx")
    remaining = tx.amount_cents - func.coalesce(revoked_sub.c.revoked, 0)
    stmt = (
        select(tx, remaining.label("remaining"))
        .select_from(tx)
        .outerjoin(revoked_sub, revoked_sub.c.source_id == tx.id)
        .where(
            tx.store_id == store_id,
            tx.recipient_type == recipient_type,
            tx.recipient_id == recipient_id,
            tx.direction == "grant",
        )
    )
    if revocable:
        stmt = stmt.where(remaining > 0)
    if needle:
        like = f"%{needle}%"
        stmt = stmt.where(or_(tx.reason.ilike(like), cast(tx.id, String).ilike(like)))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.execute(
        stmt.order_by(tx.created_at.desc(), tx.id.desc()).offset((page - 1) * page_size).limit(page_size)
    ).all()
    items = []
    for grant_tx, remaining_cents in rows:
        item = cashback_service.tx_item(db, grant_tx)
        revocable_cents = int(remaining_cents or 0)
        item["revocableCents"] = revocable_cents
        item["revocable"] = revocable_cents > 0
        items.append(item)
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))


@grants_router.get("/stores/{store_id}/users/{user_id}/cashback/grants")
def user_cashback_grants(
    user_id: uuid.UUID,
    store: StoreScopeDep,
    revocable: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    db: Session = Depends(get_db),
):
    _recipient(db, "user", user_id)
    if not user_in_store(db, store.id, user_id):
        raise NotFound("User not found in this store.")
    return _grants_response(
        db,
        store.id,
        "user",
        user_id,
        revocable=_revocable_flag(revocable),
        page=page,
        page_size=page_size,
        search=search,
    )


@grants_router.get("/stores/{store_id}/retailers/{retailer_id}/cashback/grants")
def retailer_cashback_grants(
    retailer_id: uuid.UUID,
    store: StoreScopeDep,
    revocable: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    db: Session = Depends(get_db),
):
    _recipient(db, "retailer", retailer_id)
    if not retailer_in_store(db, store.id, retailer_id):
        raise NotFound("Retailer not found in this store.")
    return _grants_response(
        db,
        store.id,
        "retailer",
        retailer_id,
        revocable=_revocable_flag(revocable),
        page=page,
        page_size=page_size,
        search=search,
    )


@grants_router.post("/stores/{store_id}/users/{user_id}/cashback/grant", dependencies=[Depends(csrf_protect)])
def grant_user_cashback(
    user_id: uuid.UUID,
    body: CashbackGrantIn,
    store: StoreScopeDep,
    actor: AdminUserDep,
    db: Session = Depends(get_db),
):
    _recipient(db, "user", user_id, store.id)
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
    _recipient(db, "user", user_id, store.id)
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
    _recipient(db, "retailer", retailer_id, store.id)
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
    _recipient(db, "retailer", retailer_id, store.id)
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
