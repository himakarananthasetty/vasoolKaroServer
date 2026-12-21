"""Receipt evidence image metadata and storage references.

Revision ID: 0014_receipt_images
Revises: 0013_admin_user_management
Create Date: 2026-12-20

"""

from alembic import op

revision = "0014_receipt_images"
down_revision = "0013_admin_user_management"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS receipt_images (
    id UUID PRIMARY KEY,
    receipt_id UUID NOT NULL UNIQUE REFERENCES receipts(id) ON DELETE CASCADE,
    storage_key VARCHAR(500) NOT NULL UNIQUE,
    original_filename VARCHAR(255),
    content_type VARCHAR(100) NOT NULL,
    size_bytes BIGINT NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    uploaded_by UUID NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_receipt_images_receipt UNIQUE (receipt_id),
    CONSTRAINT chk_receipt_image_size CHECK (size_bytes > 0)
);
"""
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_receipt_images_uploaded_by ON receipt_images (uploaded_by);")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_receipt_images_uploaded_by;")
    op.execute("DROP TABLE IF EXISTS receipt_images;")
