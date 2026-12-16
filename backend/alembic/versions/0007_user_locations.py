"""Add user_locations (latest saved device position, one row per user).

Revision ID: 0007_user_locations
Revises: 0006_query_indexes
Create Date: 2026-12-15
"""
from alembic import op

revision = "0007_user_locations"
down_revision = "0006_query_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """\
CREATE TABLE IF NOT EXISTS user_locations (
    user_id UUID PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    latitude NUMERIC(9, 6) NOT NULL,
    longitude NUMERIC(9, 6) NOT NULL,
    accuracy_meters DOUBLE PRECISION,
    recorded_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_user_location_latitude CHECK (latitude BETWEEN -90 AND 90),
    CONSTRAINT chk_user_location_longitude CHECK (longitude BETWEEN -180 AND 180)
);
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS user_locations;")
