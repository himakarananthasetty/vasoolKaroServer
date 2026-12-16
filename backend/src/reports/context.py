"""Shared query-parameter parsing, validation and store scoping for reports."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Any, cast

from fastapi import Request
from sqlalchemy import false, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from src.core.errors import NotFound, ReportStoreAccessDenied, ReportValidationError
from src.db.models import AdminStoreAssignment, Store, User
from src.stores.dependencies import is_super_admin

# India has no DST; a fixed offset matches Asia/Kolkata for all practical dates
# and avoids relying on a system tzdata package.
IST = timezone(timedelta(hours=5, minutes=30))
SQL_TZ = "Asia/Kolkata"

PERIODS = (
    "today",
    "yesterday",
    "last_7_days",
    "last_30_days",
    "last_90_days",
    "this_month",
    "last_month",
    "custom",
)

RECEIPT_STATUS_FILTERS: dict[str, tuple[str, ...]] = {
    "submitted": ("SUBMITTED",),
    "pending": ("SUBMITTED", "REVIEWING"),
    "approved": ("APPROVED", "PAID"),
    "rejected": ("REJECTED",),
}
PAYOUT_STATUS_FILTERS = ("requested", "paid", "cancelled")

BASE_QUERY_KEYS = {
    "store_id",
    "start_date",
    "end_date",
    "period",
    "retailer_id",
    "status",
    "search",
    "page",
    "page_size",
    "sort_by",
    "sort_order",
}


@dataclass(slots=True)
class ReportContext:
    user: User
    is_super_admin: bool
    store_filter: uuid.UUID | None
    store_ids: list[uuid.UUID] | None  # None = platform-wide (super admin); [] = no stores
    store_obj: Store | None
    retailer_id: uuid.UUID | None
    status: str | None
    search: str | None
    page: int
    page_size: int
    sort_by: str
    sort_order: str
    period: str
    start_date: date
    end_date: date
    start_utc: datetime
    end_utc: datetime
    now_utc: datetime

    @property
    def scope_label(self) -> str:
        if self.store_filter is not None:
            return "store"
        if self.store_ids is None:
            return "global"
        return "assigned"


def _parse_uuid(raw: str | None, name: str) -> uuid.UUID | None:
    if raw is None or raw == "":
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        raise ReportValidationError(f"{name} must be a valid UUID.") from None


def _parse_date(raw: str | None, name: str) -> date | None:
    if raw is None or raw == "":
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise ReportValidationError(f"{name} must be YYYY-MM-DD.") from None


def _parse_int(raw: str | None, name: str, default: int) -> int:
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ReportValidationError(f"{name} must be an integer.") from None
    if value < 1:
        raise ReportValidationError(f"{name} must be at least 1.")
    return value


def _period_bounds(period: str, start_raw: str | None, end_raw: str | None, today: date) -> tuple[date, date]:
    if period == "today":
        return today, today
    if period == "yesterday":
        yesterday = today - timedelta(days=1)
        return yesterday, yesterday
    if period == "last_7_days":
        return today - timedelta(days=6), today
    if period == "last_30_days":
        return today - timedelta(days=29), today
    if period == "last_90_days":
        return today - timedelta(days=89), today
    if period == "this_month":
        return today.replace(day=1), today
    if period == "last_month":
        first_this_month = today.replace(day=1)
        last_prev = first_this_month - timedelta(days=1)
        return last_prev.replace(day=1), last_prev
    # custom: end defaults to today, start defaults to a 30-day window
    end_d = _parse_date(end_raw, "end_date") or today
    start_d = _parse_date(start_raw, "start_date") or (end_d - timedelta(days=29))
    if start_d > end_d:
        raise ReportValidationError("start_date must be before or equal to end_date.")
    return start_d, end_d


def build_context(
    request: Request,
    user: User,
    db: Session,
    *,
    extra_query_keys: set[str] | None = None,
    sort_fields: dict[str, Any] | None = None,
    default_sort: str = "",
    status_values: tuple[str, ...] | None = None,
    paginate: bool = False,
) -> ReportContext:
    params = request.query_params
    allowed = BASE_QUERY_KEYS | (extra_query_keys or set())
    unknown = sorted(set(params.keys()) - allowed)
    if unknown:
        raise ReportValidationError(f"Unknown query parameter(s): {', '.join(unknown)}")

    period = (params.get("period") or "last_30_days").strip()
    if period not in PERIODS:
        raise ReportValidationError(f"period must be one of {', '.join(PERIODS)}")

    today = datetime.now(UTC).astimezone(IST).date()
    start_d, end_d = _period_bounds(period, params.get("start_date"), params.get("end_date"), today)
    start_utc = datetime.combine(start_d, time.min, tzinfo=IST).astimezone(UTC)
    end_utc = datetime.combine(end_d + timedelta(days=1), time.min, tzinfo=IST).astimezone(UTC)

    super_user = is_super_admin(db, user)
    store_filter = _parse_uuid(params.get("store_id"), "store_id")
    store_obj: Store | None = None
    store_ids: list[uuid.UUID] | None = None
    if store_filter is not None:
        store_obj = db.get(Store, store_filter)
        if store_obj is None:
            if super_user:
                raise NotFound("Store not found.")
            raise ReportStoreAccessDenied()
        if not super_user and db.get(AdminStoreAssignment, (user.id, store_filter)) is None:
            raise ReportStoreAccessDenied()
        store_ids = [store_filter]
    elif super_user:
        store_ids = None
    else:
        store_ids = sorted(
            set(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == user.id)).all())
        )

    retailer_id = _parse_uuid(params.get("retailer_id"), "retailer_id")

    raw_status = (params.get("status") or "").strip().lower()
    status: str | None = raw_status or None
    if status is not None:
        if status_values is None:
            raise ReportValidationError("status is not supported for this endpoint.")
        if status not in status_values:
            raise ReportValidationError(f"status must be one of {', '.join(status_values)}")

    raw_search = params.get("search")
    search: str | None = None
    if raw_search is not None and raw_search.strip() != "":
        if len(raw_search) > 100:
            raise ReportValidationError("search must be 1-100 characters.")
        search = raw_search.strip()

    page = _parse_int(params.get("page"), "page", 1)
    page_size = _parse_int(params.get("page_size"), "page_size", 20)
    if page_size > 100:
        page_size = 100

    fields = sort_fields or {}
    requested_sort = (params.get("sort_by") or "").strip()
    if requested_sort:
        if not fields:
            raise ReportValidationError("sort_by is not supported for this endpoint.")
        if requested_sort not in fields:
            raise ReportValidationError(f"sort_by must be one of {', '.join(fields)}")
        sort_by = requested_sort
    else:
        sort_by = default_sort

    sort_order = (params.get("sort_order") or "desc").strip().lower()
    if sort_order not in ("asc", "desc"):
        raise ReportValidationError("sort_order must be asc or desc.")

    return ReportContext(
        user=user,
        is_super_admin=super_user,
        store_filter=store_filter,
        store_ids=store_ids,
        store_obj=store_obj,
        retailer_id=retailer_id,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
        sort_by=sort_by,
        sort_order=sort_order,
        period=period,
        start_date=start_d,
        end_date=end_d,
        start_utc=start_utc,
        end_utc=end_utc,
        now_utc=datetime.now(UTC),
    )


def scope_condition(ctx: ReportContext, column: Any) -> ColumnElement | None:
    """Boolean filter for a store_id column, or None for platform-wide access."""
    if ctx.store_filter is not None:
        return cast(ColumnElement, column == ctx.store_filter)
    if ctx.store_ids is None:
        return None
    if not ctx.store_ids:
        return false()
    return cast(ColumnElement, column.in_(ctx.store_ids))


def text_match(column: Any, needle: str) -> ColumnElement:
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return cast(ColumnElement, column.ilike(f"%{escaped}%", escape="\\"))


def iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
