"""Add offer_activations table.

Revision ID: 0003_offer_activations
Revises: 0002_payout_idempotency
Create Date: 2026-12-02

Offer activation records intent only: no cashback, no ledger entry, no budget
change. One activation per (user_id, offer_id); not reversible.
"""

from alembic import op

revision = "0003_offer_activations"
down_revision = "0002_payout_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS offer_activations (
    id UUID PRIMARY KEY,
    user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    offer_id UUID NOT NULL REFERENCES offers(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_offer_activation_user_offer UNIQUE (user_id, offer_id)
);
"""
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_offer_activation_user_created ON offer_activations (user_id, created_at DESC);")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS offer_activations;")
