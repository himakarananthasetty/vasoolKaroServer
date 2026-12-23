from __future__ import annotations  # noqa: I001

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect, require_roles  # load core.db/psycopg before crypto
from src.admin import service
from src.claims import images as receipt_images
from src.offers import admin_service as offer_admin
from src.offers.admin_service import AdminOfferCreateIn, AdminOfferUpdateIn
from src.admin.schemas import (
    AdminCustomerCreateIn,
    AdminRetailerCreateIn,
    AdminStoreAssignmentIn,
    AdminTeamInviteIn,
    AdminTeamNoteIn,
    AdminTeamReasonIn,
    SystemSettingPatchIn,
)
from src.admin.service import CancelPayoutIn, CompletePayoutIn, ReverseReceiptIn, SupportStatusIn
from src.common.envelope import ok, page_meta
from src.common.rate_limit import check_rate_limit
from src.core.db import get_db
from src.db.models import User
from src.support.service import SupportOut
from src.wallet.service import PayoutOut

router = APIRouter(tags=["admin"])

_admin = Depends(require_roles("admin", "super_admin"))
_super = Depends(require_roles("super_admin"))

VALID_RECEIPT_STATUSES = "SUBMITTED|REVIEWING|APPROVED|PAID|REJECTED|REVERSED"

# ---------------------------------------------------------------------------
# admin-backend-handoff §5 endpoint matrix
# ---------------------------------------------------------------------------


@router.get("/admin/dashboard/overview")
def dashboard_overview(
    user: User = _admin,
    db: Session = Depends(get_db),
):
    return ok(service.dashboard_overview(db), message="Overview fetched successfully")


@router.get("/admin/reports")
def list_reports(
    store_id: uuid.UUID | None = Query(default=None),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    reports = [{**report, "store_id": str(store_id) if store_id else None} for report in service.report_catalog()]
    return ok({"items": reports}, message="Reports fetched successfully")


@router.get("/admin/audit-logs")
def list_audit_logs(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    store_id: uuid.UUID | None = Query(default=None),
    user: User = _super,
    db: Session = Depends(get_db),
):
    result = service.list_audit_logs(db, page=page, page_size=page_size, search=search, store_id=store_id)
    meta = page_meta(page, page_size, result["total"])
    data = {k: v for k, v in result.items() if k not in ("page", "page_size", "total")}
    return ok(data, message="Audit logs fetched successfully", meta=meta)


@router.get("/super-admin/system/settings")
def list_system_settings(
    user: User = _super,
    db: Session = Depends(get_db),
):
    return ok({"items": service.list_system_settings(db)}, message="Settings fetched successfully")


@router.patch("/super-admin/system/settings/{key}", dependencies=[Depends(csrf_protect)])
def patch_system_setting(
    key: str,
    body: SystemSettingPatchIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_setting_patch", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    setting = service.patch_system_setting(db, user, key, body.enabled)
    db.commit()
    return ok(setting, message="Setting updated successfully")


# ---------------------------------------------------------------------------
# Admin team
# ---------------------------------------------------------------------------


@router.get("/super-admin/admin-team")
def list_admin_team(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    user: User = _super,
    db: Session = Depends(get_db),
):
    result = service.list_admin_team(db, page=page, page_size=page_size, search=search)
    meta = page_meta(page, page_size, result["total"])
    return ok({"items": result["items"], "total": result["total"]}, message="Admin team fetched successfully", meta=meta)


@router.post("/super-admin/admin-team/invite", status_code=201, dependencies=[Depends(csrf_protect)])
def invite_admin_team_member(
    body: AdminTeamInviteIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_team_invite", subject_kind="admin", subject_id=str(user.id), limit=30, window_seconds=3600
    )
    member_id = service.invite_team_member(db, user, full_name=body.full_name, email=body.email, role=body.role)
    db.commit()
    return ok({"id": member_id}, message="Invitation sent successfully")


@router.post("/super-admin/admin-team/{member_id}/resend-invite", dependencies=[Depends(csrf_protect)])
def resend_admin_team_invite(
    member_id: uuid.UUID,
    body: AdminTeamNoteIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_team_resend", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    service.resend_team_invite(db, user, member_id, note=body.note)
    db.commit()
    return ok({}, message="Invitation resent successfully")


@router.post("/super-admin/admin-team/{member_id}/deactivate", dependencies=[Depends(csrf_protect)])
def deactivate_admin_team_member(
    member_id: uuid.UUID,
    body: AdminTeamReasonIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_team_deactivate", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    service.deactivate_team_member(db, user, member_id, body.reason)
    db.commit()
    return ok({}, message="Staff account suspended")


@router.post("/super-admin/admin-team/{member_id}/reactivate", dependencies=[Depends(csrf_protect)])
def reactivate_admin_team_member(
    member_id: uuid.UUID,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_team_reactivate", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    service.reactivate_team_member(db, user, member_id)
    db.commit()
    return ok({}, message="Staff account reactivated")


# ---------------------------------------------------------------------------
# Retailers
# ---------------------------------------------------------------------------


@router.get("/admin/retailers")
def list_retailers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    result = service.list_retailers(db, page=page, page_size=page_size, search=search)
    meta = page_meta(page, page_size, result["total"])
    return ok({"items": result["items"], "total": result["total"]}, message="Retailers fetched successfully", meta=meta)


@router.get("/admin/retailers/{retailer_id}")
def retailer_detail(
    retailer_id: uuid.UUID,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    return ok(service.retailer_detail(db, retailer_id), message="Retailer fetched successfully")


@router.post("/admin/retailers", status_code=201, dependencies=[Depends(csrf_protect)])
def create_retailer(
    body: AdminRetailerCreateIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_retailer_create", subject_kind="admin", subject_id=str(user.id), limit=30, window_seconds=3600
    )
    retailer_id = service.create_retailer(
        db,
        user,
        owner_name=body.owner_name,
        email=body.email,
        business_name=body.business_name,
        store_id=body.store_id,
    )
    db.commit()
    return ok({"id": retailer_id}, message="Retailer created successfully")


# ---------------------------------------------------------------------------
# Offers (read-only)
# ---------------------------------------------------------------------------


@router.get("/admin/offers")
def list_offers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    status: str | None = Query(default=None, pattern="^(active|inactive|pending|expired)$"),
    sort_by: str | None = Query(default=None, max_length=40),
    sort_order: str | None = Query(default=None, pattern="^(asc|desc)$"),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    result = offer_admin.list_offers(
        db,
        user,
        page=page,
        page_size=page_size,
        search=search,
        status=status,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    meta = page_meta(page, page_size, result["total"])
    return ok({"items": result["items"], "total": result["total"]}, message="Offers fetched successfully", meta=meta)


@router.get("/admin/offers/{offer_id}")
def get_offer(offer_id: uuid.UUID, user: User = _admin, db: Session = Depends(get_db)):
    return ok(offer_admin.get_offer(db, user, offer_id), message="Offer fetched successfully")


@router.post("/admin/offers", status_code=201, dependencies=[Depends(csrf_protect)])
def create_offer(body: AdminOfferCreateIn, user: User = _admin, db: Session = Depends(get_db)):
    check_rate_limit(
        db, action="admin_offer_create", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    row = offer_admin.create_offer(db, user, body)
    db.commit()
    return ok(row, message="Offer created successfully")


@router.patch("/admin/offers/{offer_id}", dependencies=[Depends(csrf_protect)])
def update_offer(offer_id: uuid.UUID, body: AdminOfferUpdateIn, user: User = _admin, db: Session = Depends(get_db)):
    check_rate_limit(
        db, action="admin_offer_update", subject_kind="admin", subject_id=str(user.id), limit=120, window_seconds=3600
    )
    row = offer_admin.update_offer(db, user, offer_id, body)
    db.commit()
    return ok(row, message="Offer updated successfully")


@router.delete("/admin/offers/{offer_id}", dependencies=[Depends(csrf_protect)])
def delete_offer(offer_id: uuid.UUID, user: User = _admin, db: Session = Depends(get_db)):
    check_rate_limit(
        db, action="admin_offer_delete", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    row = offer_admin.delete_offer(db, user, offer_id)
    db.commit()
    return ok(row, message="Offer deleted successfully")


# ---------------------------------------------------------------------------
# Existing admin surface (unchanged contracts)
# ---------------------------------------------------------------------------


@router.get("/admin/analytics/overview")
def analytics_overview(
    user: User = _admin,
    db: Session = Depends(get_db),
):
    return {"items": service.spending_overview(db)}


@router.get("/admin/payouts")
def list_payouts(
    status: str | None = Query(default=None, pattern="^(REQUESTED|PAID|CANCELLED)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    return service.list_payouts(
        db,
        status=status,
        page=page,
        page_size=page_size,
        search=search,
        date_from=date_from,
        date_to=date_to,
    )


@router.get("/admin/payouts/{payout_id}/transactions")
def payout_transactions(
    payout_id: uuid.UUID,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    return {"items": service.payout_transactions(db, payout_id)}


@router.post("/admin/payouts/{payout_id}/complete", dependencies=[Depends(csrf_protect)])
def complete_payout(
    payout_id: uuid.UUID,
    body: CompletePayoutIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_payout_complete", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    payout = service.complete_payout(db, user, payout_id, body.payment_reference)
    db.commit()
    return PayoutOut.model_validate(payout)


@router.post("/admin/payouts/{payout_id}/cancel", dependencies=[Depends(csrf_protect)])
def cancel_payout(
    payout_id: uuid.UUID,
    body: CancelPayoutIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_payout_cancel", subject_kind="admin", subject_id=str(user.id), limit=60, window_seconds=3600
    )
    payout = service.cancel_payout(db, user, payout_id, body.reason)
    db.commit()
    return PayoutOut.model_validate(payout)


@router.get("/admin/customers")
def customers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    status: str | None = Query(default=None, pattern="^(active|suspended)$"),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    service.audit(db, user, "customers.list", "user", "batch", {"page": page, "page_size": page_size})
    db.commit()
    return service.customer_summary(
        db, page=page, page_size=page_size, search=search, status=status, date_from=date_from, date_to=date_to
    )


@router.post("/admin/customers", status_code=201, dependencies=[Depends(csrf_protect)])
def create_customer(
    body: AdminCustomerCreateIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    check_rate_limit(
        db, action="admin_customer_create", subject_kind="admin", subject_id=str(user.id), limit=30, window_seconds=3600
    )
    customer_id = service.create_customer(db, user, full_name=body.full_name, email=body.email)
    db.commit()
    return ok({"id": customer_id}, message="Customer created successfully")


@router.get("/admin/customers/{user_id}")
def customer_detail(
    user_id: uuid.UUID,
    user: User = _super,
    db: Session = Depends(get_db),
):
    return ok(service.customer_detail(db, user_id), message="Customer fetched successfully")


@router.get("/admin/customers/{user_id}/merchant-breakdown")
def customer_breakdown(
    user_id: uuid.UUID,
    user: User = _super,
    db: Session = Depends(get_db),
):
    service.audit(db, user, "customers.merchant_breakdown", "user", str(user_id), {})
    db.commit()
    return {"items": service.customer_merchant_breakdown(db, user_id)}


@router.get("/admin/customers/{user_id}/transactions")
def customer_transactions(
    user_id: uuid.UUID,
    user: User = _super,
    db: Session = Depends(get_db),
):
    service.audit(db, user, "customers.transactions", "user", str(user_id), {})
    db.commit()
    return {"items": service.customer_transactions(db, user_id)}


@router.get("/admin/receipts", response_model=None)
def list_review_queue(
    status: str | None = Query(default=None, pattern=f"^({VALID_RECEIPT_STATUSES})$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    """Admin receipt list (admin-backend-handoff §10).

    Backwards compatible with the previous review-queue contract:
    ``status=REVIEWING`` returns the review queue; omitting ``status``
    returns all receipts. ``items``/``total`` keys are preserved.
    """
    if status is None and page == 1 and page_size == 20 and search is None:
        # Previously `/admin/receipts` defaulted to the REVIEWING queue with
        # `items` only. Returning everything is a superset; keep `items`.
        pass
    result = service.list_receipts(
        db, status=status, page=page, page_size=page_size, search=search, date_from=date_from, date_to=date_to
    )
    return {"items": result["items"], "page": page, "page_size": page_size, "total": result["total"]}


@router.post("/admin/receipts/{receipt_id}/review", dependencies=[Depends(csrf_protect)])
def decide_receipt_review(
    receipt_id: uuid.UUID,
    body: service.ReviewDecisionIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    receipt = service.decide_review(db, user, receipt_id, body.approve, body.reason)
    db.commit()
    return {"id": receipt.id, "status": receipt.status, "rejection_reason": receipt.rejection_reason}


@router.post("/admin/receipts/{receipt_id}/reverse", dependencies=[Depends(csrf_protect)])
def reverse_receipt(
    receipt_id: uuid.UUID,
    body: ReverseReceiptIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    receipt = service.reverse_receipt_credit(db, user, receipt_id, body.reason)
    db.commit()
    return {"id": receipt.id, "status": receipt.status, "rejection_reason": receipt.rejection_reason}


@router.get("/admin/receipts/{receipt_id}/image")
def admin_receipt_image(receipt_id: uuid.UUID, user: User = _admin, db: Session = Depends(get_db)):
    row = receipt_images.get_receipt_image_for_staff(db, user, receipt_id)
    path = receipt_images.receipt_image_path(row)
    return FileResponse(
        path,
        media_type=row.content_type,
        headers={"Cache-Control": "private, no-store"},
    )


@router.patch("/admin/support-requests/{request_id}", dependencies=[Depends(csrf_protect)])
def support_status(
    request_id: uuid.UUID,
    body: SupportStatusIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    row = service.update_support_status(db, user, request_id, body.status)
    db.commit()
    return SupportOut.model_validate(row)


@router.put("/super-admin/admin-team/{member_id}/stores", dependencies=[Depends(csrf_protect)])
def set_admin_stores(
    member_id: uuid.UUID,
    body: AdminStoreAssignmentIn,
    user: User = _super,
    db: Session = Depends(get_db),
):
    result = service.set_admin_stores(db, user, member_id, body.store_ids)
    db.commit()
    return ok(result, message="Store assignments updated successfully")
