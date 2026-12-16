"""Store-level foundation: stores, assignments, access/review history, cashback ledger.

Revision ID: 0008_store_foundation
Revises: 0007_user_locations
Create Date: 2026-12-15

"""

from alembic import op

revision = "0008_store_foundation"
down_revision = "0007_user_locations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS stores (
    id UUID PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    description TEXT,
    location VARCHAR(140),
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_stores_status CHECK (status IN ('active', 'inactive', 'suspended'))
);
"""
    )
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS admin_store_assignments (
    admin_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    assigned_by UUID REFERENCES users(id) ON DELETE SET NULL,
    assigned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (admin_id, store_id)
);
"""
    )
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS store_access_history (
    id BIGSERIAL PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE CASCADE,
    accessed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
    )
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS receipt_review_history (
    id BIGSERIAL PRIMARY KEY,
    receipt_id UUID NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    reviewer_id UUID REFERENCES users(id) ON DELETE SET NULL,
    from_status VARCHAR(20) NOT NULL,
    to_status VARCHAR(20) NOT NULL,
    reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
    )
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS cashback_transactions (
    id UUID PRIMARY KEY,
    store_id UUID NOT NULL REFERENCES stores(id) ON DELETE RESTRICT,
    recipient_type VARCHAR(10) NOT NULL,
    recipient_id UUID NOT NULL,
    amount_cents BIGINT NOT NULL,
    direction VARCHAR(10) NOT NULL,
    reason VARCHAR(200) NOT NULL,
    idempotency_key VARCHAR(64) NOT NULL,
    source_transaction_id UUID REFERENCES cashback_transactions(id),
    performed_by UUID REFERENCES users(id) ON DELETE SET NULL,
    previous_balance_cents BIGINT NOT NULL,
    balance_cents BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_cashback_tx_recipient CHECK (recipient_type IN ('user', 'retailer')),
    CONSTRAINT chk_cashback_tx_direction CHECK (direction IN ('grant', 'revoke')),
    CONSTRAINT chk_cashback_tx_amount CHECK (amount_cents > 0),
    CONSTRAINT uq_cashback_tx_idempotency UNIQUE (idempotency_key)
);
"""
    )
    op.execute("ALTER TABLE receipts ADD COLUMN store_id UUID REFERENCES stores(id) ON DELETE SET NULL;")
    op.execute("ALTER TABLE wallet_ledger ADD COLUMN store_id UUID REFERENCES stores(id) ON DELETE SET NULL;")
    op.execute("ALTER TABLE audit_log ADD COLUMN store_id UUID REFERENCES stores(id) ON DELETE SET NULL;")
    op.execute("CREATE INDEX idx_receipts_store ON receipts (store_id, submitted_at DESC);")
    op.execute("CREATE INDEX idx_ledger_store ON wallet_ledger (store_id, created_at DESC);")
    op.execute("CREATE INDEX idx_audit_store ON audit_log (store_id, created_at DESC);")
    op.execute("CREATE INDEX idx_access_history_store_user ON store_access_history (store_id, user_id, accessed_at DESC);")
    op.execute("CREATE INDEX idx_review_history_receipt ON receipt_review_history (receipt_id, created_at);")
    op.execute("CREATE INDEX idx_cashback_tx_store ON cashback_transactions (store_id, created_at DESC);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_cashback_tx_store;")
    op.execute("DROP INDEX IF EXISTS idx_review_history_receipt;")
    op.execute("DROP INDEX IF EXISTS idx_access_history_store_user;")
    op.execute("DROP INDEX IF EXISTS idx_audit_store;")
    op.execute("DROP INDEX IF EXISTS idx_ledger_store;")
    op.execute("DROP INDEX IF EXISTS idx_receipts_store;")
    op.execute("ALTER TABLE audit_log DROP COLUMN IF EXISTS store_id;")
    op.execute("ALTER TABLE wallet_ledger DROP COLUMN IF EXISTS store_id;")
    op.execute("ALTER TABLE receipts DROP COLUMN IF EXISTS store_id;")
    op.execute("DROP TABLE IF EXISTS cashback_transactions;")
    op.execute("DROP TABLE IF EXISTS receipt_review_history;")
    op.execute("DROP TABLE IF EXISTS store_access_history;")
    op.execute("DROP TABLE IF EXISTS admin_store_assignments;")
    op.execute("DROP TABLE IF EXISTS stores;")
