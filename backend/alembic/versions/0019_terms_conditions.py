r"""Terms & Conditions versions and acceptances.

Revision ID: 0019_terms_conditions
Revises: 0018_offers_submissions_tickets
Create Date: 2026-12-22
"""

from alembic import op

revision = "0019_terms_conditions"
down_revision = "0018_offers_submissions_tickets"
branch_labels = None
depends_on = None

STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS vasoolkaro_customer_terms (
      id UUID PRIMARY KEY,
      doc_type TEXT NOT NULL CHECK (doc_type IN ('terms_of_service', 'privacy_policy')),
      audience TEXT NOT NULL CHECK (audience IN ('admin', 'user', 'retailer')),
      language_code TEXT NOT NULL CHECK (language_code IN ('en', 'hi')),
      version_no INTEGER NOT NULL CHECK (version_no >= 1),
      title TEXT NOT NULL,
      summary TEXT NOT NULL,
      content TEXT NOT NULL,
      change_note TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'archived')),
      requires_accept BOOLEAN NOT NULL DEFAULT true,
      effective_at TIMESTAMPTZ,
      created_by UUID NOT NULL REFERENCES vasoolkaro_customer_app_user(id) ON DELETE RESTRICT,
      created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      updated_by UUID REFERENCES vasoolkaro_customer_app_user(id) ON DELETE SET NULL,
      updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      published_by UUID REFERENCES vasoolkaro_customer_app_user(id) ON DELETE SET NULL,
      published_at TIMESTAMPTZ,
      CONSTRAINT uq_terms_key_version UNIQUE (doc_type, audience, language_code, version_no)
    )""",
    """CREATE INDEX IF NOT EXISTS idx_terms_current_lookup
       ON vasoolkaro_customer_terms (doc_type, audience, language_code, status, effective_at)""",
    """CREATE TABLE IF NOT EXISTS vasoolkaro_customer_terms_acceptances (
      id UUID PRIMARY KEY,
      terms_id UUID NOT NULL REFERENCES vasoolkaro_customer_terms(id) ON DELETE CASCADE,
      user_id UUID NOT NULL REFERENCES vasoolkaro_customer_app_user(id) ON DELETE CASCADE,
      accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
      platform TEXT NOT NULL CHECK (platform IN ('web', 'mobile')),
      ip_address INET,
      user_agent TEXT,
      CONSTRAINT uq_terms_acceptance_user UNIQUE (terms_id, user_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_terms_acceptances_user ON vasoolkaro_customer_terms_acceptances (user_id, accepted_at)",
    "SELECT count(*) FROM audit_central.sync_all()",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS vasoolkaro_customer_terms_acceptances")
    op.execute("DROP TABLE IF EXISTS vasoolkaro_customer_terms")
