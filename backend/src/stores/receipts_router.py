"""Store-scoped receipts, review decisions and review history (spec section 10)."""

from __future__ import annotations

import uuid
from datetime import date

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.orm import Session

from src.admin.service import ReviewDecisionIn, decide_review
from src.auth.dependencies import csrf_protect
from src.claims import images as receipt_images
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.core.errors import NotFound, StoreQueryValidationError
from src.db.models import Offer, Receipt, ReceiptReviewHistory, User
from src.stores.dependencies import AdminUserDep, StoreScopeDep
from src.stores.metrics import receipt_store_condition
from src.stores.query import clean_search, resolve_sort

router = APIRouter(prefix="/stores/{store_id}/receipts", tags=["store-receipts"])

RECEIPT_SORTS = ("amount_cents", "submitted_at", "status")
RECEIPT_STATUS_FILTERS: dict[str, tuple[str, ...]] = {
    "submitted": ("SUBMITTED",),
    "pending": ("SUBMITTED", "REVIEWING"),
    "approved": ("APPROVED", "PAID"),
    "rejected": ("REJECTED",),
}
RECEIPT_DB_STATUSES = ("SUBMITTED", "REVIEWING", "APPROVED", "PAID", "REJECTED")


def _status_filter(raw: str | None) -> tuple[str, ...] | None:
    if raw is None or raw.strip() == "":
        return None
    value = raw.strip().lower()
    if value in RECEIPT_STATUS_FILTERS:
        return RECEIPT_STATUS_FILTERS[value]
    upper = raw.strip().upper()
    if upper in RECEIPT_DB_STATUSES:
        # Backwards-compatible direct status filter (e.g. status=REVIEWING).
        return (upper,)
    raise StoreQueryValidationError(f"status must be one of {', '.join(RECEIPT_STATUS_FILTERS)}.")


def _item(db: Session, receipt: Receipt) -> dict:
    customer = db.get(User, receipt.user_id)
    offer = db.get(Offer, receipt.offer_id)
    return {
        "id": str(receipt.id),
        "customer": (customer.full_name or customer.email) if customer else "",
        "merchant": receipt.merchant_name,
        "offer": offer.title if offer else "",
        "amountCents": receipt.total_cents,
        "cashbackCents": receipt.cashback_cents,
        "submitted": receipt.submitted_at.strftime("%d %b %Y, %H:%M") if receipt.submitted_at else "",
        "status": receipt.status.lower(),
    }


def _scoped_receipt(db: Session, store_id: uuid.UUID, receipt_id: uuid.UUID) -> Receipt:
    receipt: Receipt | None = db.scalar(
        select(Receipt).where(Receipt.id == receipt_id, receipt_store_condition(store_id))
    )
    if receipt is None:
        raise NotFound("Receipt not found in this store.")
    return receipt


@router.get("")
def list_store_receipts(
    store: StoreScopeDep,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str = Query(default=""),
    status: str | None = Query(default=None),
    sort_by: str = Query(default=""),
    sort_order: str = Query(default="desc"),
    start_date: date | None = Query(default=None),
    end_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
):
    sort_field, sort_direction = resolve_sort(sort_by, sort_order, RECEIPT_SORTS, "submitted_at")
    statuses = _status_filter(status)
    needle = clean_search(search)
    stmt = (
        select(Receipt)
        .outerjoin(User, User.id == Receipt.user_id)
        .where(receipt_store_condition(store.id))
    )
    if statuses is not None:
        stmt = stmt.where(Receipt.status.in_(statuses))
    if start_date:
        stmt = stmt.where(Receipt.purchase_date >= start_date)
    if end_date:
        stmt = stmt.where(Receipt.purchase_date <= end_date)
    if needle:
        like = f"%{needle}%"
        stmt = stmt.where(
            or_(
                Receipt.merchant_name.ilike(like),
                Receipt.receipt_number.ilike(like),
                User.full_name.ilike(like),
                User.email.ilike(like),
                cast(Receipt.id, String).ilike(like),
            )
        )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    sort_column = {
        "amount_cents": Receipt.total_cents,
        "submitted_at": Receipt.submitted_at,
        "status": Receipt.status,
    }[sort_field]
    order = sort_column.asc() if sort_direction == "asc" else sort_column.desc()
    rows = db.scalars(stmt.order_by(order).offset((page - 1) * page_size).limit(page_size)).all()
    return ok(
        {"items": [_item(db, r) for r in rows], "total": int(total)},
        meta=page_meta(page, page_size, int(total)),
    )


@router.get("/{receipt_id}")
def get_store_receipt(receipt_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    receipt = _scoped_receipt(db, store.id, receipt_id)
    item = _item(db, receipt)
    item["rejection_reason"] = receipt.rejection_reason
    item["reviewedAt"] = (
        receipt.decided_at.strftime("%d %b %Y, %H:%M") if receipt.decided_at else None
    )
    item["fingerprint"] = receipt.fingerprint
    return ok(item)


@router.get("/{receipt_id}/image")
def get_store_receipt_image(
    receipt_id: uuid.UUID,
    store: StoreScopeDep,
    user: AdminUserDep,
    db: Session = Depends(get_db),
):
    row = receipt_images.get_receipt_image_for_staff(db, user, receipt_id, store_id=store.id)
    path = receipt_images.receipt_image_path(row)
    return FileResponse(
        path,
        media_type=row.content_type,
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/{receipt_id}/history")
def get_store_receipt_history(receipt_id: uuid.UUID, store: StoreScopeDep, db: Session = Depends(get_db)):
    _scoped_receipt(db, store.id, receipt_id)
    rows = db.scalars(
        select(ReceiptReviewHistory)
        .where(ReceiptReviewHistory.receipt_id == receipt_id)
        .order_by(ReceiptReviewHistory.created_at.desc())
    ).all()
    items = [
        {
            "id": str(row.id),
            "fromStatus": row.from_status.lower(),
            "toStatus": row.to_status.lower(),
            "reason": row.reason or "",
            "reviewerId": str(row.reviewer_id) if row.reviewer_id else "",
            "time": row.created_at.strftime("%d %b %Y, %H:%M"),
        }
        for row in rows
    ]
    return ok({"items": items, "total": len(items)})


@router.post("/{receipt_id}/review", dependencies=[Depends(csrf_protect)])
def review_store_receipt(
    receipt_id: uuid.UUID,
    body: ReviewDecisionIn,
    store: StoreScopeDep,
    user: AdminUserDep,
    db: Session = Depends(get_db),
):
    before = _scoped_receipt(db, store.id, receipt_id)
    from_status = before.status
    receipt = decide_review(db, user, receipt_id, body.approve, body.reason)
    db.add(
        ReceiptReviewHistory(
            receipt_id=receipt.id,
            reviewer_id=user.id,
            from_status=from_status,
            to_status=receipt.status,
            reason=body.reason,
        )
    )
    db.commit()
    return ok(
        {"id": str(receipt.id), "status": receipt.status.lower(), "rejection_reason": receipt.rejection_reason},
        message="Receipt review recorded successfully",
    )
