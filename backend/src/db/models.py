"""SQLAlchemy models for the VasoolKaro schema (27 tables, vasoolkaro_customer_*)."""

import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Double,
    Enum,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from src.db.base import Base, uuid7


def _uuid7(ctx):
    return uuid7()


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class UpdatedAtMixin:
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class User(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "vasoolkaro_customer_app_user"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    email: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(120))
    account_type: Mapped[str] = mapped_column(
        Enum("shopper", "retailer", name="user_account_type"), nullable=False, server_default="shopper"
    )
    business_name: Mapped[str | None] = mapped_column(String(80))
    # Store attribution for retailer accounts (the retailer → store link).
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL"))
    phone_number: Mapped[str | None] = mapped_column(String(20))
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    address: Mapped[str | None] = mapped_column(String(200))
    avatar_path: Mapped[str | None] = mapped_column(Text)
    referral_code: Mapped[str] = mapped_column(String(8), nullable=False, unique=True)
    referred_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    notify_offers: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    notify_receipts: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    marketing_opt_in: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    personalised_offers: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    deactivated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    access_suspended_by_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    __table_args__ = (
        CheckConstraint(
            "(account_type = 'shopper') OR (business_name IS NOT NULL AND char_length(business_name) BETWEEN 2 AND 80)",
            name="chk_users_retailer_business_name",
        ),
        CheckConstraint(
            "date_of_birth IS NULL OR date_of_birth <= CURRENT_DATE - INTERVAL '13 years'",
            name="chk_users_dob_age",
        ),
        CheckConstraint(
            "phone_number IS NULL OR phone_number ~ '^\\+?[0-9 ()-]{7,20}$'",
            name="chk_users_phone",
        ),
        Index("idx_users_referred_by", "referred_by"),
        Index("idx_users_store_retailer", "store_id", postgresql_where=text("account_type = 'retailer'")),
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
    )

    roles = relationship("UserRole", back_populates="user", cascade="all, delete-orphan")


class UserRole(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_user_roles"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(
        Enum("shopper", "retailer", "admin", "super_admin", "reviewer", name="user_role"), primary_key=True
    )

    user = relationship("User", back_populates="roles")


class Session(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    user_agent: Mapped[str | None] = mapped_column(Text)
    ip_address: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("idx_sessions_user_active", "user_id", postgresql_where=text("revoked_at IS NULL")),)


class PasswordResetToken(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_password_reset_tokens"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("idx_prt_user", "user_id", "created_at"),)


class Offer(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "vasoolkaro_customer_offers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL"))
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL")
    )
    merchant_name: Mapped[str] = mapped_column(String(80), nullable=False)
    merchant_address: Mapped[str | None] = mapped_column(String(140))
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(40), nullable=False)
    cashback_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    budget_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reserved_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    spent_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    min_purchase_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    per_user_limit: Mapped[int] = mapped_column(SmallInteger, nullable=False, server_default=text("1"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"), default=1)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("ends_at > starts_at", name="chk_offers_window"),
        CheckConstraint("cashback_cents BETWEEN 1 AND 5000", name="chk_offers_cashback"),
        CheckConstraint("min_purchase_cents BETWEEN 0 AND 10000000", name="chk_offers_min_purchase"),
        CheckConstraint("per_user_limit BETWEEN 1 AND 100", name="chk_offers_per_user_limit"),
        CheckConstraint("reserved_cents + spent_cents <= budget_cents", name="chk_offers_budget"),
        CheckConstraint("budget_cents > 0", name="chk_offers_budget_positive"),
        Index("idx_offers_browse", "active", "ends_at"),
        Index("idx_offers_owner", "owner_id"),
    )


class Receipt(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_receipts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    offer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_offers.id", ondelete="RESTRICT"), nullable=False
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL"))
    merchant_name: Mapped[str] = mapped_column(String(80), nullable=False)
    purchase_date: Mapped[date] = mapped_column(Date, nullable=False)
    total_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    receipt_number: Mapped[str] = mapped_column(String(40), nullable=False)
    card_last4: Mapped[str | None] = mapped_column(String(4))
    fingerprint: Mapped[bytes] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Enum("SUBMITTED", "REVIEWING", "APPROVED", "PAID", "REJECTED", "REVERSED", name="receipt_status"),
        nullable=False,
        server_default="SUBMITTED",
    )
    cashback_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("total_cents > 0 AND total_cents <= 10000000", name="chk_receipts_total"),
        CheckConstraint("card_last4 IS NULL OR card_last4 ~ '^[0-9]{4}$'", name="chk_receipts_card_last4"),
        Index(
            "uq_receipts_fingerprint_live",
            "fingerprint",
            unique=True,
            postgresql_where=text("status <> 'REJECTED'"),
        ),
        Index("idx_receipts_user_submitted", "user_id", "submitted_at"),
        Index("idx_receipts_offer_status", "offer_id", "status"),
    )




class ReceiptImage(Base, TimestampMixin, UpdatedAtMixin):
    """Evidence image metadata for a receipt; bytes live in the storage adapter."""

    __tablename__ = "vasoolkaro_customer_receipt_images"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_receipts.id", ondelete="CASCADE"), nullable=False
    )
    storage_key: Mapped[str] = mapped_column(String(500), nullable=False, unique=True)
    original_filename: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("receipt_id", name="uq_receipt_images_receipt"),
        CheckConstraint("size_bytes > 0", name="chk_receipt_image_size"),
        Index("idx_receipt_images_uploaded_by", "uploaded_by"),
    )


class Submission(Base, TimestampMixin, UpdatedAtMixin):
    """Mobile app receipt/claim submission (pending/review workflow)."""

    __tablename__ = "vasoolkaro_customer_submissions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    offer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_offers.id", ondelete="RESTRICT"), nullable=False
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL")
    )
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    merchant_name: Mapped[str | None] = mapped_column(Text)
    purchase_date: Mapped[date | None] = mapped_column(Date)
    total_cents: Mapped[int | None] = mapped_column(BigInteger)
    receipt_number: Mapped[str | None] = mapped_column(String(40))
    card_last4: Mapped[str | None] = mapped_column(String(4))
    rejection_reason: Mapped[str | None] = mapped_column(Text)
    fingerprint: Mapped[str | None] = mapped_column(Text)
    cashback_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"), default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="pending")
    reason: Mapped[str | None] = mapped_column(Text)
    metadata_json: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    image_storage_key: Mapped[str | None] = mapped_column(String(500))
    image_original_filename: Mapped[str | None] = mapped_column(String(255))
    image_content_type: Mapped[str | None] = mapped_column(String(100))
    image_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    image_sha256: Mapped[str | None] = mapped_column(String(64))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="chk_submissions_amount"),
        UniqueConstraint("user_id", "idempotency_key", name="uq_submissions_user_idempotency"),
        Index("idx_submissions_user_created", "user_id", "created_at"),
        Index("idx_submissions_status_created", "status", "created_at"),
        Index("idx_submissions_store_status", "store_id", "status"),
    )


class WalletLedger(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_wallet_ledger"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL"))
    entry_type: Mapped[str] = mapped_column(
        Enum(
            "RECEIPT_CASHBACK",
            "REFERRAL_BONUS",
            "REVERSAL",
            "STORE_GRANT",
            "STORE_REVOKE",
            "ADMIN_GRANT",
            "ADMIN_REVOKE",
            name="ledger_entry_type",
        ),
        nullable=False,
    )
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reference_key: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    description: Mapped[str | None] = mapped_column(String(200))
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reversal_of: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_wallet_ledger.id", use_alter=True)
    )

    __table_args__ = (
        CheckConstraint(
            "(entry_type IN ('REVERSAL', 'STORE_REVOKE', 'ADMIN_REVOKE') AND amount_cents < 0 AND reversal_of IS NOT NULL)"
            " OR (entry_type NOT IN ('REVERSAL', 'STORE_REVOKE', 'ADMIN_REVOKE') AND amount_cents > 0 AND reversal_of IS NULL)",
            name="chk_ledger_sign_rules",
        ),
        Index("idx_ledger_user_created", "user_id", "created_at"),
        Index("idx_ledger_store_user_type", "store_id", "user_id", "entry_type"),
        Index("idx_ledger_reversal_of", "reversal_of"),
    )


class Payout(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_payouts"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )
    method: Mapped[str] = mapped_column(Enum("UPI", "CASH", name="payout_method"), nullable=False)
    upi_id: Mapped[str | None] = mapped_column(String(100))
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(
        Enum("REQUESTED", "PAID", "CANCELLED", name="payout_status"), nullable=False, server_default="REQUESTED"
    )
    payment_reference: Mapped[str | None] = mapped_column(String(64))
    note: Mapped[str | None] = mapped_column(String(200))
    idempotency_key: Mapped[str | None] = mapped_column(String(64))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="chk_payouts_amount"),
        CheckConstraint("(method = 'UPI') = (upi_id IS NOT NULL)", name="chk_payouts_upi_pairing"),
        CheckConstraint("(status = 'PAID') = (payment_reference IS NOT NULL)", name="chk_payouts_paid_reference"),
        CheckConstraint("(status = 'CANCELLED') = (note IS NOT NULL)", name="chk_payouts_cancel_note"),
        CheckConstraint("(status = 'REQUESTED') = (settled_at IS NULL)", name="chk_payouts_settled_pairing"),
        CheckConstraint(
            "upi_id IS NULL OR upi_id ~ '^[a-zA-Z0-9._-]{2,255}@[a-zA-Z][a-zA-Z0-9-]{1,61}[a-zA-Z]$'",
            name="chk_payouts_upi_format",
        ),
        Index(
            "uq_payouts_one_open",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'REQUESTED'"),
        ),
        Index(
            "uq_payouts_reference_paid",
            "payment_reference",
            unique=True,
            postgresql_where=text("status = 'PAID'"),
        ),
        UniqueConstraint("user_id", "idempotency_key", name="uq_payouts_idempotency"),
        Index("idx_payouts_user_requested", "user_id", "requested_at"),
        Index(
            "idx_payouts_open",
            "status",
            postgresql_where=text("status = 'REQUESTED'"),
        ),
    )


class PayoutEntry(Base):
    __tablename__ = "vasoolkaro_customer_payout_entries"

    ledger_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_wallet_ledger.id", ondelete="CASCADE"), primary_key=True
    )
    payout_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_payouts.id", ondelete="CASCADE"), nullable=False
    )

    __table_args__ = (Index("idx_payout_entries_payout", "payout_id"),)


class ReferralBonus(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_referral_bonuses"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(Enum("INVITE_ACCEPTED", "INVITE_SENT", name="referral_reason"), nullable=False)
    counterpart_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )

    __table_args__ = (
        CheckConstraint("amount_cents > 0", name="chk_referral_amount"),
        UniqueConstraint("user_id", "counterpart_id", "reason", name="uq_referral_pair"),
        Index("idx_referral_user", "user_id", "created_at"),
    )


class SavedOffer(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_saved_offers"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    offer_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_offers.id", ondelete="CASCADE"), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("user_id", "offer_id", name="uq_saved_offers"),
        Index("idx_saved_offers_offer", "offer_id"),
    )


class Notification(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_notifications"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(Enum("RECEIPT_APPROVED", "RECEIPT_REJECTED", name="notification_kind"), nullable=False)
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_receipts.id", ondelete="CASCADE"), nullable=False
    )
    merchant_name: Mapped[str] = mapped_column(String(80), nullable=False)
    cashback_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("receipt_id", "kind", name="uq_notifications_receipt_kind"),
        Index("idx_notifications_user", "user_id", "created_at"),
    )


class PushSubscription(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_push_subscriptions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    endpoint: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    p256dh: Mapped[str] = mapped_column(String(256), nullable=False)
    auth_key: Mapped[str] = mapped_column(String(256), nullable=False)

    __table_args__ = (Index("idx_push_user", "user_id"),)


class SupportRequest(Base, TimestampMixin, UpdatedAtMixin):
    __tablename__ = "vasoolkaro_customer_support_requests"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    topic: Mapped[str] = mapped_column(Enum("ACCOUNT", "CASHBACK", "OFFERS", "OTHER", name="support_topic"), nullable=False)
    message: Mapped[str] = mapped_column(String(2000), nullable=False)
    status: Mapped[str] = mapped_column(
        Enum("OPEN", "ANSWERED", "CLOSED", "IN_PROGRESS", "RESOLVED", name="support_status"),
        nullable=False,
        server_default="OPEN",
    )
    submission_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_submissions.id", ondelete="CASCADE"), unique=True
    )
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL")
    )
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )

    __table_args__ = (
        Index("idx_support_user", "user_id", "created_at"),
        Index("idx_support_status", "status", "created_at"),
        Index("idx_support_assigned_to", "assigned_to", "status"),
        Index("idx_support_store_status", "store_id", "status", "created_at"),
    )


class SupportMessage(Base):
    """Append-only plain-text messages on a support ticket."""

    __tablename__ = "vasoolkaro_customer_support_messages"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    support_request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_support_requests.id", ondelete="CASCADE"), nullable=False
    )
    sender_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    sender_role: Mapped[str] = mapped_column(String(20), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("idx_support_messages_ticket", "support_request_id", "id"),)


class Todo(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_todos"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    due_on: Mapped[date] = mapped_column(Date, nullable=False)
    completed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))

    __table_args__ = (Index("idx_todos_user_due", "user_id", "due_on"),)


class RateLimitEvent(Base):
    __tablename__ = "vasoolkaro_customer_rate_limit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subject_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    subject_id: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("idx_rle_window", "action", "subject_kind", "subject_id", "occurred_at"),)


class AuditLog(Base):
    __tablename__ = "vasoolkaro_customer_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    store_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="SET NULL"))
    actor_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(40), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        Index("idx_audit_entity", "entity_type", "entity_id"),
        Index("idx_audit_actor", "actor_user_id", "created_at"),
    )


class SystemSetting(Base):
    """Server-controlled boolean feature toggles (admin-backend-handoff §14)."""

    __tablename__ = "vasoolkaro_customer_system_settings"

    key: Mapped[str] = mapped_column(String(120), primary_key=True)
    label: Mapped[str] = mapped_column(String(120), nullable=False, server_default="")
    description: Mapped[str] = mapped_column(String(500), nullable=False, server_default="")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    value_type: Mapped[str] = mapped_column(String(20), nullable=False, server_default="boolean")
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class OfferActivation(Base, TimestampMixin):
    __tablename__ = "vasoolkaro_customer_offer_activations"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    offer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("vasoolkaro_customer_offers.id"), nullable=False)

    __table_args__ = (
        UniqueConstraint("user_id", "offer_id", name="uq_offer_activation_user_offer"),
        Index("idx_offer_activation_user_created", "user_id", "created_at"),
    )


class UserLocation(Base, TimestampMixin, UpdatedAtMixin):
    """Latest saved device position, one row per user (POST /me/location).

    Private to its owner: no list/read endpoint exposes other users' rows.
    """

    __tablename__ = "vasoolkaro_customer_user_locations"

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), primary_key=True
    )
    latitude: Mapped[float] = mapped_column(Numeric(9, 6), nullable=False)
    longitude: Mapped[float] = mapped_column(Numeric(9, 6), nullable=False)
    accuracy_meters: Mapped[float | None] = mapped_column(Double)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("latitude BETWEEN -90 AND 90", name="chk_user_location_latitude"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="chk_user_location_longitude"),
    )


class Store(Base, TimestampMixin, UpdatedAtMixin):
    """A store/workspace that scopes admin access and financial reporting."""

    __tablename__ = "vasoolkaro_customer_tenant"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    location: Mapped[str | None] = mapped_column(String(140))
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="active")

    __table_args__ = (
        CheckConstraint("status IN ('active', 'pending', 'suspended')", name="chk_stores_status"),
        Index("idx_stores_status", "status"),
    )


class AdminStoreAssignment(Base, TimestampMixin):
    """Which stores an admin may access; super admins are global by role."""

    __tablename__ = "vasoolkaro_customer_admin_store_assignments"

    admin_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), primary_key=True
    )
    store_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="CASCADE"), primary_key=True
    )
    assigned_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("idx_admin_store_store", "store_id"),)


class StoreAccessHistory(Base):
    """Tracked store access events; backs firstAccess/lastAccess/visits."""

    __tablename__ = "vasoolkaro_customer_store_access_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    store_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="CASCADE"), nullable=False
    )
    accessed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("idx_access_history_store_user", "store_id", "user_id", "accessed_at"),)


class ReceiptReviewHistory(Base):
    """Immutable audit of receipt status transitions."""

    __tablename__ = "vasoolkaro_customer_receipt_review_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_receipts.id", ondelete="CASCADE"), nullable=False
    )
    reviewer_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    from_status: Mapped[str] = mapped_column(String(20), nullable=False)
    to_status: Mapped[str] = mapped_column(String(20), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (Index("idx_review_history_receipt", "receipt_id", "created_at"),)


class CashbackTransaction(Base, TimestampMixin):
    """Store-scoped grant/revoke record; the ledger row is appended atomically."""

    __tablename__ = "vasoolkaro_customer_cashback_transactions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    store_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_tenant.id", ondelete="RESTRICT"), nullable=False
    )
    recipient_type: Mapped[str] = mapped_column(String(10), nullable=False)
    recipient_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    source_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_cashback_transactions.id")
    )
    ledger_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    performed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    previous_balance_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        CheckConstraint("recipient_type IN ('user', 'retailer')", name="chk_cashback_tx_recipient"),
        CheckConstraint("direction IN ('grant', 'revoke')", name="chk_cashback_tx_direction"),
        CheckConstraint("amount_cents > 0", name="chk_cashback_tx_amount"),
        Index("idx_cashback_tx_store", "store_id", "created_at"),
        Index("idx_cashback_tx_recipient", "store_id", "recipient_id", "created_at"),
    )


class AdminCashbackTransaction(Base, TimestampMixin):
    """Platform-scoped admin grant/revoke record; ledger row appended atomically."""

    __tablename__ = "vasoolkaro_customer_admin_cashback_transactions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    recipient_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )
    amount_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    source_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_admin_cashback_transactions.id")
    )
    ledger_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    performed_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )
    previous_balance_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_cents: Mapped[int] = mapped_column(BigInteger, nullable=False)

    __table_args__ = (
        CheckConstraint("direction IN ('grant', 'revoke')", name="chk_admin_cashback_tx_direction"),
        CheckConstraint("amount_cents > 0", name="chk_admin_cashback_tx_amount"),
        UniqueConstraint("performed_by", "idempotency_key", name="uq_admin_cashback_tx_actor_key"),
        Index("idx_admin_cashback_tx_recipient", "recipient_id", "created_at"),
        Index("idx_admin_cashback_tx_actor", "performed_by", "created_at"),
    )


class Terms(Base, TimestampMixin):
    """Versioned Terms & Conditions / Privacy Policy documents."""

    __tablename__ = "vasoolkaro_customer_terms"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=_uuid7)
    doc_type: Mapped[str] = mapped_column(String(30), nullable=False)
    audience: Mapped[str] = mapped_column(String(20), nullable=False)
    language_code: Mapped[str] = mapped_column(String(10), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    change_note: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="draft", default="draft")
    requires_accept: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"), default=True)
    effective_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="RESTRICT"), nullable=False
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    published_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="SET NULL")
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("doc_type", "audience", "language_code", "version_no", name="uq_terms_key_version"),
        Index("idx_terms_current_lookup", "doc_type", "audience", "language_code", "status", "effective_at"),
    )


class TermsAcceptance(Base):
    """User acceptance of a specific terms version."""

    __tablename__ = "vasoolkaro_customer_terms_acceptances"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    terms_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_terms.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("vasoolkaro_customer_app_user.id", ondelete="CASCADE"), nullable=False
    )
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    platform: Mapped[str | None] = mapped_column(String(20))
    ip_address: Mapped[str | None] = mapped_column(INET)
    user_agent: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint("terms_id", "user_id", name="uq_terms_acceptance_user"),
        Index("idx_terms_acceptances_user", "user_id", "accepted_at"),
    )
