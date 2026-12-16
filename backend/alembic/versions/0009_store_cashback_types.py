"""Cashback ledger entry types and original-transaction link.

Revision ID: 0009_store_cashback_types
Revises: 0008_store_foundation
Create Date: 2026-12-15

"""

from alembic import op

revision = "0009_store_cashback_types"
down_revision = "0008_store_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE ledger_entry_type ADD VALUE IF NOT EXISTS 'STORE_GRANT';")
    op.execute("ALTER TYPE ledger_entry_type ADD VALUE IF NOT EXISTS 'STORE_REVOKE';")
    op.execute("ALTER TABLE cashback_transactions ADD COLUMN ledger_id UUID;")
    op.execute("CREATE INDEX idx_cashback_tx_recipient ON cashback_transactions (store_id, recipient_id, created_at DESC);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_cashback_tx_recipient;")
    op.execute("ALTER TABLE cashback_transactions DROP COLUMN IF EXISTS ledger_id;")
    # Enum values are intentionally left in place (PostgreSQL cannot remove them safely).
