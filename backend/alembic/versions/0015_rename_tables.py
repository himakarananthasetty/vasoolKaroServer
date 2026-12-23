r"""Rename application tables with the vasoolkaro_customer_ prefix.

Revision ID: 0015_rename_tables
Revises: 0014_receipt_images
Create Date: 2026-12-22

All customer-domain tables are renamed to ``vasoolkaro_customer_*``. The
identity table is ``vasoolkaro_customer_app_user`` and the store/workspace
table is ``vasoolkaro_customer_tenant``. The migration metadata table is
``master_vasoolkaro`` (no customer name) and is managed by Alembic as its
version table.
"""

from alembic import op

revision = "0015_rename_tables"
down_revision = "0014_receipt_images"
branch_labels = None
depends_on = None

RENAMES: tuple[tuple[str, str], ...] = (
    ("users", "vasoolkaro_customer_app_user"),
    ("user_roles", "vasoolkaro_customer_user_roles"),
    ("sessions", "vasoolkaro_customer_sessions"),
    ("password_reset_tokens", "vasoolkaro_customer_password_reset_tokens"),
    ("offers", "vasoolkaro_customer_offers"),
    ("receipts", "vasoolkaro_customer_receipts"),
    ("receipt_images", "vasoolkaro_customer_receipt_images"),
    ("wallet_ledger", "vasoolkaro_customer_wallet_ledger"),
    ("payouts", "vasoolkaro_customer_payouts"),
    ("payout_entries", "vasoolkaro_customer_payout_entries"),
    ("referral_bonuses", "vasoolkaro_customer_referral_bonuses"),
    ("saved_offers", "vasoolkaro_customer_saved_offers"),
    ("notifications", "vasoolkaro_customer_notifications"),
    ("push_subscriptions", "vasoolkaro_customer_push_subscriptions"),
    ("support_requests", "vasoolkaro_customer_support_requests"),
    ("todos", "vasoolkaro_customer_todos"),
    ("rate_limit_events", "vasoolkaro_customer_rate_limit_events"),
    ("audit_log", "vasoolkaro_customer_audit_log"),
    ("system_settings", "vasoolkaro_customer_system_settings"),
    ("offer_activations", "vasoolkaro_customer_offer_activations"),
    ("user_locations", "vasoolkaro_customer_user_locations"),
    ("stores", "vasoolkaro_customer_tenant"),
    ("admin_store_assignments", "vasoolkaro_customer_admin_store_assignments"),
    ("store_access_history", "vasoolkaro_customer_store_access_history"),
    ("receipt_review_history", "vasoolkaro_customer_receipt_review_history"),
    ("cashback_transactions", "vasoolkaro_customer_cashback_transactions"),
    ("admin_cashback_transactions", "vasoolkaro_customer_admin_cashback_transactions"),
)


def upgrade() -> None:
    for old, new in RENAMES:
        op.execute(
            f"""DO $$ BEGIN
  IF to_regclass('public.{old}') IS NOT NULL AND to_regclass('public.{new}') IS NULL THEN
    ALTER TABLE public.{old} RENAME TO {new};
  END IF;
END $$;"""
        )

    # Alembic's version table is renamed to master_vasoolkaro. Normally env.py
    # performs this bootstrap before Alembic reads the current revision; the
    # guarded block also covers offline/manual migration runs.
    op.execute(
        """DO $$ BEGIN
  IF to_regclass('public.alembic_version') IS NOT NULL
     AND to_regclass('public.master_vasoolkaro') IS NULL THEN
    ALTER TABLE public.alembic_version RENAME TO master_vasoolkaro;
  END IF;
END $$;"""
    )


def downgrade() -> None:
    for old, new in reversed(RENAMES):
        op.execute(
            f"""DO $$ BEGIN
  IF to_regclass('public.{new}') IS NOT NULL AND to_regclass('public.{old}') IS NULL THEN
    ALTER TABLE public.{new} RENAME TO {old};
  END IF;
END $$;"""
        )
    # Keep master_vasoolkaro as Alembic's configured version table; renaming it
    # back would break the active Alembic context.
