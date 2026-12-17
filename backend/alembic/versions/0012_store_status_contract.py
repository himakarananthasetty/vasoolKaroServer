"""Align stores.status with the Stores API contract (active | pending | suspended).

Revision ID: 0012_store_status_contract
Revises: 0011_retailer_store_link
Create Date: 2026-12-16

"""

from alembic import op

revision = "0012_store_status_contract"
down_revision = "0011_retailer_store_link"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE stores DROP CONSTRAINT IF EXISTS chk_stores_status;")
    op.execute("UPDATE stores SET status = 'pending' WHERE status = 'inactive';")
    op.execute(
        "ALTER TABLE stores ADD CONSTRAINT chk_stores_status "
        "CHECK (status IN ('active', 'pending', 'suspended'));"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE stores DROP CONSTRAINT IF EXISTS chk_stores_status;")
    op.execute("UPDATE stores SET status = 'inactive' WHERE status = 'pending';")
    op.execute(
        "ALTER TABLE stores ADD CONSTRAINT chk_stores_status "
        "CHECK (status IN ('active', 'inactive', 'suspended'));"
    )
