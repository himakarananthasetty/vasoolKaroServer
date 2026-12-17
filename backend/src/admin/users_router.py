"""User management / account administration routes (Section J)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from src.admin import user_management as service
from src.admin.schemas import (
    AdminAccountCreateIn,
    AdminCashbackGrantIn,
    AdminCashbackRevokeIn,
    AdminPasswordResetIn,
    AdminUserAccessIn,
    AdminUserCreateIn,
    AdminUserUpdateIn,
)
from src.auth.dependencies import csrf_protect, require_roles
from src.common.envelope import ok, page_meta
from src.core.db import get_db
from src.db.models import User

router = APIRouter(tags=["admin-users"])

_admin = Depends(require_roles("admin", "super_admin"))
_super = Depends(require_roles("super_admin"))


@router.get("/admin/users")
def list_users(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    sort_by: str | None = Query(default=None),
    sort_order: str | None = Query(default=None),
    status: str | None = Query(default=None),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    result = service.list_users(
        db,
        user,
        page=page,
        page_size=page_size,
        search=search,
        sort_by=sort_by,
        sort_order=sort_order,
        status=status,
    )
    return ok(
        result,
        message="Users fetched successfully",
        meta=page_meta(page, page_size, int(result["total"])),
    )


@router.get("/admin/users/{user_id}")
def user_detail(user_id: uuid.UUID, user: User = _admin, db: Session = Depends(get_db)):
    return ok(service.get_user_detail(db, user, user_id), message="User fetched successfully")


@router.post("/admin/users", status_code=201, dependencies=[Depends(csrf_protect)])
def create_user(body: AdminUserCreateIn, user: User = _admin, db: Session = Depends(get_db)):
    row = service.create_user_account(db, user, body)
    db.commit()
    return ok(row, message="User account created successfully")


@router.post("/admin/admins", status_code=201, dependencies=[Depends(csrf_protect)])
def create_admin(body: AdminAccountCreateIn, user: User = _super, db: Session = Depends(get_db)):
    row = service.create_admin_account(db, user, body)
    db.commit()
    return ok(row, message="Admin account created successfully")


@router.patch("/admin/users/{user_id}", dependencies=[Depends(csrf_protect)])
def update_user(user_id: uuid.UUID, body: AdminUserUpdateIn, user: User = _admin, db: Session = Depends(get_db)):
    row = service.update_user(db, user, user_id, body)
    db.commit()
    return ok(row, message="User updated successfully")


@router.get("/admin/users/{user_id}/cashback/transactions")
def user_cashback_transactions(
    user_id: uuid.UUID,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    search: str | None = Query(default=None, max_length=200),
    sort_by: str | None = Query(default=None),
    sort_order: str | None = Query(default=None),
    type: str | None = Query(default=None),
    revocable: str | None = Query(default=None),
    user: User = _admin,
    db: Session = Depends(get_db),
):
    result = service.list_user_cashback_transactions(
        db,
        user,
        user_id,
        page=page,
        page_size=page_size,
        search=search,
        sort_by=sort_by,
        sort_order=sort_order,
        type_filter=type,
        revocable=revocable,
    )
    return ok(
        result,
        message="Cashback transactions fetched successfully",
        meta=page_meta(page, page_size, int(result["total"])),
    )


@router.post("/admin/users/{user_id}/cashback/grant", dependencies=[Depends(csrf_protect)])
def grant_cashback(
    user_id: uuid.UUID,
    body: AdminCashbackGrantIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    row = service.grant_user_cashback(db, user, user_id, body)
    db.commit()
    return ok(row, message="Cashback granted successfully")


@router.post("/admin/users/{user_id}/cashback/revoke", dependencies=[Depends(csrf_protect)])
def revoke_cashback(
    user_id: uuid.UUID,
    body: AdminCashbackRevokeIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    row = service.revoke_user_cashback(db, user, user_id, body)
    db.commit()
    return ok(row, message="Cashback revoked successfully")


@router.post("/admin/users/{user_id}/password/reset", dependencies=[Depends(csrf_protect)])
def reset_password(
    user_id: uuid.UUID,
    body: AdminPasswordResetIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    result = service.reset_user_password(db, user, user_id, body)
    db.commit()
    return ok(result, message="Password reset completed")


@router.patch("/admin/users/{user_id}/access", dependencies=[Depends(csrf_protect)])
def set_access(
    user_id: uuid.UUID,
    body: AdminUserAccessIn,
    user: User = _admin,
    db: Session = Depends(get_db),
):
    row = service.set_user_access(db, user, user_id, body)
    db.commit()
    return ok(row, message="Application access updated successfully")
