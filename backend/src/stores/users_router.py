"""Store users and access history (spec section 14)."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import case, distinct, func, or_, select
from sqlalchemy.orm import Session

from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound
from src.db.models import PayoutEntry, Receipt, StoreAccessHistory, User, WalletLedger
from src.stores.dependencies import StoreScopeDep
from src.stores.metrics import receipt_store_condition, store_user_balance, store_user_ids, user_in_store
from src.stores.query import clean_search, resolve_sort, resolve_status, sort_key

USER_SORTS = ("name", "first_access", "last_access", "cashback_cents", "balance_cents", "status")
USER_STATUSES = ("active", "pending", "suspended")

router = APIRouter(prefix="/stores/{store_id}/users", tags=["store-users"])


def _fmt_dt(value: datetime | None, date_only: bool = False) -> str:
    if value is None:
        return ""
    return value.strftime("%d %b %Y" if date_only else "%d %b %Y, %H:%M")


def _initials(name: str) -> str:
    return "".join(p[0].upper() for p in name.split()[:2]) or "ST"


def _tone(user_id: uuid.UUID) -> str:
    return f"avatar-{['green', 'blue', 'purple'][int(user_id.int) % 3]}"


def _user_item(db: Session, store_id: uuid.UUID, user: User, visits: int) -> dict:
    receipts = db.scalars(
        select(Receipt).where(Receipt.user_id == user.id, receipt_store_condition(store_id))
    ).all()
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


def _bulk_user_items(
    db: Session, store_id: uuid.UUID, users: list[User]
) -> list[tuple[dict, datetime | None, datetime | None]]:
    """Build list rows with bulk aggregates (avoids N+1 across the whole list)."""
    if not users:
        return []
    ids = [user.id for user in users]
    receipt_rows = db.execute(
        select(
            Receipt.user_id,
            func.count(Receipt.id).label("receipts"),
            func.sum(case((Receipt.status.in_(("APPROVED", "PAID")), 1), else_=0)).label("approved"),
            func.sum(case((Receipt.status == "REJECTED", 1), else_=0)).label("rejected"),
        )
        .where(receipt_store_condition(store_id), Receipt.user_id.in_(ids))
        .group_by(Receipt.user_id)
    ).all()
    receipt_map = {row.user_id: row for row in receipt_rows}

    ledger_rows = db.execute(
        select(
            WalletLedger.user_id,
            func.count(distinct(WalletLedger.id)).label("entries"),
            func.coalesce(func.sum(case((WalletLedger.amount_cents > 0, WalletLedger.amount_cents), else_=0)), 0).label(
                "granted"
            ),
            func.coalesce(func.sum(case((PayoutEntry.ledger_id.is_(None), WalletLedger.amount_cents), else_=0)), 0).label(
                "balance"
            ),
        )
        .select_from(WalletLedger)
        .outerjoin(PayoutEntry, PayoutEntry.ledger_id == WalletLedger.id)
        .where(WalletLedger.store_id == store_id, WalletLedger.user_id.in_(ids))
        .group_by(WalletLedger.user_id)
    ).all()
    ledger_map = {row.user_id: row for row in ledger_rows}

    access_rows = db.execute(
        select(
            StoreAccessHistory.user_id,
            func.count().label("visits"),
            func.min(StoreAccessHistory.accessed_at).label("first_access"),
            func.max(StoreAccessHistory.accessed_at).label("last_access"),
        )
        .where(StoreAccessHistory.store_id == store_id, StoreAccessHistory.user_id.in_(ids))
        .group_by(StoreAccessHistory.user_id)
    ).all()
    access_map = {row.user_id: row for row in access_rows}

    records: list[tuple[dict, datetime | None, datetime | None]] = []
    for user in users:
        receipt_row = receipt_map.get(user.id)
        ledger_row = ledger_map.get(user.id)
        access_row = access_map.get(user.id)
        status = "suspended" if user.deactivated_at is not None or user.deleted_at is not None else "active"
        first_access = access_row.first_access if access_row else None
        last_access = access_row.last_access if access_row else None
        item = {
            "id": str(user.id),
            "initials": _initials(user.full_name or user.email),
            "name": user.full_name or user.email,
            "email": user.email,
            "status": status,
            "firstAccess": _fmt_dt(first_access, date_only=True) if first_access else "",
            "lastAccess": _fmt_dt(last_access) if last_access else "",
            "visits": int(access_row.visits) if access_row else 0,
            "receipts": int(receipt_row.receipts or 0) if receipt_row else 0,
            "approvedReceipts": int(receipt_row.approved or 0) if receipt_row else 0,
            "rejectedReceipts": int(receipt_row.rejected or 0) if receipt_row else 0,
            "cashbackCents": int(ledger_row.granted or 0) if ledger_row else 0,
            "balanceCents": int(ledger_row.balance or 0) if ledger_row else 0,
            "tone": _tone(user.id),
            "relation": "registered" if ledger_row and ledger_row.entries else "accessed",
        }
        records.append((item, first_access, last_access))
    return records


@router.get("")
def list_store_users(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    sort_by: str = Query(default=""),
    sort_order: str = Query(default="desc"),
    db: Session = Depends(get_db),
):
    sort_field, sort_direction = resolve_sort(sort_by, sort_order, USER_SORTS, "last_access")
    status_filter = resolve_status(status, USER_STATUSES)
    needle = clean_search(search)
    ids = store_user_ids(db, store.id)
    if not ids:
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))

    stmt = select(User).where(User.id.in_(ids))
    if needle:
        like = f"%{needle}%"
        condition = or_(User.full_name.ilike(like), User.email.ilike(like))
        try:
            parsed_id = uuid.UUID(needle)
        except ValueError:
            pass
        else:
            condition = or_(condition, User.id == parsed_id)
        stmt = stmt.where(condition)
    if status_filter == "suspended":
        stmt = stmt.where(or_(User.deactivated_at.is_not(None), User.deleted_at.is_not(None)))
    elif status_filter == "active":
        stmt = stmt.where(User.deactivated_at.is_(None), User.deleted_at.is_(None))
    elif status_filter == "pending":
        # No store-user state maps to "pending"; return an honest empty page.
        return ok({"items": [], "total": 0}, meta=page_meta(page, page_size, 0))

    records = _bulk_user_items(db, store.id, list(db.scalars(stmt).all()))
    if sort_field == "name":
        records.sort(key=lambda record: record[0]["name"].casefold(), reverse=sort_direction == "desc")
    elif sort_field == "first_access":
        records.sort(key=lambda record: sort_key(record[1]), reverse=sort_direction == "desc")
    elif sort_field == "last_access":
        records.sort(key=lambda record: sort_key(record[2]), reverse=sort_direction == "desc")
    elif sort_field == "cashback_cents":
        records.sort(key=lambda record: record[0]["cashbackCents"], reverse=sort_direction == "desc")
    elif sort_field == "balance_cents":
        records.sort(key=lambda record: record[0]["balanceCents"], reverse=sort_direction == "desc")
    else:
        records.sort(key=lambda record: record[0]["status"], reverse=sort_direction == "desc")

    total = len(records)
    start = (page - 1) * page_size
    items = [record[0] for record in records[start : start + page_size]]
    return ok({"items": items, "total": total}, meta=page_meta(page, page_size, total))


@router.get("/{user_id}")
def get_store_user(user_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    user = db.get(User, user_id)
    if user is None or user.deleted_at is not None or not user_in_store(db, store.id, user_id):
        raise NotFound("User not found in this store.")
    visits = (
        db.scalar(
            select(func.count())
            .select_from(StoreAccessHistory)
            .where(StoreAccessHistory.store_id == store.id, StoreAccessHistory.user_id == user_id)
        )
        or 0
    )
    item = _user_item(db, store.id, user, int(visits))
    item["phone"] = user.phone_number or None
    item["registeredAt"] = _fmt_dt(user.created_at, date_only=True) or None
    return ok(item)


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
    stmt = select(Receipt).where(receipt_store_condition(store.id), Receipt.user_id == user_id)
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
