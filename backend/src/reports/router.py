"""Reports HTTP endpoints (see docs/REPORTS_API_SPEC.md)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from src.auth.dependencies import require_roles
from src.common.envelope import ok, page_meta
from src.common.rate_limit import check_rate_limit
from src.core.db import get_db
from src.core.errors import ReportValidationError
from src.db.models import AuditLog, User
from src.reports import service
from src.reports.context import RECEIPT_STATUS_FILTERS, ReportContext, build_context
from src.reports.exporting import REPORT_COLUMNS, render_export

router = APIRouter(prefix="/reports", tags=["reports"])
AdminDep = Depends(require_roles("admin", "super_admin"))

REPORTS = ("receipts", "cashback", "retailers", "offers", "payouts", "overview")
EXPORT_FORMATS = ("csv", "xlsx", "pdf")
FILENAME_PREFIX = {
    "receipts": "receipt",
    "cashback": "cashback",
    "retailers": "retailer",
    "offers": "offer",
    "payouts": "payout",
    "overview": "overview",
}


def _table_sort_fields(fields: tuple[str, ...]) -> dict[str, object]:
    return {field: field for field in fields}


@router.get("/overview")
def reports_overview(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(request, user, db)
    return ok(service.overview(db, ctx), message="Report overview fetched successfully")


@router.get("/trends")
def reports_trends(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(request, user, db)
    return ok(service.trends(db, ctx), message="Report trends fetched successfully")


@router.get("/store-performance")
def reports_store_performance(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(
        request,
        user,
        db,
        sort_fields=_table_sort_fields(service.STORE_PERF_SORTS),
        default_sort="cashback_issued_cents",
    )
    result = service.store_performance(db, ctx)
    return ok(result, message="Store performance fetched successfully")


@router.get("/receipts")
def reports_receipts(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(
        request,
        user,
        db,
        sort_fields=_table_sort_fields(service.RECEIPT_REPORT_SORTS),
        default_sort="submitted_at",
        status_values=tuple(RECEIPT_STATUS_FILTERS),
        paginate=True,
    )
    result = service.receipts_report(db, ctx)
    return ok(
        result,
        message="Receipt report fetched successfully",
        meta=page_meta(ctx.page, ctx.page_size, result["total"]),
    )


@router.get("/cashback")
def reports_cashback(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(
        request,
        user,
        db,
        sort_fields=_table_sort_fields(service.CASHBACK_REPORT_SORTS),
        default_sort="created_at",
        paginate=True,
    )
    result = service.cashback_report(db, ctx)
    return ok(
        result,
        message="Cashback report fetched successfully",
        meta=page_meta(ctx.page, ctx.page_size, result["total"]),
    )


@router.get("/retailers")
def reports_retailers(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(
        request,
        user,
        db,
        sort_fields=_table_sort_fields(service.RETAILER_REPORT_SORTS),
        default_sort="cashback_issued_cents",
        paginate=True,
    )
    result = service.retailers_report(db, ctx)
    return ok(
        result,
        message="Retailer report fetched successfully",
        meta=page_meta(ctx.page, ctx.page_size, result["total"]),
    )


@router.get("/offers")
def reports_offers(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(
        request,
        user,
        db,
        sort_fields=_table_sort_fields(service.OFFER_REPORT_SORTS),
        default_sort="claims",
        paginate=True,
    )
    result = service.offers_report(db, ctx)
    return ok(
        result,
        message="Offer report fetched successfully",
        meta=page_meta(ctx.page, ctx.page_size, result["total"]),
    )


@router.get("/payouts")
def reports_payouts(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    ctx = build_context(
        request,
        user,
        db,
        sort_fields=_table_sort_fields(service.PAYOUT_REPORT_SORTS),
        default_sort="requested_at",
        status_values=service.PAYOUT_REPORT_STATUSES,
        paginate=True,
    )
    result = service.payouts_report(db, ctx)
    return ok(
        result,
        message="Payout report fetched successfully",
        meta=page_meta(ctx.page, ctx.page_size, result["total"]),
    )


def _export_context(request: Request, user: User, db: Session, report: str) -> ReportContext:
    if report == "overview":
        return build_context(request, user, db, extra_query_keys={"report", "format"})
    if report == "store-performance":
        return build_context(
            request,
            user,
            db,
            extra_query_keys={"report", "format"},
            sort_fields=_table_sort_fields(service.STORE_PERF_SORTS),
            default_sort="cashback_issued_cents",
        )
    if report == "receipts":
        return build_context(
            request,
            user,
            db,
            extra_query_keys={"report", "format"},
            sort_fields=_table_sort_fields(service.RECEIPT_REPORT_SORTS),
            default_sort="submitted_at",
            status_values=tuple(RECEIPT_STATUS_FILTERS),
        )
    if report == "cashback":
        return build_context(
            request,
            user,
            db,
            extra_query_keys={"report", "format"},
            sort_fields=_table_sort_fields(service.CASHBACK_REPORT_SORTS),
            default_sort="created_at",
        )
    if report == "retailers":
        return build_context(
            request,
            user,
            db,
            extra_query_keys={"report", "format"},
            sort_fields=_table_sort_fields(service.RETAILER_REPORT_SORTS),
            default_sort="cashback_issued_cents",
        )
    if report == "offers":
        return build_context(
            request,
            user,
            db,
            extra_query_keys={"report", "format"},
            sort_fields=_table_sort_fields(service.OFFER_REPORT_SORTS),
            default_sort="claims",
        )
    return build_context(
        request,
        user,
        db,
        extra_query_keys={"report", "format"},
        sort_fields=_table_sort_fields(service.PAYOUT_REPORT_SORTS),
        default_sort="requested_at",
        status_values=service.PAYOUT_REPORT_STATUSES,
    )


@router.get("/export")
def reports_export(
    request: Request,
    user: User = AdminDep,
    db: Session = Depends(get_db),
):
    params = request.query_params
    report = (params.get("report") or "").strip()
    fmt = (params.get("format") or "").strip().lower()
    if report not in REPORTS:
        raise ReportValidationError(f"report must be one of {', '.join(REPORTS)}")
    if fmt not in EXPORT_FORMATS:
        raise ReportValidationError(f"format must be one of {', '.join(EXPORT_FORMATS)}")

    ctx = _export_context(request, user, db, report)
    check_rate_limit(
        db,
        action="report_export",
        subject_kind="admin",
        subject_id=str(user.id),
        limit=30,
        window_seconds=3600,
    )

    if report == "overview":
        data = service.overview(db, ctx)
        rows = service.overview_export_rows(data)
    elif report == "receipts":
        rows = service.receipts_report(db, ctx, export=True)["items"]
    elif report == "cashback":
        rows = service.cashback_report(db, ctx, export=True)["items"]
    elif report == "retailers":
        rows = service.retailers_report(db, ctx, export=True)["items"]
    elif report == "offers":
        rows = service.offers_report(db, ctx, export=True)["items"]
    else:
        rows = service.payouts_report(db, ctx, export=True)["items"]

    columns = REPORT_COLUMNS[report]
    content, media_type = render_export(rows, columns, fmt)
    db.add(
        AuditLog(
            actor_user_id=user.id,
            store_id=ctx.store_filter,
            actor_kind="admin",
            action="reports.export",
            entity_type="report",
            entity_id=report,
            detail={
                "report": report,
                "format": fmt,
                "period": ctx.period,
                "start_date": ctx.start_date.isoformat(),
                "end_date": ctx.end_date.isoformat(),
                "store_id": str(ctx.store_filter) if ctx.store_filter else None,
                "retailer_id": str(ctx.retailer_id) if ctx.retailer_id else None,
                "status": ctx.status,
                "search": ctx.search,
                "row_count": len(rows),
            },
        )
    )
    db.commit()

    filename = f"{FILENAME_PREFIX[report]}-report-{ctx.end_date.isoformat()}.{fmt}"
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
