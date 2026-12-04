"""Add system_settings table (admin-backend-handoff §14).

Revision ID: 0004_system_settings
Revises: 0003_offer_activations
Create Date: 2026-12-03

Server-controlled boolean feature toggles. Not exposed for generic browser
insert/update; mutations go through the super-admin settings endpoint which
writes audit_log. Seeds the documented manual-review switch.
"""

from alembic import op

revision = "0004_system_settings"
down_revision = "0003_offer_activations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS system_settings (
    key VARCHAR(120) PRIMARY KEY,
    label VARCHAR(120) NOT NULL DEFAULT '',
    description VARCHAR(500) NOT NULL DEFAULT '',
    enabled BOOLEAN NOT NULL DEFAULT true,
    value_type VARCHAR(20) NOT NULL DEFAULT 'boolean',
    updated_by UUID NULL REFERENCES users(id) ON DELETE SET NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""
    )
    op.execute(
        """\
INSERT INTO system_settings (key, label, description, enabled, value_type)
VALUES
    ('receipts.manual_review', 'Manual receipt review', 'Route selected receipts to the review queue', true, 'boolean')
ON CONFLICT (key) DO NOTHING;
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS system_settings;")
