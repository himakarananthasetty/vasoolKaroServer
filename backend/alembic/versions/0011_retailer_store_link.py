"""Retailer store attribution: users.store_id for retailer accounts + ledger indexes.

Revision ID: 0011_retailer_store_link
Revises: 0010_ledger_revoke_signs
Create Date: 2026-12-16

"""

from alembic import op

revision = "0011_retailer_store_link"
down_revision = "0010_ledger_revoke_signs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS store_id UUID REFERENCES stores(id) ON DELETE SET NULL;")
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_users_store_retailer ON users (store_id) "
        "WHERE account_type = 'retailer';"
    )

    # Backfill retailer → store from existing attributed receipts through the
    # offer they were submitted against (most recent receipt wins).
    op.execute(
        """\
UPDATE users u
SET store_id = pick.store_id
FROM (
    SELECT DISTINCT ON (o.owner_id) o.owner_id, r.store_id
    FROM offers o
    JOIN receipts r ON r.offer_id = o.id
    WHERE o.owner_id IS NOT NULL AND r.store_id IS NOT NULL
    ORDER BY o.owner_id, r.submitted_at DESC
) pick
WHERE u.id = pick.owner_id
  AND u.account_type = 'retailer'
  AND u.store_id IS NULL;
"""
    )

    # Backfill receipt store attribution from its offer's retailer.
    op.execute(
        """\
UPDATE receipts r
SET store_id = u.store_id
FROM offers o
JOIN users u ON u.id = o.owner_id
WHERE r.offer_id = o.id
  AND r.store_id IS NULL
  AND u.account_type = 'retailer'
  AND u.store_id IS NOT NULL;
"""
    )

    # Attribute historical receipt cashback ledger rows to the receipt's store.
    # wallet_ledger rejects UPDATE via its immutability trigger, so temporarily
    # disable that single trigger for this bounded attribution backfill only.
    op.execute("ALTER TABLE wallet_ledger DISABLE TRIGGER wallet_ledger_immutable;")
    op.execute(
        """\
UPDATE wallet_ledger wl
SET store_id = r.store_id
FROM receipts r
WHERE wl.source_id = r.id
  AND wl.store_id IS NULL
  AND r.store_id IS NOT NULL
  AND wl.entry_type IN ('RECEIPT_CASHBACK', 'REVERSAL');
"""
    )
    op.execute("ALTER TABLE wallet_ledger ENABLE TRIGGER wallet_ledger_immutable;")

    # Ledger lookup indexes documented in Part 5.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_store_user_type "
        "ON wallet_ledger (store_id, user_id, entry_type);"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_ledger_reversal_of ON wallet_ledger (reversal_of);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_ledger_reversal_of;")
    op.execute("DROP INDEX IF EXISTS idx_ledger_store_user_type;")
    op.execute("DROP INDEX IF EXISTS idx_users_store_retailer;")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS store_id;")
