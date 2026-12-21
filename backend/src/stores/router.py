"""Store selection and store-scoped overview endpoints (spec section 13)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.admin.service import (
    _ACTION_LABELS,
    DEFAULT_CASHBACK_TARGET_CENTS,
    _fmt_dt,
    _safe_detail_text,
)
from src.auth.dependencies import require_roles
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.db.models import AuditLog, Offer, Payout, PayoutEntry, Receipt, Store, User, WalletLedger
from src.stores.dependencies import (
    AdminUserDep,
    StoreScopeDep,
    accessible_store_ids,
    record_store_access,
)
from src.stores.metrics import cashback_totals, receipt_store_condition, store_counts, store_offer_ids

router = APIRouter(tags=["stores"])
stores_router = APIRouter(prefix="/stores", tags=["stores"])


def _tone(value: str) -> str:
    palettes = {"a": "green", "b": "blue", "c": "purple"}
    return f"avatar-{palettes.get(value[:1].lower(), 'green')}"


def _initials(name: str) -> str:
    parts = [p for p in name.split() if p]
    return "".join(p[0].upper() for p in parts[:2]) or "ST"


def _store_item(db: Session, store: Store) -> dict:
    counts = store_counts(db, store.id)
    return {
        "id": str(store.id),
        "name": store.name,
        "location": store.location or "",
        "description": store.description or "",
        "status": store.status,
        "retailers": counts["retailers"],
        "users": counts["users"],
        "offers": counts["offers"],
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


def _range_bounds(start_date: date | None, end_date: date | None, now: datetime) -> tuple[datetime, datetime]:
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start = datetime.combine(start_date, time.min, tzinfo=UTC) if start_date else month_start
    if end_date:
        end = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC)
    else:
        end = now + timedelta(seconds=1)
    return start, end


@router.get("/me/stores")
def my_stores(user: AdminUserDep, db: Session = Depends(get_db)):
    """Stores the caller may access; empty list (not 403) when an admin has none."""
    items = [_store_item(db, store) for store in _visible_stores(db, user)]
    return ok({"items": items, "total": len(items)})


@stores_router.get("")
def list_stores(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    user: User = Depends(require_roles("admin", "super_admin")),
    db: Session = Depends(get_db),
):
    items = [_store_item(db, store) for store in _visible_stores(db, user)]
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
    counts = store_counts(db, store.id)
    return ok(
        {
            "id": str(store.id),
            "name": store.name,
            "description": store.description or "",
            "location": store.location or "",
            "status": store.status,
            "retailerCount": counts["retailers"],
            "userCount": counts["users"],
            "offerCount": counts["offers"],
            "createdAt": store.created_at.isoformat(),
        }
    )


@stores_router.get("/{store_id}/dashboard")
def store_dashboard(
    store: StoreScopeDep,
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    now = datetime.now(UTC)
    range_start, range_end = _range_bounds(start_date, end_date, now)

    receipts = db.scalars(
        select(Receipt).where(
            receipt_store_condition(store.id),
            Receipt.submitted_at >= range_start,
            Receipt.submitted_at < range_end,
        )
    ).all()
    statuses = {"submitted": len(receipts), "approved": 0, "pending": 0, "rejected": 0}
    for receipt in receipts:
        if receipt.status in ("APPROVED", "PAID"):
            statuses["approved"] += 1
        elif receipt.status in ("SUBMITTED", "REVIEWING"):
            statuses["pending"] += 1
        elif receipt.status == "REJECTED":
            statuses["rejected"] += 1

    totals = cashback_totals(db, store.id)
    counts = store_counts(db, store.id)

    offer_ids = store_offer_ids(db, store.id)
    offers = list(db.scalars(select(Offer).where(Offer.id.in_(offer_ids))).all()) if offer_ids else []
    active_offers = sum(1 for offer in offers if offer.active and offer.starts_at <= now < offer.ends_at)
    inactive_offers = len(offers) - active_offers

    requested_payouts = (
        db.scalar(
            select(func.count(func.distinct(Payout.id)))
            .select_from(Payout)
            .join(PayoutEntry, PayoutEntry.payout_id == Payout.id)
            .join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
            .where(WalletLedger.store_id == store.id, Payout.status == "REQUESTED")
        )
        or 0
    )

    # Approved receipts per day, last 7 days vs previous 7, scoped to the store.
    activity_series = []
    start_d = (now - timedelta(days=6)).date()
    end_d = now.date()
    window_start = start_d - timedelta(days=7)
    rows = db.execute(
        select(func.date(Receipt.submitted_at), func.count())
        .where(
            receipt_store_condition(store.id),
            Receipt.status.in_(["APPROVED", "PAID"]),
            func.date(Receipt.submitted_at) >= window_start,
            func.date(Receipt.submitted_at) <= end_d,
        )
        .group_by(func.date(Receipt.submitted_at))
    ).all()
    counts_by_day = {str(row[0]): int(row[1]) for row in rows}
    for index in range(7):
        day = start_d + timedelta(days=index)
        previous = day - timedelta(days=7)
        activity_series.append(
            {
                "label": day.strftime("%a"),
                "value": counts_by_day.get(str(day), 0),
                "previousValue": counts_by_day.get(str(previous), 0),
            }
        )

    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    distributed_month = (
        db.scalar(
            select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
                WalletLedger.store_id == store.id,
                WalletLedger.amount_cents > 0,
                WalletLedger.created_at >= month_start,
            )
        )
        or 0
    )
    if now.month == 12:
        next_month = now.replace(year=now.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    else:
        next_month = now.replace(month=now.month + 1, day=1, hour=0, minute=0, second=0, microsecond=0)
    days_remaining = max(0, (next_month.date() - now.date()).days)
    target = DEFAULT_CASHBACK_TARGET_CENTS
    percent = min(100, int(int(distributed_month) * 100 / target)) if target else 0

    activity_rows = db.scalars(
        select(AuditLog).where(AuditLog.store_id == store.id).order_by(AuditLog.created_at.desc()).limit(5)
    ).all()
    recent_activity = [
        {
            "icon": {"receipt": "RC", "cashback_transaction": "CB", "offer": "OF", "payout": "PO"}.get(row.entity_type, "OV"),
            "title": _ACTION_LABELS.get(row.action, row.action),
            "detail": _safe_detail_text(row),
            "time": _fmt_dt(row.created_at),
        }
        for row in activity_rows
    ]

    metrics = [
        {
            "label": "Store users",
            "value": str(counts["users"]),
            "change": "0%",
            "trend": "neutral",
            "icon": "CU",
            "tone": "tone-green",
        },
        {
            "label": "Receipts approved",
            "value": str(statuses["approved"]),
            "change": "0%",
            "trend": "neutral",
            "icon": "RC",
            "tone": "tone-green",
        },
        {
            "label": "Cashback distributed",
            "value": str(totals["grantedCents"]),
            "change": "0%",
            "trend": "neutral",
            "icon": "CB",
            "tone": "tone-blue",
        },
        {
            "label": "Requested payouts",
            "value": str(int(requested_payouts)),
            "change": "0%",
            "trend": "neutral",
            "icon": "PO",
            "tone": "tone-amber",
        },
    ]

    return ok(
        {
            "metrics": metrics,
            "activitySeries": activity_series,
            "cashbackGoal": {
                "distributedCents": int(distributed_month),
                "targetCents": target,
                "percent": percent,
                "daysRemaining": days_remaining,
            },
            "receiptBreakdown": statuses,
            "cashbackBreakdown": totals,
            "offers": {"active": active_offers, "inactive": inactive_offers},
            "retailerCount": counts["retailers"],
            "userCount": counts["users"],
            "recentActivity": recent_activity,
        }
    )


@stores_router.get("/{store_id}/activity")
def store_activity(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    stmt = select(AuditLog).where(AuditLog.store_id == store.id)
    if start_date:
        stmt = stmt.where(AuditLog.created_at >= datetime.combine(start_date, time.min, tzinfo=UTC))
    if end_date:
        stmt = stmt.where(AuditLog.created_at < datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=UTC))
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(AuditLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    items = [
        {
            "id": str(row.id),
            "actor": row.actor_kind,
            "action": row.action,
            "detail": _safe_detail_text(row),
            "time": _fmt_dt(row.created_at),
            "scope": row.entity_type,
        }
        for row in rows
    ]
    return ok({"items": items, "total": int(total)}, meta=page_meta(page, page_size, int(total)))
