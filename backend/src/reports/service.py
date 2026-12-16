"""Read-only reports queries: overview, trends, store performance and tables."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy import Text, case, cast, distinct, false, func, or_, select
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.elements import ColumnElement

from src.core.errors import ReportExportTooLarge
from src.db.models import (
    CashbackTransaction,
    Offer,
    Payout,
    PayoutEntry,
    Receipt,
    Store,
    User,
    WalletLedger,
)
from src.reports.context import (
    RECEIPT_STATUS_FILTERS,
    SQL_TZ,
    ReportContext,
    iso_utc,
    scope_condition,
    text_match,
)

APPROVED_RECEIPT_STATUSES = ("APPROVED", "PAID")
PENDING_RECEIPT_STATUSES = ("SUBMITTED", "REVIEWING")
PAYOUT_REPORT_STATUSES = ("requested", "paid", "cancelled")
RECEIPT_REPORT_SORTS = ("submitted_at", "amount_cents", "status", "customer_name", "retailer_name")
CASHBACK_REPORT_SORTS = ("created_at", "amount_cents", "recipient_type")
RETAILER_REPORT_SORTS = ("cashback_issued_cents", "receipts_count", "approval_rate", "active_offers")
OFFER_REPORT_SORTS = ("claims", "cashback_issued_cents", "budget_utilization")
PAYOUT_REPORT_SORTS = ("requested_at", "amount_cents", "status")
STORE_PERF_SORTS = (
    "receipts_submitted",
    "receipts_approved",
    "approval_rate",
    "cashback_issued_cents",
    "payouts_total_cents",
    "active_users",
)


# ---------------------------------------------------------------------------
# Shared filter builders
# ---------------------------------------------------------------------------


def _receipt_conditions(ctx: ReportContext, *, apply_status: bool = True) -> list[ColumnElement]:
    conditions: list[ColumnElement] = [
        Receipt.submitted_at >= ctx.start_utc,
        Receipt.submitted_at < ctx.end_utc,
    ]
    store_cond = scope_condition(ctx, Receipt.store_id)
    if store_cond is not None:
        conditions.append(store_cond)
    if ctx.retailer_id is not None:
        conditions.append(Receipt.offer_id.in_(select(Offer.id).where(Offer.owner_id == ctx.retailer_id)))
    if apply_status and ctx.status in RECEIPT_STATUS_FILTERS:
        conditions.append(Receipt.status.in_(RECEIPT_STATUS_FILTERS[ctx.status]))
    return conditions


def _retailer_ledger_condition(ctx: ReportContext) -> ColumnElement | None:
    if ctx.retailer_id is None:
        return None
    retailer_receipts = (
        select(Receipt.id)
        .select_from(Receipt)
        .join(Offer, Offer.id == Receipt.offer_id)
        .where(Offer.owner_id == ctx.retailer_id)
    )
    return or_(WalletLedger.user_id == ctx.retailer_id, WalletLedger.source_id.in_(retailer_receipts))


def _ledger_conditions(ctx: ReportContext) -> list[ColumnElement]:
    conditions: list[ColumnElement] = [
        WalletLedger.created_at >= ctx.start_utc,
        WalletLedger.created_at < ctx.end_utc,
    ]
    store_cond = scope_condition(ctx, WalletLedger.store_id)
    if store_cond is not None:
        conditions.append(store_cond)
    retailer_cond = _retailer_ledger_condition(ctx)
    if retailer_cond is not None:
        conditions.append(retailer_cond)
    return conditions


def _payout_scope_condition(ctx: ReportContext) -> ColumnElement | None:
    if ctx.store_filter is None and ctx.store_ids is None and ctx.retailer_id is None:
        return None
    sub = select(PayoutEntry.payout_id).select_from(PayoutEntry).join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
    inner: list[ColumnElement] = []
    if ctx.store_filter is not None:
        inner.append(WalletLedger.store_id == ctx.store_filter)
    elif ctx.store_ids is not None:
        inner.append(WalletLedger.store_id.in_(ctx.store_ids) if ctx.store_ids else false())
    if ctx.retailer_id is not None:
        sub = sub.outerjoin(Receipt, Receipt.id == WalletLedger.source_id).outerjoin(Offer, Offer.id == Receipt.offer_id)
        inner.append(or_(WalletLedger.user_id == ctx.retailer_id, Offer.owner_id == ctx.retailer_id))
    if inner:
        sub = sub.where(*inner)
    return Payout.id.in_(sub)


def _payout_conditions(ctx: ReportContext, *, apply_status: bool = True) -> list[ColumnElement]:
    conditions: list[ColumnElement] = [
        Payout.requested_at >= ctx.start_utc,
        Payout.requested_at < ctx.end_utc,
    ]
    scope_cond = _payout_scope_condition(ctx)
    if scope_cond is not None:
        conditions.append(scope_cond)
    if apply_status and ctx.status in PAYOUT_REPORT_STATUSES:
        conditions.append(Payout.status == ctx.status.upper())
    return conditions


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def overview(db: Session, ctx: ReportContext) -> dict[str, Any]:
    receipt_conditions = _receipt_conditions(ctx, apply_status=False)
    counts = db.execute(
        select(
            func.count(Receipt.id).label("submitted"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), 1), else_=0)).label("approved"),
            func.sum(case((Receipt.status.in_(PENDING_RECEIPT_STATUSES), 1), else_=0)).label("pending"),
            func.sum(case((Receipt.status == "REJECTED", 1), else_=0)).label("rejected"),
            func.count(distinct(Receipt.user_id)).label("users"),
            func.count(distinct(Offer.owner_id)).label("retailers"),
        )
        .select_from(Receipt)
        .join(Offer, Offer.id == Receipt.offer_id)
        .where(*receipt_conditions)
    ).one()

    issued = (
        db.scalar(
            select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
                *_ledger_conditions(ctx), WalletLedger.amount_cents > 0
            )
        )
        or 0
    )

    payout_conditions = _payout_conditions(ctx, apply_status=False)
    payout_row = db.execute(
        select(
            func.coalesce(func.sum(case((Payout.status != "CANCELLED", Payout.amount_cents), else_=0)), 0).label("total_cents"),
            func.sum(case((Payout.status == "REQUESTED", 1), else_=0)).label("pending_count"),
            func.coalesce(func.sum(case((Payout.status == "PAID", Payout.amount_cents), else_=0)), 0).label("redeemed_cents"),
        )
        .select_from(Payout)
        .where(*payout_conditions)
    ).one()

    offer_conditions: list[ColumnElement] = [
        Offer.active.is_(True),
        Offer.starts_at <= ctx.now_utc,
        Offer.ends_at > ctx.now_utc,
    ]
    if ctx.retailer_id is not None:
        offer_conditions.append(Offer.owner_id == ctx.retailer_id)
    store_offer_scope = scope_condition(ctx, Receipt.store_id)
    if store_offer_scope is not None:
        offer_conditions.append(Offer.id.in_(select(Receipt.offer_id).where(store_offer_scope)))
    active_offers = db.scalar(select(func.count(Offer.id)).where(*offer_conditions)) or 0

    issued_cents = int(issued)
    redeemed_cents = int(payout_row.redeemed_cents)
    return {
        "receipts": {
            "submitted": int(counts.submitted or 0),
            "approved": int(counts.approved or 0),
            "rejected": int(counts.rejected or 0),
            "pending": int(counts.pending or 0),
        },
        "cashback": {
            "issued_cents": issued_cents,
            "redeemed_cents": redeemed_cents,
            "outstanding_cents": max(0, issued_cents - redeemed_cents),
        },
        "retailers": int(counts.retailers or 0),
        "active_offers": int(active_offers),
        "users": int(counts.users or 0),
        "payouts": {
            "total_cents": int(payout_row.total_cents or 0),
            "pending_count": int(payout_row.pending_count or 0),
        },
    }


# ---------------------------------------------------------------------------
# Trends
# ---------------------------------------------------------------------------


def _bucket_key(value: Any) -> str:
    if hasattr(value, "strftime"):
        return str(value.strftime("%Y-%m-%d"))
    return str(value)[:10]


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _next_month(day: date) -> date:
    if day.month == 12:
        return day.replace(year=day.year + 1, month=1, day=1)
    return day.replace(month=day.month + 1, day=1)


def _bucket_starts(start_d: date, end_d: date, granularity: str) -> list[date]:
    buckets: list[date] = []
    if granularity == "day":
        cursor = start_d
        while cursor <= end_d:
            buckets.append(cursor)
            cursor += timedelta(days=1)
    elif granularity == "week":
        cursor = _week_start(start_d)
        while cursor <= end_d:
            buckets.append(cursor)
            cursor += timedelta(days=7)
    elif granularity == "month":
        cursor = start_d.replace(day=1)
        while cursor <= end_d:
            buckets.append(cursor)
            cursor = _next_month(cursor)
    else:
        cursor = start_d.replace(month=1, day=1)
        while cursor <= end_d:
            buckets.append(cursor)
            cursor = cursor.replace(year=cursor.year + 1, month=1, day=1)
    return buckets


def trends(db: Session, ctx: ReportContext) -> dict[str, Any]:
    days = (ctx.end_date - ctx.start_date).days + 1
    if days <= 31:
        granularity = "day"
    elif days <= 120:
        granularity = "week"
    else:
        granularity = "month"
    buckets = _bucket_starts(ctx.start_date, ctx.end_date, granularity)
    if len(buckets) > 400:
        granularity = "year"
        buckets = _bucket_starts(ctx.start_date, ctx.end_date, granularity)

    receipt_bucket = func.date_trunc(granularity, func.timezone(SQL_TZ, Receipt.submitted_at))
    receipt_rows = db.execute(
        select(
            receipt_bucket.label("bucket"),
            func.count(Receipt.id).label("submitted"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), 1), else_=0)).label("approved"),
            func.sum(case((Receipt.status == "REJECTED", 1), else_=0)).label("rejected"),
        )
        .select_from(Receipt)
        .where(*_receipt_conditions(ctx, apply_status=False))
        .group_by(receipt_bucket)
    ).all()
    receipt_map = {_bucket_key(row.bucket): row for row in receipt_rows}

    ledger_bucket = func.date_trunc(granularity, func.timezone(SQL_TZ, WalletLedger.created_at))
    ledger_rows = db.execute(
        select(
            ledger_bucket.label("bucket"),
            func.coalesce(func.sum(case((WalletLedger.amount_cents > 0, WalletLedger.amount_cents), else_=0)), 0).label(
                "issued"
            ),
        )
        .select_from(WalletLedger)
        .where(*_ledger_conditions(ctx))
        .group_by(ledger_bucket)
    ).all()
    ledger_map = {_bucket_key(row.bucket): int(row.issued or 0) for row in ledger_rows}

    payout_bucket = func.date_trunc(granularity, func.timezone(SQL_TZ, Payout.requested_at))
    payout_rows = db.execute(
        select(
            payout_bucket.label("bucket"),
            func.coalesce(func.sum(case((Payout.status != "CANCELLED", Payout.amount_cents), else_=0)), 0).label(
                "payouts_total_cents"
            ),
            func.count(Payout.id).label("payouts_count"),
            func.coalesce(func.sum(case((Payout.status == "PAID", Payout.amount_cents), else_=0)), 0).label("redeemed"),
        )
        .select_from(Payout)
        .where(*_payout_conditions(ctx, apply_status=False))
        .group_by(payout_bucket)
    ).all()
    payout_map = {_bucket_key(row.bucket): row for row in payout_rows}

    points: list[dict[str, Any]] = []
    for bucket in buckets:
        key = bucket.strftime("%Y-%m-%d")
        receipt_row = receipt_map.get(key)
        payout_row = payout_map.get(key)
        points.append(
            {
                "date": key,
                "receipts_submitted": int(receipt_row.submitted or 0) if receipt_row else 0,
                "receipts_approved": int(receipt_row.approved or 0) if receipt_row else 0,
                "receipts_rejected": int(receipt_row.rejected or 0) if receipt_row else 0,
                "cashback_issued_cents": int(ledger_map.get(key, 0)),
                "cashback_redeemed_cents": int(payout_row.redeemed or 0) if payout_row else 0,
                "payouts_total_cents": int(payout_row.payouts_total_cents or 0) if payout_row else 0,
                "payouts_count": int(payout_row.payouts_count or 0) if payout_row else 0,
            }
        )
    return {"granularity": granularity, "points": points}


# ---------------------------------------------------------------------------
# Store performance
# ---------------------------------------------------------------------------


def _authorized_stores(db: Session, ctx: ReportContext) -> list[Store]:
    if ctx.store_filter is not None:
        return [ctx.store_obj] if ctx.store_obj is not None else []
    if ctx.store_ids is None:
        return list(db.scalars(select(Store).order_by(Store.name)).all())
    if not ctx.store_ids:
        return []
    return list(db.scalars(select(Store).where(Store.id.in_(ctx.store_ids)).order_by(Store.name)).all())


def store_performance(db: Session, ctx: ReportContext) -> dict[str, Any]:
    stores = _authorized_stores(db, ctx)
    if not stores:
        return {"items": [], "total": 0}

    receipt_rows = db.execute(
        select(
            Receipt.store_id.label("store_id"),
            func.count(Receipt.id).label("submitted"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), 1), else_=0)).label("approved"),
            func.count(distinct(Receipt.user_id)).label("active_users"),
        )
        .select_from(Receipt)
        .where(*_receipt_conditions(ctx, apply_status=False))
        .group_by(Receipt.store_id)
    ).all()
    receipt_map = {row.store_id: row for row in receipt_rows}

    ledger_rows = db.execute(
        select(
            WalletLedger.store_id.label("store_id"),
            func.coalesce(func.sum(case((WalletLedger.amount_cents > 0, WalletLedger.amount_cents), else_=0)), 0).label(
                "issued"
            ),
        )
        .select_from(WalletLedger)
        .where(*_ledger_conditions(ctx))
        .group_by(WalletLedger.store_id)
    ).all()
    ledger_map = {row.store_id: int(row.issued or 0) for row in ledger_rows}

    payout_conditions: list[ColumnElement] = [
        Payout.requested_at >= ctx.start_utc,
        Payout.requested_at < ctx.end_utc,
        Payout.status != "CANCELLED",
        WalletLedger.amount_cents > 0,
    ]
    ledger_store_scope = scope_condition(ctx, WalletLedger.store_id)
    if ledger_store_scope is not None:
        payout_conditions.append(ledger_store_scope)
    retailer_ledger = _retailer_ledger_condition(ctx)
    if retailer_ledger is not None:
        payout_conditions.append(retailer_ledger)
    payout_pairs = (
        select(
            WalletLedger.store_id.label("store_id"),
            Payout.id.label("payout_id"),
            Payout.amount_cents.label("amount"),
        )
        .select_from(PayoutEntry)
        .join(Payout, Payout.id == PayoutEntry.payout_id)
        .join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
        .where(*payout_conditions)
        .distinct()
        .subquery()
    )
    payout_rows = db.execute(
        select(
            payout_pairs.c.store_id.label("store_id"),
            func.coalesce(func.sum(case((payout_pairs.c.amount.is_not(None), payout_pairs.c.amount), else_=0)), 0).label(
                "total"
            ),
        ).group_by(payout_pairs.c.store_id)
    ).all()
    payout_map = {row.store_id: int(row.total or 0) for row in payout_rows}

    items: list[dict[str, Any]] = []
    for store in stores:
        receipt_row = receipt_map.get(store.id)
        submitted = int(receipt_row.submitted or 0) if receipt_row else 0
        approved = int(receipt_row.approved or 0) if receipt_row else 0
        items.append(
            {
                "store_id": str(store.id),
                "store_name": store.name,
                "location": store.location or None,
                "receipts_submitted": submitted,
                "receipts_approved": approved,
                "approval_rate": round(approved / submitted, 4) if submitted else None,
                "cashback_issued_cents": ledger_map.get(store.id, 0),
                "payouts_total_cents": payout_map.get(store.id, 0),
                "active_users": int(receipt_row.active_users or 0) if receipt_row else 0,
            }
        )

    sort_by = ctx.sort_by or "cashback_issued_cents"
    reverse = ctx.sort_order == "desc"

    def _key(row: dict[str, Any]) -> tuple[int, Any]:
        value = row.get(sort_by)
        if value is None:
            return (1, 0)
        return (0, value)

    items.sort(key=_key, reverse=reverse)
    return {"items": items, "total": len(items)}


# ---------------------------------------------------------------------------
# Table reports
# ---------------------------------------------------------------------------


def _paged_rows(
    db: Session,
    stmt: Any,
    ctx: ReportContext,
    *,
    sort_column: Any,
    export: bool,
) -> tuple[list[Any], int]:
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    if export and total > 50_000:
        raise ReportExportTooLarge()
    order = sort_column.asc() if ctx.sort_order == "asc" else sort_column.desc()
    ordered = stmt.order_by(order)
    if not export:
        ordered = ordered.offset((ctx.page - 1) * ctx.page_size).limit(ctx.page_size)
    return list(db.execute(ordered).all()), int(total)


def receipts_report(db: Session, ctx: ReportContext, *, export: bool = False) -> dict[str, Any]:
    customer = aliased(User, name="report_customer")
    retailer_user = aliased(User, name="report_retailer")
    customer_name = func.coalesce(customer.full_name, customer.email)
    retailer_name = func.coalesce(retailer_user.business_name, retailer_user.full_name, Offer.merchant_name)
    conditions = _receipt_conditions(ctx, apply_status=True)
    if ctx.search:
        conditions.append(
            or_(
                text_match(cast(Receipt.id, Text), ctx.search),
                text_match(customer_name, ctx.search),
                text_match(retailer_name, ctx.search),
            )
        )
    stmt = (
        select(
            Receipt.id.label("id"),
            customer_name.label("customer_name"),
            retailer_name.label("retailer_name"),
            Offer.title.label("offer_title"),
            Receipt.total_cents.label("amount_cents"),
            Receipt.cashback_cents.label("cashback_cents"),
            Receipt.status.label("status"),
            Store.name.label("store_name"),
            Receipt.submitted_at.label("submitted_at"),
            Receipt.decided_at.label("reviewed_at"),
        )
        .select_from(Receipt)
        .join(Offer, Offer.id == Receipt.offer_id)
        .join(customer, customer.id == Receipt.user_id)
        .outerjoin(retailer_user, retailer_user.id == Offer.owner_id)
        .outerjoin(Store, Store.id == Receipt.store_id)
        .where(*conditions)
    )
    sort_map = {
        "submitted_at": Receipt.submitted_at,
        "amount_cents": Receipt.total_cents,
        "status": Receipt.status,
        "customer_name": customer_name,
        "retailer_name": retailer_name,
    }
    rows, total = _paged_rows(
        db,
        stmt,
        ctx,
        sort_column=sort_map[ctx.sort_by or "submitted_at"],
        export=export,
    )
    items = [
        {
            "id": str(row.id),
            "customer_name": row.customer_name or "",
            "retailer_name": row.retailer_name or "",
            "offer_title": row.offer_title,
            "amount_cents": int(row.amount_cents),
            "cashback_cents": int(row.cashback_cents),
            "status": str(row.status).lower(),
            "store_name": row.store_name,
            "submitted_at": iso_utc(row.submitted_at),
            "reviewed_at": iso_utc(row.reviewed_at),
        }
        for row in rows
    ]
    return {"items": items, "total": total}


def cashback_report(db: Session, ctx: ReportContext, *, export: bool = False) -> dict[str, Any]:
    running = func.sum(WalletLedger.amount_cents).over(
        partition_by=WalletLedger.user_id,
        order_by=(WalletLedger.created_at, WalletLedger.id),
    )
    ledger_sub = select(
        WalletLedger.id.label("id"),
        WalletLedger.user_id.label("user_id"),
        WalletLedger.store_id.label("store_id"),
        WalletLedger.entry_type.label("entry_type"),
        WalletLedger.amount_cents.label("amount_cents"),
        WalletLedger.source_id.label("source_id"),
        WalletLedger.description.label("description"),
        WalletLedger.created_at.label("created_at"),
        running.label("running_balance"),
    ).subquery()
    ledger = ledger_sub.c
    tx = aliased(CashbackTransaction, name="cashback_tx")
    recipient = aliased(User, name="cashback_recipient")
    actor = aliased(User, name="cashback_actor")

    recipient_name = func.coalesce(recipient.business_name, recipient.full_name, recipient.email)
    recipient_type = case(
        (tx.recipient_type.is_not(None), tx.recipient_type),
        (recipient.account_type == "retailer", "retailer"),
        else_="user",
    )
    entry_type = case((ledger.entry_type.in_(("STORE_REVOKE", "REVERSAL")), "revoke"), else_="grant")
    reason = func.coalesce(tx.reason, ledger.description, "")
    amount = func.abs(ledger.amount_cents)
    balance = func.coalesce(tx.balance_cents, ledger.running_balance)
    performed_by = func.coalesce(actor.full_name, actor.email)

    conditions: list[ColumnElement] = [
        ledger.created_at >= ctx.start_utc,
        ledger.created_at < ctx.end_utc,
    ]
    store_cond = scope_condition(ctx, ledger.store_id)
    if store_cond is not None:
        conditions.append(store_cond)
    if ctx.retailer_id is not None:
        retailer_receipts = (
            select(Receipt.id)
            .select_from(Receipt)
            .join(Offer, Offer.id == Receipt.offer_id)
            .where(Offer.owner_id == ctx.retailer_id)
        )
        conditions.append(or_(ledger.user_id == ctx.retailer_id, ledger.source_id.in_(retailer_receipts)))
    if ctx.search:
        conditions.append(or_(text_match(recipient_name, ctx.search), text_match(reason, ctx.search)))

    stmt = (
        select(
            ledger.id.label("id"),
            entry_type.label("type"),
            recipient_type.label("recipient_type"),
            recipient_name.label("recipient_name"),
            amount.label("amount_cents"),
            balance.label("balance_cents"),
            reason.label("reason"),
            performed_by.label("performed_by"),
            Store.name.label("store_name"),
            ledger.created_at.label("created_at"),
        )
        .select_from(ledger_sub)
        .outerjoin(tx, tx.ledger_id == ledger.id)
        .join(recipient, recipient.id == ledger.user_id)
        .outerjoin(actor, actor.id == tx.performed_by)
        .outerjoin(Store, Store.id == ledger.store_id)
        .where(*conditions)
    )
    sort_map = {
        "created_at": ledger.created_at,
        "amount_cents": amount,
        "recipient_type": recipient_type,
    }
    rows, total = _paged_rows(
        db,
        stmt,
        ctx,
        sort_column=sort_map[ctx.sort_by or "created_at"],
        export=export,
    )
    items = [
        {
            "id": str(row.id),
            "type": row.type,
            "recipient_type": row.recipient_type,
            "recipient_name": row.recipient_name or "",
            "amount_cents": int(row.amount_cents),
            "balance_cents": int(row.balance_cents),
            "reason": row.reason or "",
            "performed_by": row.performed_by,
            "store_name": row.store_name,
            "created_at": iso_utc(row.created_at),
        }
        for row in rows
    ]
    return {"items": items, "total": total}


def _store_offer_scope_condition(ctx: ReportContext) -> ColumnElement | None:
    store_cond = scope_condition(ctx, Receipt.store_id)
    if store_cond is None:
        return None
    return Offer.id.in_(select(Receipt.offer_id).where(store_cond))


def retailers_report(db: Session, ctx: ReportContext, *, export: bool = False) -> dict[str, Any]:
    receipt_conditions = _receipt_conditions(ctx, apply_status=False) + [Offer.owner_id.is_not(None)]
    receipt_stats = (
        select(
            Offer.owner_id.label("retailer_id"),
            func.count(Receipt.id).label("receipts_count"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), 1), else_=0)).label("approved_count"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), Receipt.cashback_cents), else_=0)).label(
                "cashback_issued_cents"
            ),
        )
        .select_from(Receipt)
        .join(Offer, Offer.id == Receipt.offer_id)
        .where(*receipt_conditions)
        .group_by(Offer.owner_id)
        .subquery()
    )

    payout_conditions: list[ColumnElement] = [
        Payout.requested_at >= ctx.start_utc,
        Payout.requested_at < ctx.end_utc,
        Payout.status != "CANCELLED",
        WalletLedger.amount_cents > 0,
        Offer.owner_id.is_not(None),
    ]
    ledger_store_scope = scope_condition(ctx, WalletLedger.store_id)
    if ledger_store_scope is not None:
        payout_conditions.append(ledger_store_scope)
    if ctx.retailer_id is not None:
        payout_conditions.append(Offer.owner_id == ctx.retailer_id)
    payout_pairs = (
        select(
            Offer.owner_id.label("retailer_id"),
            Payout.id.label("payout_id"),
            Payout.amount_cents.label("amount"),
        )
        .select_from(WalletLedger)
        .join(Receipt, Receipt.id == WalletLedger.source_id)
        .join(Offer, Offer.id == Receipt.offer_id)
        .join(PayoutEntry, PayoutEntry.ledger_id == WalletLedger.id)
        .join(Payout, Payout.id == PayoutEntry.payout_id)
        .where(*payout_conditions)
        .distinct()
        .subquery()
    )
    payout_stats = (
        select(
            payout_pairs.c.retailer_id.label("retailer_id"),
            func.coalesce(func.sum(case((payout_pairs.c.amount.is_not(None), payout_pairs.c.amount), else_=0)), 0).label(
                "payouts_total_cents"
            ),
        )
        .group_by(payout_pairs.c.retailer_id)
        .subquery()
    )

    offer_conditions: list[ColumnElement] = [
        Offer.owner_id.is_not(None),
        Offer.active.is_(True),
        Offer.starts_at <= ctx.now_utc,
        Offer.ends_at > ctx.now_utc,
    ]
    if ctx.retailer_id is not None:
        offer_conditions.append(Offer.owner_id == ctx.retailer_id)
    store_offer_scope = _store_offer_scope_condition(ctx)
    if store_offer_scope is not None:
        offer_conditions.append(store_offer_scope)
    active_offers = (
        select(
            Offer.owner_id.label("retailer_id"),
            func.count(Offer.id).label("active_offers"),
        )
        .where(*offer_conditions)
        .group_by(Offer.owner_id)
        .subquery()
    )

    name_expr = func.coalesce(User.business_name, User.full_name, User.email)
    base_conditions: list[ColumnElement] = [
        User.account_type == "retailer",
        User.deleted_at.is_(None),
    ]
    if ctx.retailer_id is not None:
        base_conditions.append(User.id == ctx.retailer_id)
    store_offer_store_cond = scope_condition(ctx, Receipt.store_id)
    if store_offer_store_cond is not None:
        retailer_in_store = (
            select(Offer.owner_id)
            .select_from(Receipt)
            .join(Offer, Offer.id == Receipt.offer_id)
            .where(store_offer_store_cond, Offer.owner_id.is_not(None))
        )
        base_conditions.append(User.id.in_(retailer_in_store))
    if ctx.search:
        base_conditions.append(text_match(name_expr, ctx.search))

    receipts_count = func.coalesce(receipt_stats.c.receipts_count, 0)
    approved_count = func.coalesce(receipt_stats.c.approved_count, 0)
    approval_rate = case(
        (receipts_count > 0, approved_count * 1.0 / receipts_count),
        else_=None,
    )
    active_count = func.coalesce(active_offers.c.active_offers, 0)
    issued_expr = func.coalesce(receipt_stats.c.cashback_issued_cents, 0)
    payouts_expr = func.coalesce(payout_stats.c.payouts_total_cents, 0)

    stmt = (
        select(
            User.id.label("retailer_id"),
            name_expr.label("retailer_name"),
            User.address.label("location"),
            active_count.label("active_offers"),
            receipts_count.label("receipts_count"),
            approval_rate.label("approval_rate"),
            issued_expr.label("cashback_issued_cents"),
            payouts_expr.label("payouts_total_cents"),
        )
        .select_from(User)
        .outerjoin(receipt_stats, receipt_stats.c.retailer_id == User.id)
        .outerjoin(payout_stats, payout_stats.c.retailer_id == User.id)
        .outerjoin(active_offers, active_offers.c.retailer_id == User.id)
        .where(*base_conditions)
    )
    sort_map = {
        "cashback_issued_cents": issued_expr,
        "receipts_count": receipts_count,
        "approval_rate": approval_rate,
        "active_offers": active_count,
    }
    rows, total = _paged_rows(
        db,
        stmt,
        ctx,
        sort_column=sort_map[ctx.sort_by or "cashback_issued_cents"],
        export=export,
    )
    items = [
        {
            "retailer_id": str(row.retailer_id),
            "retailer_name": row.retailer_name or "",
            "location": row.location or None,
            "active_offers": int(row.active_offers or 0),
            "receipts_count": int(row.receipts_count or 0),
            "approval_rate": round(float(row.approval_rate), 4) if row.approval_rate is not None else None,
            "cashback_issued_cents": int(row.cashback_issued_cents or 0),
            "payouts_total_cents": int(row.payouts_total_cents or 0),
        }
        for row in rows
    ]
    return {"items": items, "total": total}


def offers_report(db: Session, ctx: ReportContext, *, export: bool = False) -> dict[str, Any]:
    claim_stats = (
        select(
            Receipt.offer_id.label("offer_id"),
            func.count(Receipt.id).label("claims"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), 1), else_=0)).label("claims_approved"),
            func.sum(case((Receipt.status.in_(APPROVED_RECEIPT_STATUSES), Receipt.cashback_cents), else_=0)).label(
                "cashback_issued_cents"
            ),
        )
        .select_from(Receipt)
        .where(*_receipt_conditions(ctx, apply_status=False))
        .group_by(Receipt.offer_id)
        .subquery()
    )
    owner = aliased(User, name="offer_owner")
    conditions: list[ColumnElement] = []
    if ctx.retailer_id is not None:
        conditions.append(Offer.owner_id == ctx.retailer_id)
    store_offer_scope = _store_offer_scope_condition(ctx)
    if store_offer_scope is not None:
        conditions.append(store_offer_scope)
    if ctx.search:
        conditions.append(text_match(Offer.title, ctx.search))

    claims = func.coalesce(claim_stats.c.claims, 0)
    approved = func.coalesce(claim_stats.c.claims_approved, 0)
    issued_expr = func.coalesce(claim_stats.c.cashback_issued_cents, 0)
    utilization = case(
        (Offer.budget_cents > 0, issued_expr * 1.0 / Offer.budget_cents),
        else_=None,
    )
    status_expr = case(
        (
            (Offer.active.is_(True)) & (Offer.ends_at > ctx.now_utc),
            "active",
        ),
        (Offer.starts_at > ctx.now_utc, "pending"),
        else_="expired",
    )
    retailer_name = func.coalesce(owner.business_name, owner.full_name, Offer.merchant_name)
    stmt = (
        select(
            Offer.id.label("offer_id"),
            Offer.title.label("offer_title"),
            retailer_name.label("retailer_name"),
            status_expr.label("status"),
            claims.label("claims"),
            approved.label("claims_approved"),
            issued_expr.label("cashback_issued_cents"),
            Offer.budget_cents.label("budget_cents"),
            utilization.label("budget_utilization"),
            Offer.starts_at.label("starts_at"),
            Offer.ends_at.label("ends_at"),
        )
        .select_from(Offer)
        .outerjoin(claim_stats, claim_stats.c.offer_id == Offer.id)
        .outerjoin(owner, owner.id == Offer.owner_id)
        .where(*conditions)
    )
    sort_map = {
        "claims": claims,
        "cashback_issued_cents": issued_expr,
        "budget_utilization": utilization,
    }
    rows, total = _paged_rows(
        db,
        stmt,
        ctx,
        sort_column=sort_map[ctx.sort_by or "claims"],
        export=export,
    )
    items = [
        {
            "offer_id": str(row.offer_id),
            "offer_title": row.offer_title,
            "retailer_name": row.retailer_name or "",
            "status": row.status,
            "claims": int(row.claims or 0),
            "claims_approved": int(row.claims_approved or 0),
            "cashback_issued_cents": int(row.cashback_issued_cents or 0),
            "budget_cents": int(row.budget_cents) if row.budget_cents is not None else None,
            "budget_utilization": round(float(row.budget_utilization), 4) if row.budget_utilization is not None else None,
            "starts_at": iso_utc(row.starts_at),
            "ends_at": iso_utc(row.ends_at),
        }
        for row in rows
    ]
    return {"items": items, "total": total}


def payouts_report(db: Session, ctx: ReportContext, *, export: bool = False) -> dict[str, Any]:
    customer_name = func.coalesce(User.full_name, User.email)
    store_name = (
        select(Store.name)
        .select_from(PayoutEntry)
        .join(WalletLedger, WalletLedger.id == PayoutEntry.ledger_id)
        .join(Store, Store.id == WalletLedger.store_id)
        .where(PayoutEntry.payout_id == Payout.id)
        .limit(1)
        .scalar_subquery()
    )
    conditions = _payout_conditions(ctx, apply_status=True)
    if ctx.search:
        conditions.append(
            or_(
                text_match(cast(Payout.id, Text), ctx.search),
                text_match(customer_name, ctx.search),
            )
        )
    stmt = (
        select(
            Payout.id.label("id"),
            customer_name.label("customer_name"),
            Payout.method.label("method"),
            Payout.amount_cents.label("amount_cents"),
            Payout.status.label("status"),
            Payout.payment_reference.label("reference"),
            store_name.label("store_name"),
            Payout.requested_at.label("requested_at"),
            Payout.settled_at.label("completed_at"),
        )
        .select_from(Payout)
        .join(User, User.id == Payout.user_id)
        .where(*conditions)
    )
    sort_map = {
        "requested_at": Payout.requested_at,
        "amount_cents": Payout.amount_cents,
        "status": Payout.status,
    }
    rows, total = _paged_rows(
        db,
        stmt,
        ctx,
        sort_column=sort_map[ctx.sort_by or "requested_at"],
        export=export,
    )
    items = [
        {
            "id": str(row.id),
            "customer_name": row.customer_name or "",
            "method": str(row.method).lower(),
            "amount_cents": int(row.amount_cents),
            "status": str(row.status).lower(),
            "reference": row.reference,
            "store_name": row.store_name,
            "requested_at": iso_utc(row.requested_at),
            "completed_at": iso_utc(row.completed_at),
        }
        for row in rows
    ]
    return {"items": items, "total": total}


def overview_export_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for group in ("receipts", "cashback", "payouts"):
        for key, value in data[group].items():
            rows.append({"metric": f"{group}.{key}", "value": value})
    for key in ("retailers", "active_offers", "users"):
        rows.append({"metric": key, "value": data[key]})
    return rows
