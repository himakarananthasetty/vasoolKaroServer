"""Admin user management: must-change flag, admin suspension flag, platform cashback.

Revision ID: 0013_admin_user_management
Revises: 0012_store_status_contract
Create Date: 2026-12-17

"""

from alembic import op

revision = "0013_admin_user_management"
down_revision = "0012_store_status_contract"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Enum values must be committed before they can be referenced in a CHECK constraint.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE ledger_entry_type ADD VALUE IF NOT EXISTS 'ADMIN_GRANT';")
        op.execute("ALTER TYPE ledger_entry_type ADD VALUE IF NOT EXISTS 'ADMIN_REVOKE';")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS must_change_password BOOLEAN NOT NULL DEFAULT false;")
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS access_suspended_by_admin BOOLEAN NOT NULL DEFAULT false;")
    op.execute("ALTER TABLE wallet_ledger DROP CONSTRAINT IF EXISTS chk_ledger_sign_rules;")
    op.execute(
        """\
ALTER TABLE wallet_ledger ADD CONSTRAINT chk_ledger_sign_rules CHECK (
    (entry_type IN ('REVERSAL', 'STORE_REVOKE', 'ADMIN_REVOKE') AND amount_cents < 0 AND reversal_of IS NOT NULL)
    OR (entry_type NOT IN ('REVERSAL', 'STORE_REVOKE', 'ADMIN_REVOKE') AND amount_cents > 0 AND reversal_of IS NULL)
);
"""
    )
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS admin_cashback_transactions (
    id UUID PRIMARY KEY,
    recipient_id UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    amount_cents BIGINT NOT NULL,
    direction VARCHAR(10) NOT NULL,
    reason VARCHAR(200) NOT NULL,
    idempotency_key VARCHAR(64) NOT NULL,
    source_transaction_id UUID REFERENCES admin_cashback_transactions(id),
    ledger_id UUID,
    performed_by UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    previous_balance_cents BIGINT NOT NULL,
    balance_cents BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_admin_cashback_tx_direction CHECK (direction IN ('grant', 'revoke')),
    CONSTRAINT chk_admin_cashback_tx_amount CHECK (amount_cents > 0),
    CONSTRAINT uq_admin_cashback_tx_actor_key UNIQUE (performed_by, idempotency_key)
);
"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_cashback_tx_recipient "
        "ON admin_cashback_transactions (recipient_id, created_at);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_admin_cashback_tx_actor "
        "ON admin_cashback_transactions (performed_by, created_at);"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_audit_entity ON audit_log (entity_type, entity_id);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_audit_entity;")
    op.execute("DROP INDEX IF EXISTS idx_admin_cashback_tx_actor;")
    op.execute("DROP INDEX IF EXISTS idx_admin_cashback_tx_recipient;")
    op.execute("DROP TABLE IF EXISTS admin_cashback_transactions;")
    op.execute("ALTER TABLE wallet_ledger DROP CONSTRAINT IF EXISTS chk_ledger_sign_rules;")
    # Keep historical negative rows compatible with the pre-0013 sign constraint.
    op.execute("ALTER TABLE wallet_ledger DISABLE TRIGGER wallet_ledger_immutable;")
    op.execute(
        "UPDATE wallet_ledger SET entry_type = 'STORE_REVOKE' "
        "WHERE entry_type = 'ADMIN_REVOKE' AND amount_cents < 0 AND reversal_of IS NOT NULL;"
    )
    op.execute("ALTER TABLE wallet_ledger ENABLE TRIGGER wallet_ledger_immutable;")
    op.execute(
        """\
ALTER TABLE wallet_ledger ADD CONSTRAINT chk_ledger_sign_rules CHECK (
    (entry_type IN ('REVERSAL', 'STORE_REVOKE') AND amount_cents < 0 AND reversal_of IS NOT NULL)
    OR (entry_type NOT IN ('REVERSAL', 'STORE_REVOKE') AND amount_cents > 0 AND reversal_of IS NULL)
);
"""
    )
    # Enum values are intentionally left in place (PostgreSQL cannot remove them safely).
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS access_suspended_by_admin;")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS must_change_password;")
