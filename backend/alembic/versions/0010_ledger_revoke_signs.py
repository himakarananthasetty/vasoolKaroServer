"""Allow signed STORE_REVOKE rows in the wallet ledger sign rule.

Revision ID: 0010_ledger_revoke_signs
Revises: 0009_store_cashback_types
Create Date: 2026-12-15

"""

from alembic import op

revision = "0010_ledger_revoke_signs"
down_revision = "0009_store_cashback_types"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE wallet_ledger DROP CONSTRAINT IF EXISTS chk_ledger_sign_rules;")
    op.execute(
        """\
ALTER TABLE wallet_ledger ADD CONSTRAINT chk_ledger_sign_rules CHECK (
    (entry_type IN ('REVERSAL', 'STORE_REVOKE') AND amount_cents < 0 AND reversal_of IS NOT NULL)
    OR (entry_type NOT IN ('REVERSAL', 'STORE_REVOKE') AND amount_cents > 0 AND reversal_of IS NULL)
);
"""
    )


def downgrade() -> None:
    op.execute("ALTER TABLE wallet_ledger DROP CONSTRAINT IF EXISTS chk_ledger_sign_rules;")
    op.execute(
        """\
ALTER TABLE wallet_ledger ADD CONSTRAINT chk_ledger_sign_rules CHECK (
    (entry_type = 'REVERSAL' AND amount_cents < 0 AND reversal_of IS NOT NULL)
    OR (entry_type <> 'REVERSAL' AND amount_cents > 0 AND reversal_of IS NULL)
);
"""
    )
