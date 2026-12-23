r"""Align submissions, tickets/chat and terms with the updated frontend contract.

Revision ID: 0020_contract_alignment
Revises: 0019_terms_conditions
Create Date: 2026-12-22
"""

from alembic import op

revision = "0020_contract_alignment"
down_revision = "0019_terms_conditions"
branch_labels = None
depends_on = None

STATEMENTS: tuple[str, ...] = (
    # Submissions: new receipt-shaped fields
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS merchant_name TEXT",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS purchase_date DATE",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS total_cents BIGINT",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS receipt_number VARCHAR(40)",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS card_last4 VARCHAR(4)",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS rejection_reason TEXT",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS fingerprint TEXT",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS cashback_cents BIGINT NOT NULL DEFAULT 0",
    "ALTER TABLE vasoolkaro_customer_submissions ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1",
    "UPDATE vasoolkaro_customer_submissions SET total_cents = amount_cents WHERE total_cents IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_submissions_fingerprint ON vasoolkaro_customer_submissions (fingerprint)",
    # Support requests: subject + creator
    "ALTER TABLE vasoolkaro_customer_support_requests ADD COLUMN IF NOT EXISTS subject TEXT",
    "UPDATE vasoolkaro_customer_support_requests SET subject = COALESCE(NULLIF(left(message, 200), ''), 'Support ticket') WHERE subject IS NULL",
    "ALTER TABLE vasoolkaro_customer_support_requests ALTER COLUMN subject SET NOT NULL",
    "ALTER TABLE vasoolkaro_customer_support_requests ADD COLUMN IF NOT EXISTS created_by UUID REFERENCES vasoolkaro_customer_app_user(id) ON DELETE SET NULL",
    "UPDATE vasoolkaro_customer_support_requests SET created_by = user_id WHERE created_by IS NULL",
    # Support messages -> bigserial id, support_request_id, new sender roles/body bounds
    "ALTER TABLE vasoolkaro_customer_support_messages DISABLE TRIGGER support_messages_append_only",
    "CREATE SEQUENCE IF NOT EXISTS vasoolkaro_customer_support_messages_id_seq",
    "ALTER TABLE vasoolkaro_customer_support_messages ADD COLUMN IF NOT EXISTS new_id BIGINT",
    "UPDATE vasoolkaro_customer_support_messages SET new_id = nextval('vasoolkaro_customer_support_messages_id_seq') WHERE new_id IS NULL",
    "ALTER TABLE vasoolkaro_customer_support_messages ALTER COLUMN new_id SET DEFAULT nextval('vasoolkaro_customer_support_messages_id_seq')",
    "ALTER TABLE vasoolkaro_customer_support_messages ALTER COLUMN new_id SET NOT NULL",
    "ALTER TABLE vasoolkaro_customer_support_messages DROP CONSTRAINT IF EXISTS vasoolkaro_customer_support_messages_pkey",
    "ALTER TABLE vasoolkaro_customer_support_messages DROP COLUMN IF EXISTS id",
    "ALTER TABLE vasoolkaro_customer_support_messages RENAME COLUMN new_id TO id",
    "ALTER TABLE vasoolkaro_customer_support_messages ADD PRIMARY KEY (id)",
    "ALTER SEQUENCE vasoolkaro_customer_support_messages_id_seq OWNED BY vasoolkaro_customer_support_messages.id",
    "ALTER TABLE vasoolkaro_customer_support_messages RENAME COLUMN ticket_id TO support_request_id",
    "DROP INDEX IF EXISTS idx_support_messages_ticket_created",
    "CREATE INDEX IF NOT EXISTS idx_support_messages_ticket ON vasoolkaro_customer_support_messages (support_request_id, id)",
    "ALTER TABLE vasoolkaro_customer_support_messages DROP CONSTRAINT IF EXISTS vasoolkaro_customer_support_messages_sender_role_check",
    "ALTER TABLE vasoolkaro_customer_support_messages DROP CONSTRAINT IF EXISTS vasoolkaro_customer_support_messages_body_check",
    "UPDATE vasoolkaro_customer_support_messages SET sender_role = CASE sender_role WHEN 'user' THEN 'customer' WHEN 'admin' THEN 'agent' ELSE sender_role END",
    "UPDATE vasoolkaro_customer_support_messages SET body = left(btrim(body), 2000)",
    "ALTER TABLE vasoolkaro_customer_support_messages ADD CONSTRAINT chk_support_messages_sender_role CHECK (sender_role IN ('customer', 'agent', 'reviewer', 'super_admin'))",
    "ALTER TABLE vasoolkaro_customer_support_messages ADD CONSTRAINT chk_support_messages_body CHECK (char_length(btrim(body)) BETWEEN 1 AND 2000)",
    "ALTER TABLE vasoolkaro_customer_support_messages ENABLE TRIGGER support_messages_append_only",
    # Terms values/constraints
    "ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS vasoolkaro_customer_terms_doc_type_check",
    "ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS vasoolkaro_customer_terms_audience_check",
    "ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS vasoolkaro_customer_terms_language_code_check",
    "UPDATE vasoolkaro_customer_terms SET doc_type = CASE doc_type WHEN 'terms_of_service' THEN 'terms' WHEN 'privacy_policy' THEN 'privacy' ELSE doc_type END",
    "UPDATE vasoolkaro_customer_terms SET audience = CASE audience WHEN 'user' THEN 'customer' WHEN 'admin' THEN 'all' ELSE audience END",
    "ALTER TABLE vasoolkaro_customer_terms ALTER COLUMN summary DROP NOT NULL",
    "ALTER TABLE vasoolkaro_customer_terms ALTER COLUMN change_note DROP NOT NULL",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_doc_type CHECK (doc_type IN ('terms', 'privacy'))",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_audience CHECK (audience IN ('customer', 'retailer', 'all'))",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_language CHECK (char_length(language_code) BETWEEN 2 AND 20)",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_title CHECK (char_length(btrim(title)) BETWEEN 1 AND 200)",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_summary CHECK (summary IS NULL OR char_length(summary) <= 1000)",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_content CHECK (char_length(content) BETWEEN 1 AND 200000)",
    "ALTER TABLE vasoolkaro_customer_terms ADD CONSTRAINT chk_terms_change_note CHECK (change_note IS NULL OR char_length(change_note) <= 1000)",
    # Terms acceptances -> bigserial id, nullable platform, updated bounds
    "CREATE SEQUENCE IF NOT EXISTS vasoolkaro_customer_terms_acceptances_id_seq",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ADD COLUMN IF NOT EXISTS new_id BIGINT",
    "UPDATE vasoolkaro_customer_terms_acceptances SET new_id = nextval('vasoolkaro_customer_terms_acceptances_id_seq') WHERE new_id IS NULL",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ALTER COLUMN new_id SET DEFAULT nextval('vasoolkaro_customer_terms_acceptances_id_seq')",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ALTER COLUMN new_id SET NOT NULL",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances DROP CONSTRAINT IF EXISTS vasoolkaro_customer_terms_acceptances_pkey",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances DROP COLUMN IF EXISTS id",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances RENAME COLUMN new_id TO id",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ADD PRIMARY KEY (id)",
    "ALTER SEQUENCE vasoolkaro_customer_terms_acceptances_id_seq OWNED BY vasoolkaro_customer_terms_acceptances.id",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances DROP CONSTRAINT IF EXISTS vasoolkaro_customer_terms_acceptances_platform_check",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ALTER COLUMN platform DROP NOT NULL",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ADD CONSTRAINT chk_terms_acceptance_platform CHECK (platform IS NULL OR char_length(platform) <= 20)",
    "UPDATE vasoolkaro_customer_terms_acceptances SET user_agent = left(user_agent, 300) WHERE char_length(user_agent) > 300",
    "ALTER TABLE vasoolkaro_customer_terms_acceptances ADD CONSTRAINT chk_terms_acceptance_user_agent CHECK (user_agent IS NULL OR char_length(user_agent) <= 300)",
    "SELECT count(*) FROM audit_central.sync_all()",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("ALTER TABLE vasoolkaro_customer_terms_acceptances DROP CONSTRAINT IF EXISTS chk_terms_acceptance_platform")
    op.execute("ALTER TABLE vasoolkaro_customer_terms_acceptances DROP CONSTRAINT IF EXISTS chk_terms_acceptance_user_agent")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_doc_type")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_audience")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_language")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_title")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_summary")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_content")
    op.execute("ALTER TABLE vasoolkaro_customer_terms DROP CONSTRAINT IF EXISTS chk_terms_change_note")
    op.execute("ALTER TABLE vasoolkaro_customer_support_messages DROP CONSTRAINT IF EXISTS chk_support_messages_sender_role")
    op.execute("ALTER TABLE vasoolkaro_customer_support_messages DROP CONSTRAINT IF EXISTS chk_support_messages_body")
    op.execute("ALTER TABLE vasoolkaro_customer_support_messages RENAME COLUMN support_request_id TO ticket_id")
    op.execute("ALTER TABLE vasoolkaro_customer_support_requests DROP COLUMN IF EXISTS created_by")
    op.execute("ALTER TABLE vasoolkaro_customer_support_requests DROP COLUMN IF EXISTS subject")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS merchant_name")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS purchase_date")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS total_cents")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS receipt_number")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS card_last4")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS rejection_reason")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS fingerprint")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS cashback_cents")
    op.execute("ALTER TABLE vasoolkaro_customer_submissions DROP COLUMN IF EXISTS version")
