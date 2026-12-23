"""User management, account administration and platform cashback control.

Implements the Section J contract for the shared admin console while keeping
authorization server-side: super admins are global; admins are restricted to
users/retailers in their assigned stores and cannot manage staff accounts.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select, text
from sqlalchemy.orm import Session

from src.admin.schemas import (
    AdminAccountCreateIn,
    AdminCashbackGrantIn,
    AdminCashbackRevokeIn,
    AdminPasswordResetIn,
    AdminUserAccessIn,
    AdminUserCreateIn,
    AdminUserUpdateIn,
)
from src.admin.service import (
    _ACTION_LABELS,
    ADMIN_LEVELS,
    _fmt_day,
    _fmt_dt,
    _initials,
    _safe_detail_text,
    _tone_for,
    audit,
)
from src.auth.service import register_user, revoke_all_sessions
from src.common.account_lock import lock_account
from src.common.email import send_credentials_email
from src.core.errors import (
    Conflict,
    EmailAlreadyRegistered,
    Forbidden,
    InsufficientStoreBalance,
    NotFound,
    StoreQueryValidationError,
    ValidationError,
    WeakPassword,
)
from src.core.security import hash_password
from src.db.models import (
    AdminCashbackTransaction,
    AdminStoreAssignment,
    AuditLog,
    CashbackTransaction,
    Payout,
    Receipt,
    Store,
    User,
    UserRole,
    WalletLedger,
)
from src.db.models import Session as UserSession
from src.stores.metrics import store_retailer_ids, store_user_ids
from src.wallet.service import get_balance

USER_SORTS = (
    "name",
    "registered_at",
    "transactions_count",
    "cashback_earned_cents",
    "balance_cents",
    "last_active_at",
    "status",
)
USER_STATUSES = ("active", "suspended")
HISTORY_SORTS = ("created_at", "amount_cents")
HISTORY_TYPES = ("grant", "revoke", "reversal", "redemption")


# ---------------------------------------------------------------------------
# Authorization / scope helpers
# ---------------------------------------------------------------------------


def _roles_for(db: Session, user_id: uuid.UUID) -> list[str]:
    return list(db.scalars(select(UserRole.role).where(UserRole.user_id == user_id)).all())


def _is_super_admin(db: Session, actor: User) -> bool:
    return "super_admin" in _roles_for(db, actor.id)


def _actor_role(db: Session, actor: User) -> str:
    roles = _roles_for(db, actor.id)
    return "super_admin" if "super_admin" in roles else ("admin" if "admin" in roles else roles[0] if roles else "")


def _assigned_store_ids(db: Session, actor: User) -> list[uuid.UUID]:
    return list(
        db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == actor.id)).all()
    )


def _store_scoped_user_ids(db: Session, actor: User) -> list[uuid.UUID]:
    ids: set[uuid.UUID] = set()
    for store_id in _assigned_store_ids(db, actor):
        ids.update(store_user_ids(db, store_id))
        ids.update(store_retailer_ids(db, store_id))
    return list(ids)


def _target_roles(db: Session, target: User) -> list[str]:
    return _roles_for(db, target.id)


def _resolve_target(db: Session, actor: User, user_id: uuid.UUID, *, write: bool = False) -> User:
    target = db.get(User, user_id)
    if target is None or target.deleted_at is not None:
        raise NotFound("User not found.")
    actor_super = _is_super_admin(db, actor)
    target_roles = _target_roles(db, target)
    if not actor_super:
        if any(role in ADMIN_LEVELS for role in target_roles):
            if write:
                raise Forbidden("Admins cannot manage admin accounts.")
            raise NotFound("User not found.")
        if target.id not in set(_store_scoped_user_ids(db, actor)):
            raise NotFound("User not found.")
    return target


# ---------------------------------------------------------------------------
# Aggregates / list / detail
# ---------------------------------------------------------------------------


def _balances_for_users(db: Session, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not user_ids:
        return {}
    rows = db.execute(
        text(
            """
            SELECT l.user_id,
              COALESCE(SUM(CASE WHEN pe.ledger_id IS NULL THEN l.amount_cents ELSE 0 END), 0) AS available
            FROM vasoolkaro_customer_wallet_ledger l
            LEFT JOIN vasoolkaro_customer_payout_entries pe ON pe.ledger_id = l.id
            WHERE l.user_id = ANY(:ids)
            GROUP BY l.user_id
            """
        ),
        {"ids": [str(i) for i in user_ids]},
    ).all()
    return {row[0]: int(row[1]) for row in rows}


def _metrics_for_users(db: Session, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
    if not user_ids:
        return {}
    metrics: dict[uuid.UUID, dict[str, Any]] = {
        uid: {
            "total_transactions": 0,
            "total_receipts": 0,
            "approved_receipts": 0,
            "rejected_receipts": 0,
            "cashback_earned_cents": 0,
            "cashback_redeemed_cents": 0,
            "balance_cents": 0,
            "last_receipt_at": None,
            "last_ledger_at": None,
            "last_login_at": None,
        }
        for uid in user_ids
    }

    receipt_rows = db.execute(
        select(
            Receipt.user_id,
            func.count(Receipt.id),
            func.sum(case((Receipt.status.in_(["APPROVED", "PAID"]), 1), else_=0)),
            func.sum(case((Receipt.status == "REJECTED", 1), else_=0)),
            func.max(Receipt.submitted_at),
        )
        .where(Receipt.user_id.in_(user_ids))
        .group_by(Receipt.user_id)
    ).all()
    for uid, total, approved, rejected, last_submitted in receipt_rows:
        m = metrics[uid]
        m["total_receipts"] = int(total or 0)
        m["approved_receipts"] = int(approved or 0)
        m["rejected_receipts"] = int(rejected or 0)
        m["last_receipt_at"] = last_submitted

    ledger_rows = db.execute(
        select(
            WalletLedger.user_id,
            func.count(WalletLedger.id),
            func.coalesce(func.sum(case((WalletLedger.amount_cents > 0, WalletLedger.amount_cents), else_=0)), 0),
            func.max(WalletLedger.created_at),
        )
        .where(WalletLedger.user_id.in_(user_ids))
        .group_by(WalletLedger.user_id)
    ).all()
    for uid, total, earned, last_created in ledger_rows:
        m = metrics[uid]
        m["total_transactions"] = int(total or 0)
        m["cashback_earned_cents"] = int(earned or 0)
        m["last_ledger_at"] = last_created

    redeemed_rows = db.execute(
        select(Payout.user_id, func.coalesce(func.sum(Payout.amount_cents), 0))
        .where(Payout.user_id.in_(user_ids), Payout.status == "PAID")
        .group_by(Payout.user_id)
    ).all()
    for uid, redeemed in redeemed_rows:
        metrics[uid]["cashback_redeemed_cents"] = int(redeemed or 0)

    session_rows = db.execute(
        select(
            UserSession.user_id,
            func.max(func.coalesce(UserSession.last_used_at, UserSession.created_at)),
        )
        .where(UserSession.user_id.in_(user_ids))
        .group_by(UserSession.user_id)
    ).all()
    for uid, last_login in session_rows:
        metrics[uid]["last_login_at"] = last_login

    balances = _balances_for_users(db, user_ids)
    for uid, balance in balances.items():
        if uid in metrics:
            metrics[uid]["balance_cents"] = int(balance)
    for uid in user_ids:
        m = metrics[uid]
        latest = max(
            (v for v in (m["last_receipt_at"], m["last_ledger_at"], m["last_login_at"]) if v is not None),
            default=None,
        )
        m["last_active_at"] = latest
    return metrics


def _status_for(user: User) -> str:
    return "suspended" if user.deactivated_at is not None else "active"


def _build_rows(
    db: Session, users: list[User], metrics: dict[uuid.UUID, dict[str, Any]]
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    rows: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for u in users:
        m = metrics.get(u.id, {})
        name = u.full_name or u.email
        row = {
            "id": str(u.id),
            "initials": _initials(name, fallback=(u.email[:1] or "?").upper()),
            "name": name,
            "phone": u.phone_number or None,
            "email": u.email,
            "registered_at": _fmt_day(u.created_at) if u.created_at else None,
            "status": _status_for(u),
            "transactions_count": int(m.get("total_transactions", 0)),
            "cashback_earned_cents": int(m.get("cashback_earned_cents", 0)),
            "balance_cents": int(m.get("balance_cents", 0)),
            "last_active_at": _fmt_dt(m.get("last_active_at")) if m.get("last_active_at") else None,
            "tone": _tone_for(str(u.id)),
        }
        raw = {
            "name": name.casefold(),
            "registered_at": u.created_at,
            "transactions_count": row["transactions_count"],
            "cashback_earned_cents": row["cashback_earned_cents"],
            "balance_cents": row["balance_cents"],
            "last_active_at": m.get("last_active_at"),
            "status": row["status"],
        }
        rows.append((row, raw))
    return rows


def _scope_users(db: Session, actor: User) -> list[User]:
    stmt = select(User).where(User.deleted_at.is_(None))
    if _is_super_admin(db, actor):
        return list(db.scalars(stmt.order_by(User.created_at.desc(), User.id.desc())).all())
    ids = _store_scoped_user_ids(db, actor)
    if not ids:
        return []
    candidates = list(db.scalars(stmt.where(User.id.in_(ids)).order_by(User.created_at.desc(), User.id.desc())).all())
    staff_ids = set(
        db.scalars(
            select(UserRole.user_id).where(UserRole.user_id.in_([u.id for u in candidates]), UserRole.role.in_(ADMIN_LEVELS))
        ).all()
    )
    return [u for u in candidates if u.id not in staff_ids]


def _sort_rows(rows: list[tuple[dict[str, Any], dict[str, Any]]], sort_by: str, sort_order: str):
    def keyfn(pair):
        return pair[1][sort_by]

    if sort_by == "name" or sort_by == "status":
        present = [p for p in rows if p[1][sort_by] not in (None, "")]
    else:
        present = [p for p in rows if p[1][sort_by] is not None]
    missing = [p for p in rows if p not in present]
    present.sort(key=keyfn, reverse=sort_order == "desc")
    return present + missing


def list_users(
    db: Session,
    actor: User,
    *,
    page: int,
    page_size: int,
    search: str | None,
    sort_by: str | None,
    sort_order: str | None,
    status: str | None,
) -> dict[str, Any]:
    sort_field = (sort_by or "").strip() or "registered_at"
    if sort_field not in USER_SORTS:
        raise StoreQueryValidationError(f"sort_by must be one of {', '.join(USER_SORTS)}.")
    order = (sort_order or "desc").strip().lower()
    if order not in ("asc", "desc"):
        raise StoreQueryValidationError("sort_order must be asc or desc.")
    status_filter = (status or "").strip().lower() or None
    if status_filter is not None and status_filter not in USER_STATUSES:
        raise StoreQueryValidationError(f"status must be one of {', '.join(USER_STATUSES)}.")
    needle = (search or "").strip()
    if len(needle) > 200:
        raise StoreQueryValidationError("search must be 200 characters or fewer.")

    users = _scope_users(db, actor)
    all_ids = [u.id for u in users]
    metrics = _metrics_for_users(db, all_ids)
    all_rows = _build_rows(db, users, metrics)

    now = datetime.now(UTC)
    recent_cutoff = now - timedelta(days=30)
    stats = {
        "total": len(users),
        "active": sum(1 for u in users if u.deactivated_at is None),
        "blocked": sum(1 for u in users if u.deactivated_at is not None),
        "recently_registered": sum(1 for u in users if u.created_at is not None and u.created_at >= recent_cutoff),
        "with_balance": sum(1 for row, _ in all_rows if (row["balance_cents"] or 0) > 0),
    }

    filtered = all_rows
    if needle:
        q = needle.casefold()
        filtered = [
            (row, raw)
            for row, raw in filtered
            if q in (row["name"] or "").casefold()
            or q in (row["email"] or "").casefold()
            or q in (row["phone"] or "").casefold()
            or row["id"] == needle
        ]
    if status_filter:
        filtered = [(row, raw) for row, raw in filtered if row["status"] == status_filter]
    ordered = _sort_rows(filtered, sort_field, order)
    total = len(ordered)
    start = (page - 1) * page_size
    items = [row for row, _ in ordered[start : start + page_size]]
    return {"stats": stats, "items": items, "total": total}


def _creation_source(db: Session, user: User) -> str:
    row = db.scalar(
        select(AuditLog.action)
        .where(
            AuditLog.entity_type == "user",
            AuditLog.entity_id == str(user.id),
            AuditLog.action.in_(
                [
                    "admin.user.create",
                    "admin.admin.create",
                    "admin.customer.create",
                    "admin.retailer.create",
                    "admin.team.invite",
                ]
            ),
        )
        .order_by(AuditLog.created_at.asc())
        .limit(1)
    )
    return "admin" if row is not None else "self_signup"


def _recent_activity(db: Session, user: User) -> list[dict[str, Any]]:
    rows = db.scalars(
        select(AuditLog)
        .where(AuditLog.entity_type == "user", AuditLog.entity_id == str(user.id))
        .order_by(AuditLog.created_at.desc())
        .limit(5)
    ).all()
    return [
        {
            "icon": "US",
            "title": _ACTION_LABELS.get(a.action, a.action),
            "detail": _safe_detail_text(a),
            "time": _fmt_dt(a.created_at),
        }
        for a in rows
    ]


def get_user_detail(db: Session, actor: User, user_id: uuid.UUID) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=False)
    metrics = _metrics_for_users(db, [target.id])
    row, _raw = _build_rows(db, [target], metrics)[0]
    m = metrics.get(target.id, {})
    activity = {
        "total_transactions": int(m.get("total_transactions", 0)),
        "total_receipts": int(m.get("total_receipts", 0)),
        "approved_receipts": int(m.get("approved_receipts", 0)),
        "rejected_receipts": int(m.get("rejected_receipts", 0)),
        "total_cashback_earned_cents": int(m.get("cashback_earned_cents", 0)),
        "total_cashback_redeemed_cents": int(m.get("cashback_redeemed_cents", 0)),
        "current_balance_cents": int(m.get("balance_cents", 0)),
        "last_login_at": _fmt_dt(m.get("last_login_at")) if m.get("last_login_at") else None,
        "last_active_at": _fmt_dt(m.get("last_active_at")) if m.get("last_active_at") else None,
        "creation_source": _creation_source(db, target),
        "recent_activity": _recent_activity(db, target),
    }
    return {**row, "activity": activity}


def _row_for_user(db: Session, user: User) -> dict[str, Any]:
    metrics = _metrics_for_users(db, [user.id])
    return _build_rows(db, [user], metrics)[0][0]


# ---------------------------------------------------------------------------
# Account creation / updates
# ---------------------------------------------------------------------------


def _unique_email_check(db: Session, email: str) -> None:
    existing = db.scalar(select(User.id).where(func.lower(User.email) == email, User.deleted_at.is_(None)))
    if existing is not None:
        raise EmailAlreadyRegistered()


def _create_account_with_credentials(
    db: Session,
    actor: User,
    *,
    full_name: str,
    email: str,
    phone: str | None,
    password: str | None,
    status: str | None,
    role: str,
    store_ids: list[uuid.UUID] | None,
    action: str,
) -> User:
    actor_role = _actor_role(db, actor)
    _unique_email_check(db, email)
    generated = password is None
    raw_password = password if password is not None else secrets.token_urlsafe(12)
    if len(raw_password) < 8:
        raise WeakPassword()
    try:
        user, session, _raw_refresh = register_user(
            db,
            email=email,
            password=raw_password,
            full_name=full_name,
            account_type="shopper",
            business_name=None,
            date_of_birth=None,
        )
    except EmailAlreadyRegistered:
        raise
    db.delete(session)
    db.flush()
    user.phone_number = phone
    if status == "suspended":
        user.deactivated_at = datetime.now(UTC)
        user.access_suspended_by_admin = True
    user.must_change_password = generated
    if role in ADMIN_LEVELS:
        db.query(UserRole).filter(UserRole.user_id == user.id).delete()
        db.add(UserRole(user_id=user.id, role=role))
    if store_ids:
        for store_id in store_ids:
            db.add(AdminStoreAssignment(admin_id=user.id, store_id=store_id, assigned_by=actor.id))
    audit(
        db,
        actor,
        action,
        "user",
        str(user.id),
        {
            "actor_role": actor_role,
            "target_user_id": str(user.id),
            "role": role,
            "store_ids": [str(s) for s in (store_ids or [])],
            "status": _status_for(user),
            "generated_password": generated,
        },
    )
    db.flush()
    send_credentials_email(email, raw_password, temporary=generated)
    return user


def create_user_account(db: Session, actor: User, body: AdminUserCreateIn) -> dict[str, Any]:
    user = _create_account_with_credentials(
        db,
        actor,
        full_name=body.full_name,
        email=body.email,
        phone=body.phone,
        password=body.password,
        status=body.status,
        role="shopper",
        store_ids=None,
        action="admin.user.create",
    )
    return _row_for_user(db, user)


def create_admin_account(db: Session, actor: User, body: AdminAccountCreateIn) -> dict[str, Any]:
    if not _is_super_admin(db, actor):
        raise Forbidden()
    unique_ids = list(dict.fromkeys(body.store_ids))
    if not unique_ids:
        raise ValidationError("store_ids must not be empty.")
    found = set(db.scalars(select(Store.id).where(Store.id.in_(unique_ids))).all())
    missing = [str(store_id) for store_id in unique_ids if store_id not in found]
    if missing:
        raise ValidationError(f"Unknown store ids: {', '.join(missing[:3])}")
    user = _create_account_with_credentials(
        db,
        actor,
        full_name=body.full_name,
        email=body.email,
        phone=body.phone,
        password=body.password,
        status=body.status,
        role="admin",
        store_ids=unique_ids,
        action="admin.admin.create",
    )
    return _row_for_user(db, user)


def _apply_suspension_guards(db: Session, actor: User, target: User) -> None:
    if target.id == actor.id:
        raise Conflict("You cannot suspend your own account.")
    if "super_admin" in _target_roles(db, target):
        active_super_admins = (
            db.scalar(
                select(func.count(func.distinct(User.id)))
                .select_from(User)
                .join(UserRole, UserRole.user_id == User.id)
                .where(
                    UserRole.role == "super_admin",
                    User.deleted_at.is_(None),
                    User.deactivated_at.is_(None),
                )
            )
            or 0
        )
        if active_super_admins <= 1:
            raise Conflict("The final active Super Admin cannot be suspended.")


def update_user(db: Session, actor: User, user_id: uuid.UUID, body: AdminUserUpdateIn) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=True)
    actor_role = _actor_role(db, actor)
    changes: dict[str, Any] = {}
    fields = body.model_fields_set
    if "full_name" in fields and body.full_name is not None:
        target.full_name = body.full_name
        changes["full_name"] = body.full_name
    if "phone" in fields:
        target.phone_number = body.phone
        changes["phone"] = body.phone
    if "status" in fields and body.status is not None and body.status != _status_for(target):
        if body.status == "suspended":
            _apply_suspension_guards(db, actor, target)
            target.deactivated_at = datetime.now(UTC)
            target.access_suspended_by_admin = True
            revoke_all_sessions(db, target.id)
        else:
            target.deactivated_at = None
            target.access_suspended_by_admin = False
        changes["status"] = body.status
    audit(
        db,
        actor,
        "admin.user.update",
        "user",
        str(target.id),
        {"actor_role": actor_role, "target_user_id": str(target.id), "changes": changes},
    )
    db.flush()
    return _row_for_user(db, target)


def set_user_access(db: Session, actor: User, user_id: uuid.UUID, body: AdminUserAccessIn) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=True)
    actor_role = _actor_role(db, actor)
    reason = (body.reason or "").strip()
    if body.status == "suspended":
        if not (3 <= len(reason) <= 200):
            raise ValidationError("A reason of 3-200 characters is required to suspend access.")
        _apply_suspension_guards(db, actor, target)
        target.deactivated_at = datetime.now(UTC)
        target.access_suspended_by_admin = True
        revoke_all_sessions(db, target.id)
        action = "admin.user.access.suspend"
    else:
        if reason and len(reason) > 200:
            raise ValidationError("Reason must be 200 characters or fewer.")
        target.deactivated_at = None
        target.access_suspended_by_admin = False
        action = "admin.user.access.restore"
    audit(
        db,
        actor,
        action,
        "user",
        str(target.id),
        {
            "actor_role": actor_role,
            "target_user_id": str(target.id),
            "reason": reason,
            "status": body.status,
        },
    )
    db.flush()
    return _row_for_user(db, target)


def reset_user_password(db: Session, actor: User, user_id: uuid.UUID, body: AdminPasswordResetIn) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=True)
    actor_role = _actor_role(db, actor)
    if len(body.new_password) < 8:
        raise WeakPassword()
    target.password_hash = hash_password(body.new_password)
    target.must_change_password = True
    revoke_all_sessions(db, target.id)
    send_credentials_email(target.email, body.new_password, temporary=True)
    audit(
        db,
        actor,
        "admin.user.password_reset",
        "user",
        str(target.id),
        {
            "actor_role": actor_role,
            "target_user_id": str(target.id),
            "must_change_password": True,
            "sessions_revoked": True,
        },
    )
    db.flush()
    return {"id": str(target.id), "must_change_password": True}


# ---------------------------------------------------------------------------
# Platform-scoped cashback grant / revoke / history
# ---------------------------------------------------------------------------


def _remaining_for_grant(db: Session, grant_id: uuid.UUID) -> int:
    revoked = (
        db.scalar(
            select(func.coalesce(func.sum(AdminCashbackTransaction.amount_cents), 0)).where(
                AdminCashbackTransaction.source_transaction_id == grant_id,
                AdminCashbackTransaction.direction == "revoke",
            )
        )
        or 0
    )
    grant = db.get(AdminCashbackTransaction, grant_id)
    return max(0, int(grant.amount_cents) - int(revoked)) if grant is not None else 0


def _serialize_admin_tx(db: Session, tx: AdminCashbackTransaction, *, remaining: int | None = None) -> dict[str, Any]:
    recipient = db.get(User, tx.recipient_id)
    performer = db.get(User, tx.performed_by)
    if remaining is None and tx.direction == "grant":
        remaining = _remaining_for_grant(db, tx.id)
    revocable = tx.direction == "grant" and (remaining or 0) > 0
    recipient_name = (
        (recipient.business_name or recipient.full_name or recipient.email) if recipient is not None else ""
    )
    return {
        "id": str(tx.id),
        "type": tx.direction,
        "recipientType": "retailer" if recipient is not None and recipient.account_type == "retailer" else "user",
        "recipientId": str(tx.recipient_id),
        "recipientName": recipient_name,
        "amountCents": int(tx.amount_cents),
        "previousBalanceCents": int(tx.previous_balance_cents),
        "balanceCents": int(tx.balance_cents),
        "reason": tx.reason,
        "performedBy": (performer.full_name or performer.email) if performer is not None else "System",
        "createdAt": _fmt_dt(tx.created_at),
        "status": "posted",
        "revocable": revocable,
        "revocableCents": int(remaining or 0),
    }


def _same_payload(
    tx: AdminCashbackTransaction,
    *,
    recipient_id: uuid.UUID,
    amount_cents: int,
    direction: str,
    reason: str,
    source_transaction_id: uuid.UUID | None,
) -> bool:
    return (
        tx.recipient_id == recipient_id
        and int(tx.amount_cents) == amount_cents
        and tx.direction == direction
        and tx.reason == reason
        and (direction != "revoke" or tx.source_transaction_id == source_transaction_id)
    )


def _validate_cashback_input(reason: str, idempotency_key: str) -> tuple[str, str]:
    reason = reason.strip()
    key = idempotency_key.strip()
    if not (3 <= len(reason) <= 200):
        raise ValidationError("Reason must be 3-200 characters.")
    if not (1 <= len(key) <= 64):
        raise ValidationError("Idempotency key must be 1-64 characters.")
    return reason, key


def grant_user_cashback(
    db: Session, actor: User, user_id: uuid.UUID, body: AdminCashbackGrantIn
) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=True)
    reason, key = _validate_cashback_input(body.reason, body.idempotency_key)
    amount = int(body.amount_cents)
    actor_role = _actor_role(db, actor)

    def replay_existing() -> dict[str, Any] | None:
        existing = db.scalar(
            select(AdminCashbackTransaction).where(
                AdminCashbackTransaction.performed_by == actor.id,
                AdminCashbackTransaction.idempotency_key == key,
            )
        )
        if existing is None:
            return None
        if not _same_payload(
            existing,
            recipient_id=target.id,
            amount_cents=amount,
            direction="grant",
            reason=reason,
            source_transaction_id=None,
        ):
            raise Conflict("Idempotency key was already used with a different payload.")
        return _serialize_admin_tx(db, existing)

    replay = replay_existing()
    if replay is not None:
        return replay

    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"admin-cashback:{actor.id}:{key}"},
    )
    replay = replay_existing()
    if replay is not None:
        return replay
    lock_account(db, target.id)
    locked_target = db.scalar(select(User).where(User.id == user_id, User.deleted_at.is_(None)))
    if locked_target is None:
        raise NotFound("User not found.")
    target = locked_target
    before = get_balance(db, target).available_cents
    tx_id = uuid.uuid4()
    ledger_id = uuid.uuid4()
    now = datetime.now(UTC)
    ledger = WalletLedger(
        id=ledger_id,
        user_id=target.id,
        store_id=None,
        entry_type="ADMIN_GRANT",
        amount_cents=amount,
        source_id=tx_id,
        reference_key=f"admin-grant:{tx_id}",
        description=reason[:200],
        created_at=now,
    )
    tx = AdminCashbackTransaction(
        id=tx_id,
        recipient_id=target.id,
        amount_cents=amount,
        direction="grant",
        reason=reason,
        idempotency_key=key,
        performed_by=actor.id,
        ledger_id=ledger_id,
        previous_balance_cents=before,
        balance_cents=before + amount,
        created_at=now,
    )
    db.add(ledger)
    db.add(tx)
    db.flush()
    audit(
        db,
        actor,
        "admin.user.cashback.grant",
        "user",
        str(target.id),
        {
            "actor_role": actor_role,
            "target_user_id": str(target.id),
            "reason": reason,
            "idempotency_key": key,
            "amount_cents": amount,
            "resulting_balance_cents": before + amount,
            "transaction_id": str(tx.id),
        },
    )
    db.flush()
    return _serialize_admin_tx(db, tx, remaining=amount)


def revoke_user_cashback(
    db: Session, actor: User, user_id: uuid.UUID, body: AdminCashbackRevokeIn
) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=True)
    reason, key = _validate_cashback_input(body.reason, body.idempotency_key)
    amount = int(body.amount_cents)
    source_id = body.source_transaction_id
    actor_role = _actor_role(db, actor)

    def replay_existing() -> dict[str, Any] | None:
        existing = db.scalar(
            select(AdminCashbackTransaction).where(
                AdminCashbackTransaction.performed_by == actor.id,
                AdminCashbackTransaction.idempotency_key == key,
            )
        )
        if existing is None:
            return None
        if not _same_payload(
            existing,
            recipient_id=target.id,
            amount_cents=amount,
            direction="revoke",
            reason=reason,
            source_transaction_id=source_id,
        ):
            raise Conflict("Idempotency key was already used with a different payload.")
        return _serialize_admin_tx(db, existing, remaining=0)

    replay = replay_existing()
    if replay is not None:
        return replay

    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"admin-cashback:{actor.id}:{key}"},
    )
    replay = replay_existing()
    if replay is not None:
        return replay
    lock_account(db, target.id)
    locked_target = db.scalar(select(User).where(User.id == user_id, User.deleted_at.is_(None)))
    if locked_target is None:
        raise NotFound("User not found.")
    target = locked_target

    source = db.get(AdminCashbackTransaction, source_id)
    if source is None or source.recipient_id != target.id or source.direction != "grant":
        raise NotFound("Source transaction is not an eligible grant for this recipient.")
    already_revoked = int(
        db.scalar(
            select(func.coalesce(func.sum(AdminCashbackTransaction.amount_cents), 0)).where(
                AdminCashbackTransaction.source_transaction_id == source.id,
                AdminCashbackTransaction.direction == "revoke",
            )
        )
        or 0
    )
    if already_revoked >= int(source.amount_cents):
        raise ValidationError("The original grant has already been fully revoked.")
    if already_revoked + amount > int(source.amount_cents):
        raise ValidationError("Revoke amount cannot exceed the remaining original grant.")
    before = get_balance(db, target).available_cents
    if before < amount:
        raise InsufficientStoreBalance()

    tx_id = uuid.uuid4()
    ledger_id = uuid.uuid4()
    now = datetime.now(UTC)
    ledger = WalletLedger(
        id=ledger_id,
        user_id=target.id,
        store_id=None,
        entry_type="ADMIN_REVOKE",
        amount_cents=-amount,
        source_id=source.ledger_id,
        reference_key=f"admin-revoke:{tx_id}",
        description=reason[:200],
        reversal_of=source.ledger_id,
        created_at=now,
    )
    tx = AdminCashbackTransaction(
        id=tx_id,
        recipient_id=target.id,
        amount_cents=amount,
        direction="revoke",
        reason=reason,
        idempotency_key=key,
        source_transaction_id=source.id,
        performed_by=actor.id,
        ledger_id=ledger_id,
        previous_balance_cents=before,
        balance_cents=before - amount,
        created_at=now,
    )
    db.add(ledger)
    db.add(tx)
    db.flush()
    audit(
        db,
        actor,
        "admin.user.cashback.revoke",
        "user",
        str(target.id),
        {
            "actor_role": actor_role,
            "target_user_id": str(target.id),
            "reason": reason,
            "idempotency_key": key,
            "amount_cents": amount,
            "resulting_balance_cents": before - amount,
            "source_transaction_id": str(source.id),
            "transaction_id": str(tx.id),
        },
    )
    db.flush()
    return _serialize_admin_tx(db, tx, remaining=0)


def _history_rows(db: Session, actor: User, target: User) -> list[tuple[datetime, dict[str, Any]]]:
    stmt = select(WalletLedger).where(WalletLedger.user_id == target.id)
    if not _is_super_admin(db, actor):
        allowed_stores = _assigned_store_ids(db, actor)
        admin_ledger_ids = select(AdminCashbackTransaction.ledger_id).where(
            AdminCashbackTransaction.recipient_id == target.id,
            AdminCashbackTransaction.ledger_id.is_not(None),
        )
        if allowed_stores:
            stmt = stmt.where(or_(WalletLedger.store_id.in_(allowed_stores), WalletLedger.id.in_(admin_ledger_ids)))
        else:
            stmt = stmt.where(WalletLedger.id.in_(admin_ledger_ids))
    ledgers = list(db.scalars(stmt.order_by(WalletLedger.created_at.asc(), WalletLedger.id.asc())).all())
    if not ledgers:
        return []

    admin_txs = {
        tx.ledger_id: tx
        for tx in db.scalars(
            select(AdminCashbackTransaction).where(
                AdminCashbackTransaction.recipient_id == target.id,
                AdminCashbackTransaction.ledger_id.is_not(None),
            )
        ).all()
        if tx.ledger_id is not None
    }
    store_txs = {
        tx.ledger_id: tx
        for tx in db.scalars(
            select(CashbackTransaction).where(
                CashbackTransaction.recipient_id == target.id,
                CashbackTransaction.ledger_id.is_not(None),
            )
        ).all()
        if tx.ledger_id is not None
    }
    performer_ids = {tx.performed_by for tx in admin_txs.values() if tx.performed_by is not None} | {
        tx.performed_by for tx in store_txs.values() if tx.performed_by is not None
    }
    performers = (
        {u.id: u for u in db.scalars(select(User).where(User.id.in_(list(performer_ids)))).all()}
        if performer_ids
        else {}
    )
    grant_ids = [tx.id for tx in admin_txs.values() if tx.direction == "grant"]
    revoked_sums = (
        {
            row[0]: int(row[1] or 0)
            for row in db.execute(
                select(AdminCashbackTransaction.source_transaction_id, func.sum(AdminCashbackTransaction.amount_cents))
                .where(
                    AdminCashbackTransaction.source_transaction_id.in_(grant_ids),
                    AdminCashbackTransaction.direction == "revoke",
                )
                .group_by(AdminCashbackTransaction.source_transaction_id)
            ).all()
        }
        if grant_ids
        else {}
    )
    recipient_name = (target.business_name or target.full_name or target.email) if target is not None else ""
    recipient_type = "retailer" if target.account_type == "retailer" else "user"

    def derived_type(entry_type: str) -> str:
        if entry_type in ("RECEIPT_CASHBACK", "REFERRAL_BONUS", "STORE_GRANT", "ADMIN_GRANT"):
            return "grant"
        if entry_type in ("STORE_REVOKE", "ADMIN_REVOKE"):
            return "revoke"
        return "reversal"

    running = 0
    out: list[tuple[datetime, dict[str, Any]]] = []
    for ledger in ledgers:
        running += int(ledger.amount_cents)
        tx = admin_txs.get(ledger.id)
        stx = store_txs.get(ledger.id) if tx is None else None
        remaining = 0
        if tx is not None:
            item_id = str(tx.id)
            type_ = tx.direction
            reason = tx.reason
            performer = performers.get(tx.performed_by)
            performed_by = (performer.full_name or performer.email) if performer is not None else "System"
            if tx.direction == "grant":
                remaining = max(0, int(tx.amount_cents) - revoked_sums.get(tx.id, 0))
            revocable = tx.direction == "grant" and remaining > 0
            previous = int(tx.previous_balance_cents)
            balance = int(tx.balance_cents)
        elif stx is not None:
            item_id = str(stx.id)
            type_ = stx.direction
            reason = stx.reason
            performer = performers.get(stx.performed_by) if stx.performed_by else None
            performed_by = (performer.full_name or performer.email) if performer is not None else "System"
            revocable = False
            previous = int(stx.previous_balance_cents)
            balance = int(stx.balance_cents)
        else:
            item_id = str(ledger.id)
            type_ = derived_type(str(ledger.entry_type))
            reason = ledger.description or ""
            performed_by = "System"
            revocable = False
            previous = running - int(ledger.amount_cents)
            balance = running
        item = {
            "id": item_id,
            "type": type_,
            "recipientType": recipient_type,
            "recipientId": str(target.id),
            "recipientName": recipient_name,
            "amountCents": abs(int(ledger.amount_cents)),
            "previousBalanceCents": previous,
            "balanceCents": balance,
            "reason": reason,
            "performedBy": performed_by,
            "createdAt": _fmt_dt(ledger.created_at),
            "status": "posted",
            "revocable": revocable,
            "revocableCents": remaining,
        }
        out.append((ledger.created_at, item))
    return out


def list_user_cashback_transactions(
    db: Session,
    actor: User,
    user_id: uuid.UUID,
    *,
    page: int,
    page_size: int,
    search: str | None,
    sort_by: str | None,
    sort_order: str | None,
    type_filter: str | None,
    revocable: str | None,
) -> dict[str, Any]:
    target = _resolve_target(db, actor, user_id, write=False)
    sort_field = (sort_by or "").strip() or "created_at"
    if sort_field not in HISTORY_SORTS:
        raise StoreQueryValidationError(f"sort_by must be one of {', '.join(HISTORY_SORTS)}.")
    order = (sort_order or "desc").strip().lower()
    if order not in ("asc", "desc"):
        raise StoreQueryValidationError("sort_order must be asc or desc.")
    needle = (search or "").strip()
    if len(needle) > 200:
        raise StoreQueryValidationError("search must be 200 characters or fewer.")
    type_value = (type_filter or "").strip().lower() or None
    if type_value is not None and type_value not in HISTORY_TYPES:
        raise StoreQueryValidationError(f"type must be one of {', '.join(HISTORY_TYPES)}.")
    revocable_flag = False
    if revocable is not None and revocable.strip() != "":
        raw = revocable.strip().lower()
        if raw in ("true", "1"):
            revocable_flag = True
        elif raw in ("false", "0"):
            revocable_flag = False
        else:
            raise StoreQueryValidationError("revocable must be true or false.")

    rows = _history_rows(db, actor, target)
    filtered: list[tuple[datetime, dict[str, Any]]] = []
    for dt, item in rows:
        if type_value is not None and item["type"] != type_value:
            continue
        if revocable_flag and not item["revocable"]:
            continue
        if needle:
            haystack = " ".join(
                str(part or "")
                for part in (
                    item["id"],
                    item["type"],
                    item["reason"],
                    item["performedBy"],
                    item["recipientName"],
                    item["createdAt"],
                )
            ).casefold()
            if needle.casefold() not in haystack:
                continue
        filtered.append((dt, item))

    if sort_field == "created_at":
        present = [row for row in filtered if row[0] is not None]
        present.sort(key=lambda row: row[0], reverse=order == "desc")
    else:
        present = [row for row in filtered if row[1]["amountCents"] is not None]
        present.sort(key=lambda row: row[1]["amountCents"], reverse=order == "desc")
    total = len(present)
    start = (page - 1) * page_size
    items = [item for _, item in present[start : start + page_size]]
    return {"items": items, "total": total}
