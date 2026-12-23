r"""Offers CRUD versioning, submissions/review, and tickets/chat.

Revision ID: 0018_offers_submissions_tickets
Revises: 0017_audit_hardening
Create Date: 2026-12-22
"""

from alembic import op

revision = "0018_offers_submissions_tickets"
down_revision = "0017_audit_hardening"
branch_labels = None
depends_on = None

STATEMENTS: tuple[str, ...] = (
    "ALTER TYPE user_role ADD VALUE IF NOT EXISTS 'reviewer'",
    "ALTER TABLE vasoolkaro_customer_offers ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE vasoolkaro_customer_offers ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMPTZ",
    """ALTER TABLE vasoolkaro_customer_offers ADD COLUMN IF NOT EXISTS store_id UUID
       REFERENCES vasoolkaro_customer_tenant(id) ON DELETE SET NULL""",
    """UPDATE vasoolkaro_customer_offers o
          SET store_id = u.store_id
         FROM vasoolkaro_customer_app_user u
        WHERE o.owner_id = u.id AND o.store_id IS NULL""",
    "CREATE INDEX IF NOT EXISTS idx_offers_store_id ON vasoolkaro_customer_offers (store_id)",
    "CREATE INDEX IF NOT EXISTS idx_offers_deleted_at ON vasoolkaro_customer_offers (deleted_at)",
    """CREATE TABLE IF NOT EXISTS vasoolkaro_customer_submissions (
      id UUID PRIMARY KEY,
      user_id UUID NOT NULL REFERENCES vasoolkaro_customer_app_user(id) ON DELETE CASCADE,
      offer_id UUID NOT NULL REFERENCES vasoolkaro_customer_offers(id) ON DELETE RESTRICT,
      store_id UUID REFERENCES vasoolkaro_customer_tenant(id) ON DELETE SET NULL,
      amount_cents BIGINT NOT NULL CHECK (amount_cents > 0),
      status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'in_review', 'approved', 'rejected', 'cancelled')),
      reason TEXT,
      metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
      idempotency_key VARCHAR(128) NOT NULL,
      image_storage_key VARCHAR(500),
      image_original_filename VARCHAR(255),
      image_content_type VARCHAR(100),
      image_size_bytes BIGINT,
      image_sha256 VARCHAR(64),
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      reviewed_by UUID REFERENCES vasoolkaro_customer_app_user(id) ON DELETE SET NULL,
      reviewed_at TIMESTAMPTZ,
      CONSTRAINT uq_submissions_user_idempotency UNIQUE (user_id, idempotency_key)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_submissions_user_created ON vasoolkaro_customer_submissions (user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_submissions_status_created ON vasoolkaro_customer_submissions (status, created_at)", 
    "CREATE INDEX IF NOT EXISTS idx_submissions_store_status ON vasoolkaro_customer_submissions (store_id, status)", 
    "ALTER TABLE vasoolkaro_customer_support_requests ADD COLUMN IF NOT EXISTS submission_id UUID REFERENCES vasoolkaro_customer_submissions(id) ON DELETE CASCADE",
    "ALTER TABLE vasoolkaro_customer_support_requests ADD COLUMN IF NOT EXISTS assigned_to UUID REFERENCES vasoolkaro_customer_app_user(id) ON DELETE SET NULL",
    "ALTER TABLE vasoolkaro_customer_support_requests ADD COLUMN IF NOT EXISTS store_id UUID REFERENCES vasoolkaro_customer_tenant(id) ON DELETE SET NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_support_requests_submission_id ON vasoolkaro_customer_support_requests (submission_id) WHERE submission_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_support_requests_assigned_to ON vasoolkaro_customer_support_requests (assigned_to, status)",
    "CREATE INDEX IF NOT EXISTS idx_support_requests_store_status ON vasoolkaro_customer_support_requests (store_id, status, created_at DESC)",
    "ALTER TYPE support_status ADD VALUE IF NOT EXISTS 'IN_PROGRESS'",
    "ALTER TYPE support_status ADD VALUE IF NOT EXISTS 'RESOLVED'",
    """CREATE TABLE IF NOT EXISTS vasoolkaro_customer_support_messages (
      id UUID PRIMARY KEY,
      ticket_id UUID NOT NULL REFERENCES vasoolkaro_customer_support_requests(id) ON DELETE CASCADE,
      sender_id UUID NOT NULL REFERENCES vasoolkaro_customer_app_user(id) ON DELETE CASCADE,
      sender_role TEXT NOT NULL CHECK (sender_role IN ('user', 'admin', 'super_admin')),
      body TEXT NOT NULL CHECK (char_length(body) BETWEEN 1 AND 4000),
      created_at TIMESTAMPTZ NOT NULL DEFAULT now()
    )""",
    "CREATE INDEX IF NOT EXISTS idx_support_messages_ticket_created ON vasoolkaro_customer_support_messages (ticket_id, created_at, id)",
    """CREATE OR REPLACE FUNCTION public.vasoolkaro_customer_support_messages_append_only() RETURNS trigger
    LANGUAGE plpgsql AS $fn$
    BEGIN
      RAISE EXCEPTION 'vasoolkaro_customer_support_messages is append-only';
    END
    $fn$""",
    "DROP TRIGGER IF EXISTS support_messages_append_only ON vasoolkaro_customer_support_messages",
    """CREATE TRIGGER support_messages_append_only
      BEFORE UPDATE OR DELETE ON vasoolkaro_customer_support_messages
      FOR EACH ROW EXECUTE FUNCTION public.vasoolkaro_customer_support_messages_append_only()""",
    "SELECT count(*) FROM audit_central.sync_all()",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS support_messages_append_only ON vasoolkaro_customer_support_messages")
    op.execute("DROP FUNCTION IF EXISTS public.vasoolkaro_customer_support_messages_append_only()")
    op.execute("DROP TABLE IF EXISTS vasoolkaro_customer_support_messages")
    op.execute("DROP INDEX IF EXISTS uq_support_requests_submission_id")
    op.execute("DROP INDEX IF EXISTS idx_support_requests_assigned_to")
    op.execute("DROP INDEX IF EXISTS idx_support_requests_store_status")
    op.execute("ALTER TABLE vasoolkaro_customer_support_requests DROP COLUMN IF EXISTS store_id")
    op.execute("ALTER TABLE vasoolkaro_customer_support_requests DROP COLUMN IF EXISTS assigned_to")
    op.execute("ALTER TABLE vasoolkaro_customer_support_requests DROP COLUMN IF EXISTS submission_id")
    op.execute("DROP TABLE IF EXISTS vasoolkaro_customer_submissions")
    op.execute("DROP INDEX IF EXISTS idx_offers_store_id")
    op.execute("DROP INDEX IF EXISTS idx_offers_deleted_at")
    op.execute("ALTER TABLE vasoolkaro_customer_offers DROP COLUMN IF EXISTS store_id")
    op.execute("ALTER TABLE vasoolkaro_customer_offers DROP COLUMN IF EXISTS deleted_at")
    op.execute("ALTER TABLE vasoolkaro_customer_offers DROP COLUMN IF EXISTS version")
