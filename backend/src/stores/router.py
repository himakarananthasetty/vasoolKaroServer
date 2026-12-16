"""Store selection and store-scoped overview endpoints (spec section 13)."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.db.models import AuditLog, Offer, Receipt, Store, WalletLedger
from src.stores.dependencies import (
    AdminUserDep,
    StoreScopeDep,
    accessible_store_ids,
    record_store_access,
)

router = APIRouter(tags=["stores"])
stores_router = APIRouter(prefix="/stores", tags=["stores"])


def _tone(value: str) -> str:
    return f"avatar-{ ({'a': 'green', 'b': 'blue', 'c': 'purple'}.get(value[0].lower(), 'green')) }"


def _initials(name: str) -> str:
    parts = [p for p in name.split() if p]
    return "".join(p[0].upper() for p in parts[:2]) or "ST"


def _store_item(store: Store) -> dict:
    # No store-retailer link exists yet: report 0 rather than inventing a global count.
    return {
        "id": str(store.id),
        "name": store.name,
        "location": store.location or "",
        "description": store.description or "",
        "status": store.status,
        "retailers": 0,
        "tone": _tone(store.name),
        "initials": _initials(store.name),
    }


def _visible_stores(db: Session, user) -> list[Store]:
    ids = accessible_store_ids(db, user)
    if ids is None:
        return list(db.scalars(select(Store).order_by(Store.name)).all())
    if not ids:
        return []
    return list(db.scalars(select(Store).where(Store.id.in_(ids)).order_by(Store.name)).all())


@router.get("/me/stores")
def my_stores(user: AdminUserDep, db: Session = Depends(get_db)):
    """Stores the caller may access; empty list (not 403) when an admin has none."""
    items = [_store_item(store) for store in _visible_stores(db, user)]
    return ok({"items": items, "total": len(items)})


@stores_router.get("")
def list_stores(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    user: AdminUserDep = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
):
    items = [_store_item(store) for store in _visible_stores(db, user)]
    if search.strip():
        needle = search.strip().lower()
        items = [item for item in items if needle in item["name"].lower() or needle in item["location"].lower()]
    total = len(items)
    start = (page - 1) * page_size
    return ok({"items": items[start : start + page_size], "total": total}, meta=page_meta(page, page_size, total))


@stores_router.get("/{store_id}")
def get_store(store: StoreScopeDep, user: AdminUserDep, db: Session = Depends(get_db)):
    record_store_access(db, store.id, user.id)
    db.commit()
    return ok(
        {
            "id": str(store.id),
            "name": store.name,
            "description": store.description or "",
            "location": store.location or "",
            "status": store.status,
            "retailerCount": 0,
            "userCount": 0,
            "offerCount": 0,
            "createdAt": store.created_at.isoformat(),
        }
    )


@stores_router.get("/{store_id}/dashboard")
def store_dashboard(store: StoreScopeDep, db: Session = Depends(get_db)):
    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    receipts = db.scalars(select(Receipt).where(Receipt.store_id == store.id, Receipt.submitted_at >= month_start)).all()
    statuses = {"submitted": 0, "approved": 0, "pending": 0, "rejected": 0}
    for receipt in receipts:
        statuses["submitted"] += 1
        if receipt.status in ("APPROVED", "PAID"):
            statuses["approved"] += 1
        elif receipt.status in ("SUBMITTED", "REVIEWING"):
            statuses["pending"] += 1
        elif receipt.status == "REJECTED":
            statuses["rejected"] += 1
    ledger = db.scalars(
        select(WalletLedger).where(WalletLedger.store_id == store.id, WalletLedger.created_at >= month_start)
    ).all()
    granted = sum(r.amount_cents for r in ledger if r.amount_cents > 0)
    revoked = sum(-r.amount_cents for r in ledger if r.amount_cents < 0)
    users = db.scalar(select(func.count(func.distinct(Receipt.user_id))).where(Receipt.store_id == store.id)) or 0
    offers = db.scalar(select(func.count()).select_from(Offer).where(Offer.active.is_(True), Offer.ends_at > now)) or 0
    return ok(
        {
            "metrics": [
                {
                    "label": "Store users",
                    "value": str(users),
                    "change": "",
                    "trend": "neutral",
                    "icon": "CU",
                    "tone": "tone-green",
                }
            ],
            "activitySeries": [],
            "cashbackGoal": {
                "distributedCents": int(granted - revoked),
                "targetCents": 0,
                "percent": 0,
                "daysRemaining": 0,
            },
            "receiptBreakdown": statuses,
            "cashbackBreakdown": {
                "grantedCents": int(granted),
                "pendingCents": 0,
                "availableCents": int(granted - revoked),
                "redeemedCents": 0,
                "revokedCents": int(revoked),
            },
            "offers": {"active": int(offers), "inactive": 0},
            "retailerCount": 0,
            "userCount": int(users),
            "recentActivity": [],
        }
    )


@stores_router.get("/{store_id}/activity")
def store_activity(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    total = db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.store_id == store.id)) or 0
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.store_id == store.id)
        .order_by(AuditLog.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items = [
        {
            "id": str(row.id),
            "actor": row.actor_kind,
            "action": row.action,
            "detail": str(row.detail),
            "time": row.created_at.isoformat(),
            "scope": row.entity_type,
        }
        for row in rows
    ]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))
