from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.auth.service import register_user, request_password_reset, revoke_all_sessions
from src.common.email import send_recovery_email
from src.core.errors import Conflict, Forbidden, NotFound, PayoutNotRequested, ReferenceInUse, ValidationError
from src.db.models import (
    AdminStoreAssignment,
    AuditLog,
    Offer,
    Payout,
    PayoutEntry,
    Receipt,
    Store,
    SupportRequest,
    SystemSetting,
    User,
    UserRole,
    WalletLedger,
)
from src.db.models import Session as UserSession
from src.wallet.service import get_balance

ADMIN_LEVELS = ("admin", "super_admin")
SUPER_ONLY = ("super_admin",)

# Non-critical boolean toggles only. Critical financial switches are NOT
# reachable through the generic PATCH route (admin-backend-handoff §14).
CRITICAL_SETTING_PREFIXES = ("payout", "wallet", "ledger", "cashback_rate", "financial")

VALID_RECEIPT_STATUSES = ("SUBMITTED", "REVIEWING", "APPROVED", "PAID", "REJECTED", "REVERSED")
POSITIVE_LEDGER_TYPES = ("RECEIPT_CASHBACK", "REFERRAL_BONUS")

REPORT_CATALOG: list[dict[str, str]] = [
    {
        "id": "cashback-summary",
        "title": "Cashback summary",
        "description": "Approved cashback and wallet movement by period",
        "icon": "CB",
        "tone": "tone-green",
    },
    {
        "id": "payout-register",
        "title": "Payout register",
        "description": "Payout queue, settled references, and cancellations",
        "icon": "PA",
        "tone": "tone-blue",
    },
    {
        "id": "receipt-activity",
        "title": "Receipt activity",
        "description": "Receipt submissions, approvals, rejections, and reversals",
        "icon": "RC",
        "tone": "tone-amber",
    },
    {
        "id": "customer-ledger",
        "title": "Customer ledger",
        "description": "Per-customer wallet balance and cashback history",
        "icon": "CL",
        "tone": "tone-green",
    },
    {
        "id": "audit-trail",
        "title": "Audit trail",
        "description": "Immutable record of privileged admin actions",
        "icon": "AU",
        "tone": "tone-blue",
    },
]

DEFAULT_CASHBACK_TARGET_CENTS = 2_000_000

_TONES = ("avatar-green", "avatar-blue", "avatar-amber", "avatar-rose")


# ---------------------------------------------------------------------------
# Input schemas (kept here for backwards compatibility with existing imports)
# ---------------------------------------------------------------------------


class PayoutActionIn(BaseModel):
    pass


class CompletePayoutIn(BaseModel):
    payment_reference: str = Field(min_length=4, max_length=64)


class CancelPayoutIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


class SupportStatusIn(BaseModel):
    status: str = Field(pattern="^(OPEN|ANSWERED|CLOSED)$")


class ReviewDecisionIn(BaseModel):
    approve: bool
    reason: str | None = Field(default=None, max_length=200)


class ReverseReceiptIn(BaseModel):
    reason: str = Field(min_length=3, max_length=200)


# ---------------------------------------------------------------------------
# Authorization + audit
# ---------------------------------------------------------------------------


def _require_admin(db: Session, user: User, super_only: bool = False) -> str:
    roles = db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all()
    allowed = SUPER_ONLY if super_only else ADMIN_LEVELS
    if not any(r in allowed for r in roles):
        raise Forbidden()
    return roles[0]


def audit(db: Session, actor: User, action: str, entity_type: str, entity_id: str, detail: dict) -> None:
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            actor_kind="admin",
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            detail=detail,
        )
    )


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------


def _initials(name: str | None, fallback: str = "?") -> str:
    if not name:
        return fallback
    parts = [p for p in name.replace(".", " ").split() if p]
    if not parts:
        return fallback
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def _tone_for(seed: str) -> str:
    return _TONES[sum(seed.encode()) % len(_TONES)]


def _fmt_day(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.strftime("%d %b %Y")


def _fmt_dt(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.strftime("%d %b %Y, %H:%M")


def _reach(distinct_customers: int) -> str:
    if distinct_customers >= 1_000_000:
        return f"{distinct_customers / 1_000_000:.1f}M"
    if distinct_customers >= 1_000:
        return f"{distinct_customers / 1_000:.1f}K"
    return str(distinct_customers)


# ---------------------------------------------------------------------------
# Existing analytics (unchanged contract)
# ---------------------------------------------------------------------------


def spending_overview(db: Session) -> list[dict]:
    rows = db.execute(
        select(
            Offer.merchant_name,
            Offer.category,
            func.count(Receipt.id).label("claim_count"),
            func.coalesce(func.sum(Receipt.total_cents), 0).label("spend_cents"),
            func.coalesce(func.sum(Receipt.cashback_cents), 0).label("cashback_cents"),
        )
        .join(Receipt, Receipt.offer_id == Offer.id)
        .where(Receipt.status.in_(["APPROVED", "PAID"]))
        .group_by(Offer.merchant_name, Offer.category)
        .order_by(text("spend_cents DESC"))
    ).all()
    return [
        {
            "merchant_name": r.merchant_name,
            "category": r.category,
            "claim_count": r.claim_count,
            "spend_cents": int(r.spend_cents),
            "cashback_cents": int(r.cashback_cents),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Payouts (execution): list + complete + cancel, atomic + locked
# ---------------------------------------------------------------------------


def list_payouts(
    db: Session,
    *,
    status: str | None,
    page: int,
    page_size: int,
    search: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> dict:
    stmt = select(Payout)
    if status:
        stmt = stmt.where(Payout.status == status)
    if search:
        like = f"%{search.strip()}%"
        owner_match = select(User.id).where(or_(User.full_name.ilike(like), User.email.ilike(like)))
        stmt = stmt.where(
            or_(
                Payout.id == _maybe_uuid(search),
                Payout.payment_reference.ilike(like),
                Payout.upi_id.ilike(like),
                Payout.user_id.in_(owner_match),
            )
        )
    if date_from is not None:
        stmt = stmt.where(Payout.requested_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(Payout.requested_at <= date_to)
    # REQUESTED records first, then newest (admin-backend-handoff §11).
    stmt = stmt.order_by((Payout.status == "REQUESTED").desc(), Payout.requested_at.desc(), Payout.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()
    # Batched owner + entry counts (no N+1).
    pids = [p.id for p in rows]
    uids = list({p.user_id for p in rows})
    owners = {u.id: u for u in db.scalars(select(User).where(User.id.in_(uids))).all()} if uids else {}
    counts: dict[uuid.UUID, int] = (
        {
            row[0]: int(row[1])
            for row in db.execute(
                select(PayoutEntry.payout_id, func.count())
                .where(PayoutEntry.payout_id.in_(pids))
                .group_by(PayoutEntry.payout_id)
            ).all()
        }
        if pids
        else {}
    )
    items = []
    for p in rows:
        owner = owners.get(p.user_id)
        txn_count = int(counts.get(p.id, 0))
        customer = owner.full_name if owner else None
        items.append(
            {
                "id": p.id,
                "user_id": p.user_id,
                "full_name": customer,
                "email": owner.email if owner else None,
                "method": p.method,
                "upi_id": p.upi_id,
                "amount_cents": p.amount_cents,
                "status": p.status,
                "payment_reference": p.payment_reference,
                "note": p.note,
                "requested_at": p.requested_at,
                "settled_at": p.settled_at,
                "transaction_count": txn_count,
                # admin-backend-handoff §11 shape
                "customer": customer or "",
                "amountCents": int(p.amount_cents),
                "requested": _fmt_dt(p.requested_at),
                "reference": p.payment_reference or "",
                "statusLowercase": p.status.lower(),
            }
        )
    return {"items": items, "page": page, "page_size": page_size, "total": total}


def payout_transactions(db: Session, payout_id: uuid.UUID) -> list[dict]:
    payout = db.get(Payout, payout_id)
    if payout is None:
        raise NotFound()
    rows = db.execute(
        select(
            WalletLedger.id,
            WalletLedger.entry_type,
            WalletLedger.amount_cents,
            WalletLedger.description,
            WalletLedger.created_at,
        )
        .join(PayoutEntry, PayoutEntry.ledger_id == WalletLedger.id)
        .where(PayoutEntry.payout_id == payout_id)
        .order_by(WalletLedger.created_at.asc())
    ).all()
    return [
        {
            "ledger_id": r.id,
            "entry_type": r.entry_type,
            "amount_cents": int(r.amount_cents),
            "description": r.description,
            "created_at": r.created_at,
        }
        for r in rows
    ]


def complete_payout(db: Session, admin: User, payout_id: uuid.UUID, reference: str) -> Payout:
    """Finish payout execution atomically (admin-backend-handoff §11).

    1. Lock the payout row.
    2. Confirm it exists and is still REQUESTED.
    3. Validate reference (trimmed, 4-64 chars, unique among paid payouts).
    4. Mark PAID, set settled_at + payment_reference.
    5. Keep the linked payout_entries settled per the existing wallet contract
       (append-only ledger; no new ledger rows, no double settlement).
    6. Write an audit record with safe metadata only.
    Commit is owned by the caller; any failure leaves no changes.
    """
    payout = db.scalar(select(Payout).where(Payout.id == payout_id).with_for_update())
    if payout is None:
        raise NotFound()
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"account:{payout.user_id}"}
    )  # ordered after payout-row lock
    if payout.status != "REQUESTED":
        raise PayoutNotRequested()
    reference = reference.strip()
    if not (4 <= len(reference) <= 64):
        raise ValidationError("Payment reference must be 4-64 characters.")
    in_use = db.scalar(
        select(Payout.id).where(Payout.payment_reference == reference, Payout.status == "PAID", Payout.id != payout.id).limit(1)
    )
    if in_use is not None:
        raise ReferenceInUse()

    payout.status = "PAID"
    payout.payment_reference = reference
    payout.settled_at = datetime.now(UTC)
    # Settle linked payout ledger entries: they remain linked (excluded from
    # available balance) exactly once; no wallet_ledger row is created/edited.
    linked = db.scalars(select(PayoutEntry).where(PayoutEntry.payout_id == payout.id).with_for_update()).all()
    audit(
        db,
        admin,
        "payout.complete",
        "payout",
        str(payout.id),
        {"reference": reference, "amount_cents": payout.amount_cents, "linked_entries": len(linked)},
    )
    try:
        db.flush()
    except IntegrityError as exc:
        raise ReferenceInUse() from exc
    return payout


def cancel_payout(db: Session, admin: User, payout_id: uuid.UUID, reason: str) -> Payout:
    """Cancel a REQUESTED payout atomically (admin-backend-handoff §11).

    Locks the row, requires REQUESTED, saves trimmed reason (3-200) in note,
    sets settled_at (schema pairs CANCELLED with a non-null settled_at),
    releases the payout reservation by removing payout_entries links — wallet
    ledger history is never deleted or edited — and writes an audit record.
    """
    payout = db.scalar(select(Payout).where(Payout.id == payout_id).with_for_update())
    if payout is None:
        raise NotFound()
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"account:{payout.user_id}"}
    )  # ordered after payout-row lock
    if payout.status != "REQUESTED":
        raise PayoutNotRequested()
    reason = reason.strip()
    if not (3 <= len(reason) <= 200):
        raise ValidationError("Reason must be 3-200 characters.")
    # Release open payout reservation; balance restored, ledger history untouched.
    db.execute(delete(PayoutEntry).where(PayoutEntry.payout_id == payout.id))
    payout.status = "CANCELLED"
    payout.note = reason
    payout.settled_at = datetime.now(UTC)
    audit(db, admin, "payout.cancel", "payout", str(payout.id), {"reason": reason, "amount_cents": payout.amount_cents})
    db.flush()
    return payout


# ---------------------------------------------------------------------------
# Customers
# ---------------------------------------------------------------------------


def _user_status(u: User) -> str:
    if u.deleted_at is not None:
        return "deleted"
    if u.deactivated_at is not None:
        return "suspended"
    return "active"


def _customer_stats(db: Session, user_id: uuid.UUID) -> dict[str, Any]:
    receipt_row = db.execute(
        select(
            func.count(Receipt.id),
            func.coalesce(func.sum(Receipt.total_cents), 0),
            func.coalesce(func.sum(Receipt.cashback_cents), 0),
            func.max(Receipt.submitted_at),
        ).where(Receipt.user_id == user_id)
    ).one()
    receipts = int(receipt_row[0] or 0)
    spend_cents = int(receipt_row[1] or 0)
    receipt_cashback = int(receipt_row[2] or 0)
    last_active = receipt_row[3]

    ledger_cashback = db.scalar(
        select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
            WalletLedger.user_id == user_id,
            WalletLedger.amount_cents > 0,
            WalletLedger.entry_type == "RECEIPT_CASHBACK",
        )
    )
    user_obj = db.get(User, user_id)
    balance = get_balance(db, user_obj).available_cents if user_obj is not None else 0
    return {
        "receipts": receipts,
        "spend_cents": spend_cents,
        "receipt_cashback_cents": receipt_cashback,
        "cashback_cents": int(ledger_cashback or 0),
        "balance_cents": int(balance),
        "last_active": last_active,
    }


def _balances_for_users(db: Session, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """Available balance per user (one query, not N+1): sum unlinked + ... per wallet.service."""
    if not user_ids:
        return {}
    rows = db.execute(
        text(
            """
            SELECT l.user_id,
              COALESCE(SUM(CASE WHEN pe.ledger_id IS NULL THEN l.amount_cents ELSE 0 END), 0) AS available
            FROM vasoolkaro_customer_wallet_ledger l
            LEFT JOIN vasoolkaro_customer_payout_entries pe ON pe.ledger_id = l.id
            LEFT JOIN vasoolkaro_customer_payouts p ON p.id = pe.payout_id
            WHERE l.user_id = ANY(:ids)
            GROUP BY l.user_id
            """
        ),
        {"ids": [str(u) for u in user_ids]},
    ).all()
    return {row[0]: int(row[1]) for row in rows}


def customer_summary(
    db: Session,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    status: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> dict:
    stmt = select(User).where(User.account_type == "shopper", User.deleted_at.is_(None))
    if date_from is not None:
        stmt = stmt.where(User.created_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(User.created_at <= date_to)
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(or_(User.full_name.ilike(like), User.email.ilike(like), User.id == _maybe_uuid(search)))
    if status == "suspended":
        stmt = stmt.where(User.deactivated_at.is_not(None))
    elif status == "active":
        stmt = stmt.where(User.deactivated_at.is_(None))
    stmt = stmt.order_by(User.created_at.desc())

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()

    ids = [u.id for u in rows]
    # Batched aggregates (no N+1).
    rrows = (
        db.execute(
            select(
                Receipt.user_id,
                func.count(Receipt.id),
                func.coalesce(func.sum(Receipt.total_cents), 0),
                func.coalesce(func.sum(Receipt.cashback_cents), 0),
                func.max(Receipt.purchase_date),
                func.max(Receipt.submitted_at),
            )
            .where(Receipt.user_id.in_(ids))
            .group_by(Receipt.user_id)
        ).all()
        if ids
        else []
    )
    receipt_agg = {
        r[0]: {
            "receipts": int(r[1] or 0),
            "spend": int(r[2] or 0),
            "rec_cashback": int(r[3] or 0),
            "last_purchase": r[4],
            "last_active": r[5],
        }
        for r in rrows
    }
    crow = (
        db.execute(
            select(WalletLedger.user_id, func.coalesce(func.sum(WalletLedger.amount_cents), 0))
            .where(
                WalletLedger.user_id.in_(ids),
                WalletLedger.amount_cents > 0,
                WalletLedger.entry_type == "RECEIPT_CASHBACK",
            )
            .group_by(WalletLedger.user_id)
        ).all()
        if ids
        else []
    )
    cashback_agg = {r[0]: int(r[1] or 0) for r in crow}
    balances = _balances_for_users(db, ids)

    items = []
    for u in rows:
        a = receipt_agg.get(u.id, {"receipts": 0, "spend": 0, "rec_cashback": 0, "last_purchase": None, "last_active": None})
        name = u.full_name or ""
        items.append(
            {
                # existing admin contract
                "user_id": u.id,
                "full_name": u.full_name,
                "email": u.email,
                "claim_count": a["receipts"],
                "spend_cents": a["spend"],
                "cashback_cents": a["rec_cashback"],
                "last_purchase_date": a["last_purchase"],
                # admin-backend-handoff §7 shape
                "id": u.id,
                "initials": _initials(name, fallback=(u.email[:1] or "?").upper()),
                "name": name or u.email,
                "phone": u.phone_number or "",
                "joined": _fmt_day(u.created_at),
                "status": _user_status(u),
                "receipts": a["receipts"],
                "cashbackCents": cashback_agg.get(u.id, 0),
                "balanceCents": balances.get(u.id, 0),
                "lastActive": _fmt_dt(a["last_active"]) or _fmt_dt(u.created_at),
                "tone": _tone_for(str(u.id)),
            }
        )

    return {"items": items, "page": page, "page_size": page_size, "total": int(total)}


def _maybe_uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value.strip())
    except (ValueError, AttributeError):
        return uuid.UUID(int=0)


def customer_merchant_breakdown(db: Session, user_id: uuid.UUID) -> list[dict]:
    rows = db.execute(
        select(
            Offer.merchant_name,
            Offer.category,
            func.count(Receipt.id).label("claim_count"),
            func.coalesce(func.sum(Receipt.total_cents), 0).label("spend_cents"),
            func.coalesce(func.sum(Receipt.cashback_cents), 0).label("cashback_cents"),
            func.max(Receipt.purchase_date).label("last_purchase_date"),
        )
        .join(Receipt, Receipt.offer_id == Offer.id)
        .where(Receipt.user_id == user_id, Receipt.status.in_(["APPROVED", "PAID"]))
        .group_by(Offer.merchant_name, Offer.category)
    ).all()
    return [
        {
            "merchant_name": r.merchant_name,
            "category": r.category,
            "claim_count": r.claim_count,
            "spend_cents": int(r.spend_cents),
            "cashback_cents": int(r.cashback_cents),
            "last_purchase_date": r.last_purchase_date,
        }
        for r in rows
    ]


def customer_transactions(db: Session, user_id: uuid.UUID) -> list[dict]:
    rows = db.execute(
        select(
            Receipt.id,
            Receipt.merchant_name,
            Offer.title.label("offer_title"),
            Offer.category,
            Receipt.purchase_date,
            Receipt.total_cents,
            Receipt.cashback_cents,
            Receipt.status,
        )
        .join(Offer, Offer.id == Receipt.offer_id)
        .where(Receipt.user_id == user_id)
        .order_by(Receipt.submitted_at.desc())
        .limit(200)
    ).all()
    return [
        {
            "receipt_id": r.id,
            "merchant_name": r.merchant_name,
            "offer_title": r.offer_title,
            "category": r.category,
            "purchase_date": r.purchase_date,
            "total_cents": int(r.total_cents),
            "cashback_cents": int(r.cashback_cents),
            "status": r.status,
        }
        for r in rows
    ]


def customer_detail(db: Session, user_id: uuid.UUID) -> dict:
    u = db.get(User, user_id)
    if u is None or u.account_type != "shopper" or u.deleted_at is not None:
        raise NotFound()
    stats = _customer_stats(db, u.id)
    name = u.full_name or ""
    return {
        "id": u.id,
        "initials": _initials(name, fallback=(u.email[:1] or "?").upper()),
        "name": name or u.email,
        "email": u.email,
        "phone": u.phone_number or "",
        "joined": _fmt_day(u.created_at),
        "status": _user_status(u),
        "receipts": stats["receipts"],
        "cashbackCents": stats["cashback_cents"],
        "balanceCents": stats["balance_cents"],
        "lastActive": _fmt_dt(stats["last_active"]) or _fmt_dt(u.created_at),
        "tone": _tone_for(str(u.id)),
    }


def create_customer(db: Session, admin: User, *, full_name: str, email: str) -> uuid.UUID:
    """Super-admin customer creation (admin-backend-handoff §7).

    Creates a shopper account through the existing account service, assigns
    the shopper account type server-side, kicks off the established password
    setup flow, never returns a temporary password, and writes an audit row.
    """
    email = email.strip().lower()
    if db.scalar(select(User.id).where(func.lower(User.email) == email, User.deleted_at.is_(None))) is not None:
        raise Conflict("An account with this email already exists.")
    return _create_account(
        db,
        admin,
        email=email,
        full_name=full_name.strip(),
        account_type="shopper",
        business_name=None,
        action="admin.customer.create",
    )


def retailer_detail(db: Session, retailer_id: uuid.UUID) -> dict:
    u = db.get(User, retailer_id)
    if u is None or u.account_type != "retailer" or u.deleted_at is not None:
        raise NotFound()
    offers_count = db.scalar(select(func.count()).select_from(Offer).where(Offer.owner_id == u.id)) or 0
    cashback = db.scalar(
        select(func.coalesce(func.sum(Receipt.cashback_cents), 0))
        .join(Offer, Offer.id == Receipt.offer_id)
        .where(Offer.owner_id == u.id, Receipt.status.in_(["APPROVED", "PAID"]))
    )
    distinct_customers = (
        db.scalar(
            select(func.count(func.distinct(Receipt.user_id)))
            .join(Offer, Offer.id == Receipt.offer_id)
            .where(Offer.owner_id == u.id, Receipt.status.in_(["APPROVED", "PAID"]))
        )
        or 0
    )
    name = u.business_name or u.full_name or u.email
    return {
        "id": u.id,
        "initials": _initials(name),
        "name": name,
        "owner": u.full_name or "",
        "location": u.address or "",
        "status": _user_status(u),
        "offers": int(offers_count),
        "reach": _reach(int(distinct_customers)),
        "cashbackCents": int(cashback or 0),
        "tone": _tone_for(str(u.id)),
        "email": u.email,
    }


def create_retailer(
    db: Session,
    admin: User,
    *,
    owner_name: str,
    email: str,
    business_name: str,
    store_id: uuid.UUID | None = None,
) -> uuid.UUID:
    """Super-admin retailer creation (admin-backend-handoff §8)."""
    email = email.strip().lower()
    business_name = business_name.strip()
    if not (2 <= len(business_name) <= 80):
        raise ValidationError("business_name must be 2-80 characters.")
    if store_id is not None and db.get(Store, store_id) is None:
        raise NotFound("Store not found.")
    if db.scalar(select(User.id).where(func.lower(User.email) == email, User.deleted_at.is_(None))) is not None:
        raise Conflict("An account with this email already exists.")
    created_id = _create_account(
        db,
        admin,
        email=email,
        full_name=owner_name.strip(),
        account_type="retailer",
        business_name=business_name,
        action="admin.retailer.create",
    )
    if store_id is not None:
        created = db.get(User, created_id)
        if created is not None:
            created.store_id = store_id
            db.flush()
    return created_id


def _create_account(
    db: Session,
    admin: User,
    *,
    email: str,
    full_name: str,
    account_type: str,
    business_name: str | None,
    action: str,
    role: str | None = None,
) -> uuid.UUID:
    # Unusable random password; account is activated via password setup flow.
    random_password = secrets.token_urlsafe(32)
    try:
        user, session, _raw_refresh = register_user(
            db,
            email=email,
            password=random_password,
            full_name=full_name,
            account_type=account_type,
            business_name=business_name,
            date_of_birth=None,
        )
    except IntegrityError as exc:
        raise Conflict("An account with this email already exists.") from exc
    # register_user provisions a session; admin-created accounts must not
    # receive any token. Discard it.
    db.delete(session)
    db.flush()
    # Staff invitations may request admin/super_admin instead of the
    # account-type role register_user assigned.
    if role is not None and role != account_type:
        db.execute(delete(UserRole).where(UserRole.user_id == user.id))
        db.add(UserRole(user_id=user.id, role=role))
        db.flush()
    # Established password setup flow (single-use reset token, emailed;
    # never returned in the API response).
    raw_reset = request_password_reset(db, email)
    db.flush()
    send_recovery_email(email, raw_reset)
    detail = {"account_type": account_type}
    if role is not None:
        detail["role"] = role
    audit(db, admin, action, "user", str(user.id), detail)
    db.flush()
    return user.id


# ---------------------------------------------------------------------------
# Admin team (admin-backend-handoff §14)
# ---------------------------------------------------------------------------


def _roles_by_user(db: Session, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    if not user_ids:
        return {}
    rows = db.execute(select(UserRole.user_id, UserRole.role).where(UserRole.user_id.in_(user_ids))).all()
    roles: dict[uuid.UUID, list[str]] = {}
    for user_id, role in rows:
        roles.setdefault(user_id, []).append(role)
    return roles


def _team_member(db: Session, user_id: uuid.UUID) -> tuple[User, list[str]]:
    user = db.get(User, user_id)
    roles = db.scalars(select(UserRole.role).where(UserRole.user_id == user_id)).all()
    if user is None or user.deleted_at is not None or not any(r in ADMIN_LEVELS for r in roles):
        raise NotFound()
    return user, list(roles)


def list_admin_team(
    db: Session,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
) -> dict:
    stmt = (
        select(User)
        .join(UserRole, UserRole.user_id == User.id)
        .where(UserRole.role.in_(ADMIN_LEVELS), User.deleted_at.is_(None))
    )
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(or_(User.full_name.ilike(like), User.email.ilike(like), User.id == _maybe_uuid(search)))
    stmt = stmt.distinct().order_by(User.created_at.desc(), User.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()

    ids = [u.id for u in rows]
    roles = _roles_by_user(db, ids)
    # A staff member is "invited" until the first session is created.
    signed_in = set(db.scalars(select(UserSession.user_id).where(UserSession.user_id.in_(ids))).all()) if ids else set()
    last_active = (
        {
            row[0]: row[1]
            for row in db.execute(
                select(UserSession.user_id, func.max(UserSession.last_used_at))
                .where(UserSession.user_id.in_(ids))
                .group_by(UserSession.user_id)
            ).all()
        }
        if ids
        else {}
    )
    # invitedBy is the creator recorded on the invitation audit row.
    invite_actor_ids = (
        {
            row[0]: row[1]
            for row in db.execute(
                select(AuditLog.entity_id, AuditLog.actor_user_id)
                .where(
                    AuditLog.entity_type == "user",
                    AuditLog.entity_id.in_([str(i) for i in ids]),
                    AuditLog.action == "admin.team.invite",
                    AuditLog.actor_user_id.is_not(None),
                )
                .order_by(AuditLog.created_at.asc())
            ).all()
        }
        if ids
        else {}
    )
    actor_ids = list({v for v in invite_actor_ids.values() if v is not None})
    actors = {u.id: u for u in db.scalars(select(User).where(User.id.in_(actor_ids))).all()} if actor_ids else {}
    # Store assignments for the team screen; empty means global/unassigned.
    assignments: dict[uuid.UUID, list[dict]] = {i: [] for i in ids}
    if ids:
        assignment_rows = db.execute(
            select(AdminStoreAssignment.admin_id, Store.id, Store.name)
            .join(Store, Store.id == AdminStoreAssignment.store_id)
            .where(AdminStoreAssignment.admin_id.in_(ids))
        ).all()
        for admin_id, store_id, store_name in assignment_rows:
            assignments.setdefault(admin_id, []).append({"id": str(store_id), "name": store_name})

    items = []
    for u in rows:
        member_roles = roles.get(u.id, [])
        role = "super_admin" if "super_admin" in member_roles else "admin"
        if u.deactivated_at is not None:
            status = "suspended"
        elif u.id not in signed_in:
            status = "invited"
        else:
            status = "active"
        actor = actors.get(invite_actor_ids.get(str(u.id)))  # type: ignore[arg-type]
        name = u.full_name or u.email
        items.append(
            {
                "id": u.id,
                "initials": _initials(name, fallback=(u.email[:1] or "?").upper()),
                "name": name,
                "email": u.email,
                "role": role,
                "status": status,
                "invitedBy": (actor.full_name or actor.email) if actor is not None else "",
                "lastActive": _fmt_dt(last_active.get(u.id)) or _fmt_dt(u.created_at),
                "tone": _tone_for(str(u.id)),
                "stores": assignments.get(u.id, []),
            }
        )
    return {"items": items, "page": page, "page_size": page_size, "total": int(total)}


def invite_team_member(db: Session, admin: User, *, full_name: str, email: str, role: str) -> uuid.UUID:
    if role not in ADMIN_LEVELS:
        raise ValidationError("role must be admin or super_admin.")
    email = email.strip().lower()
    if db.scalar(select(User.id).where(func.lower(User.email) == email, User.deleted_at.is_(None))) is not None:
        raise Conflict("An account with this email already exists.")
    return _create_account(
        db,
        admin,
        email=email,
        full_name=full_name.strip(),
        account_type="shopper",
        business_name=None,
        action="admin.team.invite",
        role=role,
    )


def _is_invited(db: Session, user_id: uuid.UUID) -> bool:
    return db.scalar(select(UserSession.id).where(UserSession.user_id == user_id).limit(1)) is None


def resend_team_invite(db: Session, admin: User, user_id: uuid.UUID, note: str | None = None) -> None:
    user, _roles = _team_member(db, user_id)
    if not _is_invited(db, user_id):
        raise Conflict("Account is already active.")
    raw_reset = request_password_reset(db, user.email)
    db.flush()
    send_recovery_email(user.email, raw_reset)
    audit(db, admin, "admin.team.resend_invite", "user", str(user.id), {"note": note} if note else {})


def deactivate_team_member(db: Session, admin: User, user_id: uuid.UUID, reason: str) -> None:
    user, roles = _team_member(db, user_id)
    if user.id == admin.id:
        raise Conflict("You cannot deactivate your own account.")
    if user.deactivated_at is not None:
        raise Conflict("Account is already suspended.")
    if "super_admin" in roles:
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
            raise Conflict("The final active Super Admin cannot be deactivated.")
    user.deactivated_at = datetime.now(UTC)
    user.access_suspended_by_admin = True
    revoke_all_sessions(db, user.id)
    audit(db, admin, "admin.team.deactivate", "user", str(user.id), {"reason": reason})


def reactivate_team_member(db: Session, admin: User, user_id: uuid.UUID) -> None:
    user, _roles = _team_member(db, user_id)
    if user.deactivated_at is None:
        raise Conflict("Account is not suspended.")
    user.deactivated_at = None
    user.access_suspended_by_admin = False
    audit(db, admin, "admin.team.reactivate", "user", str(user.id), {})


# ---------------------------------------------------------------------------
# Retailers
# ---------------------------------------------------------------------------


def list_retailers(db: Session, *, page: int, page_size: int, search: str | None = None) -> dict:
    stmt = select(User).where(User.account_type == "retailer", User.deleted_at.is_(None))
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                User.business_name.ilike(like),
                User.full_name.ilike(like),
                User.email.ilike(like),
                User.id == _maybe_uuid(search),
            )
        )
    stmt = stmt.order_by(User.created_at.desc(), User.id.desc())
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.offset((page - 1) * page_size).limit(page_size)).all()

    ids = [u.id for u in rows]
    # Batched aggregates (no N+1).
    offers_count: dict[uuid.UUID | None, int] = (
        {
            row[0]: int(row[1])
            for row in db.execute(
                select(Offer.owner_id, func.count()).where(Offer.owner_id.in_(ids)).group_by(Offer.owner_id)
            ).all()
        }
        if ids
        else {}
    )
    rec_rows = (
        db.execute(
            select(
                Offer.owner_id, func.coalesce(func.sum(Receipt.cashback_cents), 0), func.count(func.distinct(Receipt.user_id))
            )
            .join(Offer, Offer.id == Receipt.offer_id)
            .where(Offer.owner_id.in_(ids), Receipt.status.in_(["APPROVED", "PAID"]))
            .group_by(Offer.owner_id)
        ).all()
        if ids
        else []
    )
    cashback_agg = {r[0]: int(r[1] or 0) for r in rec_rows}
    reach_agg = {r[0]: int(r[2] or 0) for r in rec_rows}

    items = []
    for u in rows:
        name = u.business_name or u.full_name or u.email
        items.append(
            {
                "id": u.id,
                "initials": _initials(name),
                "name": name,
                "owner": u.full_name or "",
                "location": u.address or "",
                "status": _user_status(u),
                "offers": int(offers_count.get(u.id, 0)),
                "reach": _reach(reach_agg.get(u.id, 0)),
                "cashbackCents": cashback_agg.get(u.id, 0),
                "tone": _tone_for(str(u.id)),
                "email": u.email,
            }
        )
    return {"items": items, "page": page, "page_size": page_size, "total": int(total)}


# ---------------------------------------------------------------------------
# Offers (read-only admin view; never mutates budgets)
# ---------------------------------------------------------------------------


def list_offers(db: Session, *, page: int, page_size: int, search: str | None = None, status: str | None = None) -> dict:
    stmt = select(Offer)
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(or_(Offer.title.ilike(like), Offer.merchant_name.ilike(like), Offer.category.ilike(like)))
    rows = db.scalars(stmt.order_by(Offer.ends_at.asc())).all()

    # Batched claims + owner names (no N+1).
    oids = [o.id for o in rows]
    claims_map = (
        {
            r[0]: int(r[1])
            for r in db.execute(
                select(Receipt.offer_id, func.count())
                .where(Receipt.offer_id.in_(oids), Receipt.status.in_(["APPROVED", "PAID"]))
                .group_by(Receipt.offer_id)
            ).all()
        }
        if oids
        else {}
    )
    owner_ids = list({o.owner_id for o in rows if o.owner_id is not None})
    owners = {u.id: u for u in db.scalars(select(User).where(User.id.in_(owner_ids))).all()} if owner_ids else {}

    now = datetime.now(UTC)
    items = []
    for o in rows:
        claims = claims_map.get(o.id, 0)
        if not o.active or o.ends_at <= now:
            ostatus = "expired"
        elif o.starts_at > now:
            ostatus = "pending"
        else:
            ostatus = "active"
        retailer_name = o.merchant_name
        if o.owner_id is not None:
            owner = owners.get(o.owner_id)
            if owner is not None and owner.business_name:
                retailer_name = owner.business_name
        item = {
            "id": o.id,
            "title": o.title,
            "retailer": retailer_name,
            "category": o.category,
            "cashbackCents": int(o.cashback_cents),
            "budgetCents": int(o.budget_cents),
            "spentCents": int(o.spent_cents),
            "claims": int(claims),
            "status": ostatus,
            "ends": _fmt_day(o.ends_at),
        }
        if status is None or status == ostatus:
            items.append(item)
    # status is derived; filter before paginating.
    total = len(items)
    items = items[(page - 1) * page_size : (page - 1) * page_size + page_size]
    return {"items": items, "page": page, "page_size": page_size, "total": int(total)}


# ---------------------------------------------------------------------------
# Receipts (read-only admin view + existing review/reverse actions)
# ---------------------------------------------------------------------------


def review_queue(db: Session, status: str) -> list[dict]:
    rows = db.scalars(select(Receipt).where(Receipt.status == status).order_by(Receipt.submitted_at.asc()).limit(200)).all()
    return _receipt_out_list(db, list(rows))


def list_receipts(
    db: Session,
    *,
    status: str | None,
    page: int,
    page_size: int,
    search: str | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
) -> dict:
    stmt = select(Receipt)
    if status:
        stmt = stmt.where(Receipt.status == status)
    if date_from is not None:
        stmt = stmt.where(Receipt.submitted_at >= date_from)
    if date_to is not None:
        stmt = stmt.where(Receipt.submitted_at <= date_to)
    if search:
        like = f"%{search.strip()}%"
        stmt = stmt.where(
            or_(
                Receipt.merchant_name.ilike(like),
                Receipt.receipt_number.ilike(like),
                Receipt.id == _maybe_uuid(search),
            )
        )
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(Receipt.submitted_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()
    return {
        "items": _receipt_out_list(db, list(rows)),
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


def _receipt_out_list(db: Session, receipts: list[Receipt]) -> list[dict]:
    """Batch user/offer lookups (no N+1); preserves order + output fields."""
    uids = list({r.user_id for r in receipts})
    oids = list({r.offer_id for r in receipts if r.offer_id})
    users = {u.id: u for u in db.scalars(select(User).where(User.id.in_(uids))).all()} if uids else {}
    offers = {o.id: o for o in db.scalars(select(Offer).where(Offer.id.in_(oids))).all()} if oids else {}
    out = []
    for r in receipts:
        user = users.get(r.user_id)
        offer = offers.get(r.offer_id) if r.offer_id else None
        customer = user.full_name if user else None
        out.append(_receipt_dict(r, user, offer, customer))
    return out


def _receipt_out(db: Session, r: Receipt) -> dict:
    user = db.get(User, r.user_id)
    offer = db.get(Offer, r.offer_id) if r.offer_id else None
    customer = user.full_name if user else None
    return _receipt_dict(r, user, offer, customer)


def _receipt_dict(r: Receipt, user: User | None, offer: Offer | None, customer: str | None) -> dict:
    return {
        # existing contract
        "id": r.id,
        "user_id": r.user_id,
        "offer_id": r.offer_id,
        "merchant_name": r.merchant_name,
        "purchase_date": r.purchase_date,
        "total_cents": int(r.total_cents),
        "cashback_cents": int(r.cashback_cents),
        "status": r.status,
        "submitted_at": r.submitted_at,
        "rejection_reason": r.rejection_reason,
        # admin-backend-handoff §10 shape (lowercase status is acceptable for Angular)
        "customer": customer or (user.email if user else ""),
        "merchant": r.merchant_name,
        "offer": offer.title if offer else "",
        "amountCents": int(r.total_cents),
        "cashbackCents": int(r.cashback_cents),
        "submitted": _fmt_dt(r.submitted_at),
        "statusLowercase": r.status.lower(),
    }


def decide_review(db: Session, admin: User, receipt_id: uuid.UUID, approve: bool, reason: str | None) -> Receipt:
    """Resolve a REVIEWING receipt: approve (credit wallet) or reject."""
    receipt = db.scalar(select(Receipt).where(Receipt.id == receipt_id).with_for_update())
    if receipt is None:
        raise NotFound()
    if receipt.status != "REVIEWING":
        raise ValidationError("Only receipts under review can be decided.")
    reason = (reason or "").strip()
    if not approve and not (3 <= len(reason) <= 200):
        raise ValidationError("A reason of 3-200 characters is required to reject.")

    offer_row = db.get(Offer, receipt.offer_id) if receipt.offer_id else None
    now = datetime.now(UTC)
    if receipt.store_id is None and offer_row is not None and offer_row.owner_id is not None:
        owner = db.get(User, offer_row.owner_id)
        if owner is not None and owner.account_type == "retailer" and owner.store_id is not None:
            receipt.store_id = owner.store_id
    if approve:
        # Re-check per-user limit inside the transaction at action time.
        if offer_row is not None:
            already = (
                db.scalar(
                    select(func.count())
                    .select_from(Receipt)
                    .where(
                        Receipt.user_id == receipt.user_id,
                        Receipt.offer_id == receipt.offer_id,
                        Receipt.id != receipt.id,
                        Receipt.status.in_(["APPROVED", "PAID", "REVIEWING"]),
                    )
                )
                or 0
            )
            if already + 1 > offer_row.per_user_limit:
                raise ValidationError("Approving would exceed the per-user limit for this offer.")
        receipt.status = "APPROVED"
        receipt.decided_at = now
        db.add(
            WalletLedger(
                user_id=receipt.user_id,
                store_id=receipt.store_id,
                entry_type="RECEIPT_CASHBACK",
                amount_cents=receipt.cashback_cents,
                source_id=receipt.id,
                reference_key=f"receipt:{receipt.id}",
                description=f"{receipt.merchant_name} cashback",
            )
        )
        audit(db, admin, "receipt.review_approve", "receipt", str(receipt.id), {"amount_cents": receipt.cashback_cents})
    else:
        receipt.status = "REJECTED"
        receipt.rejection_reason = reason
        receipt.decided_at = now
        if offer_row is not None:
            offer_row.spent_cents = max(0, offer_row.spent_cents - receipt.cashback_cents)
        audit(db, admin, "receipt.review_reject", "receipt", str(receipt.id), {"reason": reason})
    db.flush()
    from src.claims.service import notify_receipt_decision  # noqa: PLC0415 (avoids import cycle)

    notify_receipt_decision(db, receipt.user_id, receipt)
    db.flush()
    return receipt


def reverse_receipt_credit(db: Session, admin: User, receipt_id: uuid.UUID, reason: str) -> Receipt:
    """Reverse an approved receipt's cashback with a compensating ledger row.

    The original ledger row is never edited; a negative REVERSAL is appended
    and an audit event is written (admin-backend-handoff §10).
    """
    receipt = db.get(Receipt, receipt_id)
    if receipt is None:
        raise NotFound()
    if receipt.status not in ("APPROVED", "PAID"):
        raise ValidationError("Only approved or paid receipts can be reversed.")
    reason = reason.strip()
    if not (3 <= len(reason) <= 200):
        raise ValidationError("Reason must be 3-200 characters.")

    original = db.scalar(
        select(WalletLedger).where(WalletLedger.source_id == receipt.id, WalletLedger.entry_type == "RECEIPT_CASHBACK")
    )
    if original is None:
        raise NotFound()

    already = db.scalar(select(WalletLedger.id).where(WalletLedger.reversal_of == original.id).limit(1))
    if already is not None:
        raise ValidationError("Receipt has already been reversed.")

    receipt.status = "REVERSED"
    receipt.rejection_reason = reason

    offer_row = db.get(Offer, receipt.offer_id) if receipt.offer_id else None
    if offer_row is not None:
        offer_row.spent_cents = max(0, offer_row.spent_cents - original.amount_cents)

    db.add(
        WalletLedger(
            user_id=receipt.user_id,
            store_id=receipt.store_id,
            entry_type="REVERSAL",
            amount_cents=-original.amount_cents,
            source_id=receipt.id,
            reversal_of=original.id,
            reference_key=f"reversal:{receipt.id}",
            description=f"Reversal: {reason[:180]}",
        )
    )
    audit(db, admin, "receipt.reverse", "receipt", str(receipt.id), {"reason": reason, "amount_cents": original.amount_cents})
    db.flush()
    return receipt


# ---------------------------------------------------------------------------
# Dashboard overview
# ---------------------------------------------------------------------------


def dashboard_overview(db: Session) -> dict:
    now = datetime.now(UTC)
    period_days = 30
    period_start = now - timedelta(days=period_days)
    prev_start = period_start - timedelta(days=period_days)

    active_customers = (
        db.scalar(
            select(func.count())
            .select_from(User)
            .where(User.account_type == "shopper", User.deleted_at.is_(None), User.deactivated_at.is_(None))
        )
        or 0
    )
    active_prev = (
        db.scalar(
            select(func.count())
            .select_from(User)
            .where(
                User.account_type == "shopper",
                User.deleted_at.is_(None),
                User.deactivated_at.is_(None),
                User.created_at <= period_start,
            )
        )
        or 0
    )

    cashback_period = (
        db.scalar(
            select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
                WalletLedger.amount_cents > 0,
                WalletLedger.entry_type.in_(POSITIVE_LEDGER_TYPES),
                WalletLedger.created_at >= period_start,
            )
        )
        or 0
    )
    cashback_prev = (
        db.scalar(
            select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
                WalletLedger.amount_cents > 0,
                WalletLedger.entry_type.in_(POSITIVE_LEDGER_TYPES),
                WalletLedger.created_at >= prev_start,
                WalletLedger.created_at < period_start,
            )
        )
        or 0
    )

    requested_payouts = db.scalar(select(func.count()).select_from(Payout).where(Payout.status == "REQUESTED")) or 0

    approved_period = (
        db.scalar(
            select(func.count())
            .select_from(Receipt)
            .where(Receipt.status.in_(["APPROVED", "PAID"]), Receipt.submitted_at >= period_start)
        )
        or 0
    )
    approved_prev = (
        db.scalar(
            select(func.count())
            .select_from(Receipt)
            .where(
                Receipt.status.in_(["APPROVED", "PAID"]),
                Receipt.submitted_at >= prev_start,
                Receipt.submitted_at < period_start,
            )
        )
        or 0
    )

    def _change(cur: int, prev: int) -> str:
        if prev == 0:
            return "+100%" if cur > 0 else "0%"
        pct = (cur - prev) * 100.0 / prev
        return f"{'+' if pct >= 0 else ''}{pct:.1f}%"

    metrics = [
        {
            "label": "Active customers",
            "value": str(int(active_customers)),
            "change": _change(int(active_customers), int(active_prev)),
            "trend": "up" if active_customers >= active_prev else "down",
            "icon": "CU",
            "tone": "tone-green",
        },
        {
            "label": "Cashback distributed",
            "value": str(int(cashback_period)),
            "change": _change(int(cashback_period), int(cashback_prev)),
            "trend": "up" if cashback_period >= cashback_prev else "down",
            "icon": "CB",
            "tone": "tone-blue",
        },
        {
            "label": "Requested payouts",
            "value": str(int(requested_payouts)),
            "change": "0%",
            "trend": "up",
            "icon": "PA",
            "tone": "tone-amber",
        },
        {
            "label": "Receipt activity",
            "value": str(int(approved_period)),
            "change": _change(int(approved_period), int(approved_prev)),
            "trend": "up" if approved_period >= approved_prev else "down",
            "icon": "RC",
            "tone": "tone-green",
        },
    ]

    # Activity series: approved receipts per day, last 7 days vs previous 7.
    activity_series = []
    start_d = (now - timedelta(days=6)).date()
    end_d = now.date()
    window_start = start_d - timedelta(days=7)
    rows = db.execute(
        select(func.date(Receipt.submitted_at).label("d"), func.count())
        .where(
            Receipt.status.in_(["APPROVED", "PAID"]),
            func.date(Receipt.submitted_at) >= window_start,
            func.date(Receipt.submitted_at) <= end_d,
        )
        .group_by(func.date(Receipt.submitted_at))
    ).all()
    counts = {r[0]: int(r[1]) for r in rows}
    for i in range(7):
        d = start_d + timedelta(days=i)
        prev_d = d - timedelta(days=7)
        activity_series.append({"label": d.strftime("%a"), "value": counts.get(d, 0), "previousValue": counts.get(prev_d, 0)})

    # Cashback goal for the current month (server-computed, never cached).
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    distributed_month = (
        db.scalar(
            select(func.coalesce(func.sum(WalletLedger.amount_cents), 0)).where(
                WalletLedger.amount_cents > 0,
                WalletLedger.entry_type.in_(POSITIVE_LEDGER_TYPES),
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

    # Recent receipts (approved activity only; rejected never counts as approved).
    recent_rows = db.scalars(
        select(Receipt).where(Receipt.status.in_(["APPROVED", "PAID"])).order_by(Receipt.submitted_at.desc()).limit(10)
    ).all()
    recent_receipts = _receipt_out_list(db, list(recent_rows))

    # Top retailers: approved receipts grouped by retailer identity.
    top_rows = db.execute(
        select(
            Offer.owner_id,
            func.coalesce(User.business_name, Offer.merchant_name).label("name"),
            func.count(Receipt.id).label("claims"),
            func.coalesce(func.sum(Receipt.total_cents), 0).label("spend_cents"),
            func.coalesce(func.sum(Receipt.cashback_cents), 0).label("cashback_cents"),
        )
        .join(Offer, Offer.id == Receipt.offer_id)
        .outerjoin(User, User.id == Offer.owner_id)
        .where(Receipt.status.in_(["APPROVED", "PAID"]))
        .group_by(Offer.owner_id, func.coalesce(User.business_name, Offer.merchant_name))
        .order_by(text("spend_cents DESC"))
        .limit(5)
    ).all()
    top_retailers = [
        {
            "id": r.owner_id,
            "name": r.name,
            "claims": int(r.claims),
            "spendCents": int(r.spend_cents),
            "cashbackCents": int(r.cashback_cents),
        }
        for r in top_rows
    ]

    # Recent activity from immutable audit log, sensitive fields redacted.
    activity_rows = db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(10)).all()
    activities = _audit_out_list(db, list(activity_rows))

    return {
        "metrics": metrics,
        "activitySeries": activity_series,
        "cashbackGoal": {
            "distributedCents": int(distributed_month),
            "targetCents": target,
            "percent": percent,
            "daysRemaining": days_remaining,
        },
        "recentReceipts": recent_receipts,
        "topRetailers": top_retailers,
        "activities": activities,
    }


# ---------------------------------------------------------------------------
# Reports (server-defined descriptors; no fake downloads)
# ---------------------------------------------------------------------------


def report_catalog() -> list[dict[str, str]]:
    return list(REPORT_CATALOG)


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

_SENSITIVE_KEYS = {"password", "password_hash", "token", "token_hash", "secret", "payment_credentials", "raw_body", "upi_id"}


def _redact(detail: Any) -> dict:
    if not isinstance(detail, dict):
        return {}
    return {k: v for k, v in detail.items() if str(k).lower() not in _SENSITIVE_KEYS}


_SCOPE_LABELS = {
    "payout": "Payouts",
    "user": "Customers",
    "retailer": "Retailers",
    "receipt": "Receipts",
    "offer": "Offers",
    "system_setting": "Settings",
    "support_request": "Support",
    "wallet_ledger": "Wallet",
}

_ACTION_LABELS = {
    "payout.complete": "Completed payout",
    "payout.cancel": "Cancelled payout",
    "admin.customer.create": "Created customer",
    "admin.retailer.create": "Created retailer",
    "admin.customer.create.denied": "Denied customer creation",
    "receipt.reverse": "Reversed receipt",
    "receipt.review_approve": "Approved receipt",
    "receipt.review_reject": "Rejected receipt",
    "system_setting.update": "Updated setting",
    "customers.list": "Viewed customers",
    "customers.merchant_breakdown": "Viewed customer breakdown",
    "customers.transactions": "Viewed customer transactions",
    "support.status": "Updated support status",
    "admin.user.create": "Created user account",
    "admin.admin.create": "Created admin account",
    "admin.user.update": "Updated user account",
    "admin.user.cashback.grant": "Granted platform cashback",
    "admin.user.cashback.revoke": "Revoked platform cashback",
    "admin.user.password_reset": "Reset user password",
    "admin.user.access.suspend": "Suspended application access",
    "admin.user.access.restore": "Restored application access",
}


def _audit_out(db: Session, a: AuditLog) -> dict:
    actor = db.get(User, a.actor_user_id) if a.actor_user_id else None
    return {
        "actor": actor.full_name if actor and actor.full_name else (actor.email if actor else "System"),
        "action": a.action,
        "actionLabel": _ACTION_LABELS.get(a.action, a.action),
        "detail": _safe_detail_text(a),
        "time": _fmt_dt(a.created_at),
        "scope": _SCOPE_LABELS.get(a.entity_type, a.entity_type),
        # extras
        "entity_id": a.entity_id,
        "actor_kind": a.actor_kind,
        "detail_json": _redact(a.detail or {}),
    }


def _safe_detail_text(a: AuditLog) -> str:
    d = _redact(a.detail or {})
    parts = [f"{k}={v}" for k, v in d.items()]
    base = f"{a.entity_type} {a.entity_id}".strip()
    return base + (" " + " ".join(parts) if parts else "")


def _audit_out_list(db: Session, items: list[AuditLog]) -> list[dict]:
    """Batch actor lookup (no N+1)."""
    actor_ids = list({a.actor_user_id for a in items if a.actor_user_id})
    actors = {u.id: u for u in db.scalars(select(User).where(User.id.in_(actor_ids))).all()} if actor_ids else {}
    out = []
    for a in items:
        actor = actors.get(a.actor_user_id) if a.actor_user_id else None
        out.append(
            {
                "id": str(a.id),
                "store_id": str(a.store_id) if a.store_id else None,
                "actor": actor.full_name if actor and actor.full_name else (actor.email if actor else "System"),
                "action": a.action,
                "actionLabel": _ACTION_LABELS.get(a.action, a.action),
                "detail": _safe_detail_text(a),
                "time": _fmt_dt(a.created_at),
                "scope": _SCOPE_LABELS.get(a.entity_type, a.entity_type),
                "entity_id": a.entity_id,
                "actor_kind": a.actor_kind,
                "detail_json": _redact(a.detail or {}),
            }
        )
    return out


def list_audit_logs(
    db: Session,
    *,
    page: int,
    page_size: int,
    search: str | None = None,
    store_id: uuid.UUID | None = None,
) -> dict:
    base = select(AuditLog)
    if store_id is not None:
        base = base.where(AuditLog.store_id == store_id)
    if search and search.strip():
        like = f"%{search.strip()}%"
        base = base.where(or_(AuditLog.action.ilike(like), AuditLog.entity_id.ilike(like), AuditLog.entity_type.ilike(like)))
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    rows = db.scalars(base.order_by(AuditLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size)).all()

    now = datetime.now(UTC)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    events_this_month = (
        db.scalar(select(func.count()).select_from(base.where(AuditLog.created_at >= month_start).subquery())) or 0
    )
    attributed = db.scalar(select(func.count()).select_from(base.where(AuditLog.actor_user_id.is_not(None)).subquery())) or 0
    attributed_percent = int(round(100.0 * int(attributed) / int(total))) if total else 100

    return {
        "eventsThisMonth": int(events_this_month),
        "attributedPercent": attributed_percent,
        "unresolvedAnomalies": 0,
        "entries": _audit_out_list(db, list(rows)),
        "page": page,
        "page_size": page_size,
        "total": int(total),
    }


# ---------------------------------------------------------------------------
# System settings
# ---------------------------------------------------------------------------


def _setting_out(s: SystemSetting) -> dict:
    return {"key": s.key, "label": s.label, "description": s.description, "enabled": bool(s.enabled)}


def list_system_settings(db: Session) -> list[dict]:
    rows = db.scalars(select(SystemSetting).order_by(SystemSetting.key.asc())).all()
    return [_setting_out(s) for s in rows]


def patch_system_setting(db: Session, admin: User, key: str, enabled: bool) -> dict:
    key = key.strip()
    setting = db.scalar(select(SystemSetting).where(SystemSetting.key == key).with_for_update())
    if setting is None:
        raise NotFound("Unknown setting key.")
    if setting.value_type != "boolean":
        raise ValidationError("Only boolean settings can be toggled.")
    if any(key.lower().startswith(p) for p in CRITICAL_SETTING_PREFIXES):
        # Critical financial settings require explicit validation; not this generic route.
        raise Forbidden("Critical financial settings cannot be changed via this route.")
    before = bool(setting.enabled)
    setting.enabled = bool(enabled)
    setting.updated_by = admin.id
    setting.updated_at = datetime.now(UTC)
    audit(
        db,
        admin,
        "system_setting.update",
        "system_setting",
        key,
        {"key": key, "before": before, "after": bool(enabled)},
    )
    db.flush()
    return _setting_out(setting)


# ---------------------------------------------------------------------------
# Support (unchanged)
# ---------------------------------------------------------------------------


def update_support_status(db: Session, admin: User, request_id: uuid.UUID, status: str) -> SupportRequest:
    row = db.get(SupportRequest, request_id)
    if row is None:
        raise NotFound()
    row.status = status
    audit(db, admin, "support.status", "support_request", str(row.id), {"status": status})
    db.flush()
    return row


def set_admin_stores(db: Session, actor: User, member_id: uuid.UUID, store_ids: list[uuid.UUID]) -> dict:
    """Replace an admin's store assignments (super-admin only, enforced by the router)."""
    member = db.get(User, member_id)
    if member is None or member.deleted_at is not None:
        raise NotFound("Admin not found.")
    member_roles = db.scalars(select(UserRole.role).where(UserRole.user_id == member_id)).all()
    if "super_admin" in member_roles:
        return {"store_ids": [], "ignored": True}  # super admins are global by role

    unique_ids = list(dict.fromkeys(store_ids))
    found = set(db.scalars(select(Store.id).where(Store.id.in_(unique_ids))).all()) if unique_ids else set()
    missing = [str(i) for i in unique_ids if i not in found]
    if missing:
        raise ValidationError(f"Unknown store ids: {', '.join(missing[:3])}")

    existing = set(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == member_id)).all())
    desired = set(unique_ids)
    added, removed = sorted(desired - existing), sorted(existing - desired)
    if removed:
        db.execute(
            delete(AdminStoreAssignment).where(
                AdminStoreAssignment.admin_id == member_id, AdminStoreAssignment.store_id.in_(removed)
            )
        )
    for store_id in added:
        db.add(AdminStoreAssignment(admin_id=member_id, store_id=store_id, assigned_by=actor.id))
    audit(
        db,
        actor,
        "admin.team.store_assignment",
        "user",
        str(member_id),
        {"added": [str(i) for i in added], "removed": [str(i) for i in removed]},
    )
    db.flush()
    return {"store_ids": [str(i) for i in unique_ids], "ignored": False}
