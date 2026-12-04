"""Add occurred_at index on rate_limit_events for retention sweeps.

Revision ID: 0005_rate_limit_prune_index
Revises: 0004_system_settings
Create Date: 2026-12-03
"""
from alembic import op

revision = "0005_rate_limit_prune_index"
down_revision = "0004_system_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS idx_rle_occurred_at ON rate_limit_events (occurred_at);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_rle_occurred_at;")
