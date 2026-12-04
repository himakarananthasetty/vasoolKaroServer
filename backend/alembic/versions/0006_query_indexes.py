"""Add indexes for admin list ordering + filters and audit ordering.

Revision ID: 0006_query_indexes
Revises: 0005_rate_limit_prune_index
Create Date: 2026-12-04
"""
from alembic import op

revision = "0006_query_indexes"
down_revision = "0005_rate_limit_prune_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX IF NOT EXISTS idx_users_created_at ON users (created_at DESC);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_users_account_deleted ON users (account_type, deleted_at);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_audit_created_at ON audit_log (created_at DESC);")
    op.execute("CREATE INDEX IF NOT EXISTS idx_receipts_status_submitted ON receipts (status, submitted_at DESC);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_users_created_at;")
    op.execute("DROP INDEX IF EXISTS idx_users_account_deleted;")
    op.execute("DROP INDEX IF EXISTS idx_audit_created_at;")
    op.execute("DROP INDEX IF EXISTS idx_receipts_status_submitted;")
