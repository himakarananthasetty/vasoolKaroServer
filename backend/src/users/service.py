from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.config import get_settings
from src.core.errors import DeleteBlocked, DobLocked, MinimumAge, ValidationError
from src.db.models import (
    Notification,
    Offer,
    Payout,
    PushSubscription,
    Receipt,
    SavedOffer,
    SupportRequest,
    Todo,
    User,
    UserLocation,
    WalletLedger,
)
from src.db.models import (
    Session as UserSession,
)

PHONE_RE = re.compile(r"^\+?[0-9 ()-]{7,20}$")

# Blockers for account deletion (existing product behavior).
DELETE_BLOCKERS = {
    "wallet_history": "Wallet history exists; the account cannot be deleted.",
    "open_payouts": "You have an open payout request.",
    "open_claims": "You have claims under review.",
    "has_offers": "Retailer accounts with offers cannot be deleted.",
}


def get_profile(db: Session, user: User) -> User:
    return user


def update_profile(
    db: Session,
    user: User,
    *,
    full_name: str | None = None,
    phone_number: str | None = None,
    date_of_birth=None,
    address: str | None = None,
    notify_offers: bool | None = None,
    notify_receipts: bool | None = None,
    marketing_opt_in: bool | None = None,
    personalised_offers: bool | None = None,
) -> User:
    if full_name is not None:
        user.full_name = full_name.strip() or None
    if phone_number is not None:
        if phone_number != "" and not PHONE_RE.match(phone_number):
            raise ValidationError("Invalid phone number.")
        user.phone_number = phone_number or None
    if date_of_birth is not None:
        if user.date_of_birth is not None:
            raise DobLocked()
        today = datetime.now(UTC).date()
        if date_of_birth > today:
            raise ValidationError("Date of birth cannot be in the future.")
        age = today.year - date_of_birth.year - ((today.month, today.day) < (date_of_birth.month, date_of_birth.day))
        if age < 13:
            raise MinimumAge()
        user.date_of_birth = date_of_birth
    if address is not None:
        if len(address) > 200:
            raise ValidationError("Address is limited to 200 characters.")
        user.address = address or None
    if notify_offers is not None:
        user.notify_offers = notify_offers
    if notify_receipts is not None:
        user.notify_receipts = notify_receipts
    if marketing_opt_in is not None:
        user.marketing_opt_in = marketing_opt_in
    if personalised_offers is not None:
        user.personalised_offers = personalised_offers
    db.flush()
    return user


def deactivate(db: Session, user: User) -> None:
    user.deactivated_at = datetime.now(UTC)
    db.flush()


def reactivate(db: Session, user: User) -> None:
    user.deactivated_at = None
    db.flush()


def deletion_blockers(db: Session, user: User) -> str | None:
    has_ledger = db.scalar(select(WalletLedger.id).where(WalletLedger.user_id == user.id).limit(1))
    if has_ledger is not None:
        return "wallet_history"
    open_payout = db.scalar(select(Payout.id).where(Payout.user_id == user.id, Payout.status == "REQUESTED").limit(1))
    if open_payout is not None:
        return "open_payouts"
    open_claim = db.scalar(
        select(Receipt.id).where(Receipt.user_id == user.id, Receipt.status.in_(["SUBMITTED", "REVIEWING"])).limit(1)
    )
    if open_claim is not None:
        return "open_claims"
    has_offers = db.scalar(select(Offer.id).where(Offer.owner_id == user.id).limit(1))
    if has_offers is not None:
        return "has_offers"
    return None


def delete_account(db: Session, user: User) -> None:
    # Concurrency-safe single transaction: lock the user row AND serialize
    # against concurrent claims/payouts on the same account, then re-check
    # blockers inside the transaction. Router owns commit; any failure rolls back.
    from sqlalchemy import text as _text  # noqa: PLC0415

    locked = db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked is None or locked.deleted_at is not None:
        raise DeleteBlocked("Account is already deleted.")
    user = locked
    # serialize vs submit_receipt / request_payout advisory locks
    db.execute(_text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"account:{user.id}"})
    # re-check blockers inside the locked transaction
    blocker = deletion_blockers(db, user)
    if blocker is not None:
        raise DeleteBlocked(blocker)

    # No financial history: remove personal app records (financial tables are
    # empty by definition of the blockers), then anonymize + soft-delete.
    db.query(Todo).filter(Todo.user_id == user.id).delete()
    db.query(SavedOffer).filter(SavedOffer.user_id == user.id).delete()
    db.query(Notification).filter(Notification.user_id == user.id).delete()
    db.query(PushSubscription).filter(PushSubscription.user_id == user.id).delete()
    db.query(SupportRequest).filter(SupportRequest.user_id == user.id).delete()
    db.query(UserSession).filter(UserSession.user_id == user.id).delete()
    # Rejected receipts carry no financial history; approved/paid are retained (§16).
    db.query(Receipt).filter(Receipt.user_id == user.id, Receipt.status == "REJECTED").delete()

    user.full_name = None
    user.phone_number = None
    user.address = None
    user.avatar_path = None
    user.email = f"deleted-{user.id}@invalid.vasoolkaro"
    user.password_hash = "!"
    user.deleted_at = datetime.now(UTC)
    db.flush()


ALLOWED_AVATAR_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}


def _sniff_image_type(content: bytes) -> str | None:
    """Return the real image type from magic bytes, ignoring the client-declared type."""
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return None


def delete_avatar(db: Session, user: User) -> None:
    if not user.avatar_path:
        raise ValidationError("No avatar to remove.")
    try:
        Path(user.avatar_path).unlink(missing_ok=True)
    except OSError:
        pass
    user.avatar_path = None
    db.flush()


def save_avatar(db: Session, user: User, upload: UploadFile, content: bytes) -> str:
    settings = get_settings()
    if len(content) > settings.avatar_max_bytes:
        raise ValidationError("Avatar exceeds the 2 MB size limit.")
    sniffed = _sniff_image_type(content)
    if sniffed is None or sniffed not in ALLOWED_AVATAR_TYPES:
        raise ValidationError("Avatar must be a real JPEG, PNG, or WebP image.")
    ext = ALLOWED_AVATAR_TYPES[sniffed]
    base = Path(settings.avatar_dir) / str(user.id)
    base.mkdir(parents=True, exist_ok=True)
    old = user.avatar_path
    path = base / f"avatar-{uuid.uuid4().hex[:12]}{ext}"
    path.write_bytes(content)
    user.avatar_path = str(path)
    db.flush()
    if old:
        try:
            Path(old).unlink(missing_ok=True)
        except OSError:
            pass
    return user.avatar_path


def save_location(
    db: Session,
    user: User,
    *,
    latitude: float,
    longitude: float,
    accuracy_meters: float | None,
    recorded_at,
) -> UserLocation:
    """Overwrite the caller's latest position (one row per user).

    The row is always keyed to ``user.id``; no caller-supplied identifier is
    accepted. Coordinates are rounded to the NUMERIC(9, 6) precision so the
    database stores exactly what the client sent.
    """
    row = db.get(UserLocation, user.id)
    if row is None:
        row = UserLocation(user_id=user.id)
        db.add(row)
    row.latitude = round(float(latitude), 6)
    row.longitude = round(float(longitude), 6)
    row.accuracy_meters = None if accuracy_meters is None else float(accuracy_meters)
    row.recorded_at = recorded_at
    db.flush()
    return row
