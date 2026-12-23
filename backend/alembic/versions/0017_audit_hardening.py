r"""Audit hardening: secret masking, partition alerts, retention, role separation.

Revision ID: 0017_audit_hardening
Revises: 0016_audit_trail
Create Date: 2026-12-22

Adds:
- masked_columns config + mask_row helper + BEFORE INSERT masking trigger on
  the central audit log; existing audit/meta payloads are scrubbed.
- default-partition alert table/trigger and forward monthly partitions.
- SECURITY DEFINER prune_audit() for retention maintenance.
- Role separation so the application role has read/execute rights on
  audit_central but cannot INSERT/UPDATE/DELETE/TRUNCATE audit tables (when
  run with a role-admin/superuser role; triggers enforce append-only in all
  environments).
"""

from alembic import op

revision = "0017_audit_hardening"
down_revision = "0016_audit_trail"
branch_labels = None
depends_on = None

AUDIT_LOG = "audit_central.vasoolkaro_customer_audit_log"

STATEMENTS: tuple[str, ...] = (
    # ------------------------------------------------ masking configuration
    """\
CREATE TABLE IF NOT EXISTS audit_central.vasoolkaro_customer_audit_masked_columns (
  schema_name text NOT NULL,
  table_name  text NOT NULL,
  column_name text NOT NULL,
  reason      text NOT NULL,
  mask_value  text NOT NULL DEFAULT '[REDACTED]',
  PRIMARY KEY (schema_name, table_name, column_name)
)""",
    """\
INSERT INTO audit_central.vasoolkaro_customer_audit_masked_columns
  (schema_name, table_name, column_name, reason)
VALUES
  ('public', 'vasoolkaro_customer_app_user', 'password_hash', 'Password hash: never persist in audit log'),
  ('public', 'vasoolkaro_customer_password_reset_tokens', 'token_hash', 'Password reset token hash'),
  ('public', 'vasoolkaro_customer_sessions', 'token_hash', 'Session refresh token hash'),
  ('public', 'vasoolkaro_customer_push_subscriptions', 'endpoint', 'Push endpoint capability URL'),
  ('public', 'vasoolkaro_customer_push_subscriptions', 'p256dh', 'Push subscription encryption key'),
  ('public', 'vasoolkaro_customer_push_subscriptions', 'auth_key', 'Push subscription auth secret'),
  ('public', 'vasoolkaro_customer_payouts', 'upi_id', 'Payout UPI/bank detail')
ON CONFLICT (schema_name, table_name, column_name) DO UPDATE
  SET reason = EXCLUDED.reason, mask_value = EXCLUDED.mask_value""",
    """\
CREATE OR REPLACE FUNCTION audit_central.mask_row(p_row jsonb, p_schema text, p_table text) RETURNS jsonb
LANGUAGE sql STABLE AS $$
  SELECT CASE
    WHEN p_row IS NULL OR jsonb_typeof(p_row) <> 'object' THEN p_row
    ELSE coalesce(
      (SELECT jsonb_object_agg(e.key,
         CASE WHEN mc.column_name IS NOT NULL THEN to_jsonb(mc.mask_value) ELSE e.value END)
         FROM jsonb_each(p_row) AS e(key, value)
         LEFT JOIN audit_central.vasoolkaro_customer_audit_masked_columns mc
           ON mc.schema_name = p_schema AND mc.table_name = p_table AND mc.column_name = e.key),
      p_row)
  END
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.mask_audit_log_row() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  NEW.old_values := audit_central.mask_row(NEW.old_values, NEW.schema_name, NEW.table_name);
  NEW.new_values := audit_central.mask_row(NEW.new_values, NEW.schema_name, NEW.table_name);
  RETURN NEW;
END
$fn$""",
    f"DROP TRIGGER IF EXISTS mask_audit_log_row ON {AUDIT_LOG}",
    f"""CREATE TRIGGER mask_audit_log_row BEFORE INSERT ON {AUDIT_LOG}
  FOR EACH ROW EXECUTE FUNCTION audit_central.mask_audit_log_row()""",
    # Maintenance mode must let UPDATE return NEW (OLD would cancel the scrub),
    # DELETE return OLD, and statement-level TRUNCATE return NULL.
    """\
CREATE OR REPLACE FUNCTION audit_central.read_only() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
  IF coalesce(current_setting('audit.maintenance', true), '') <> 'on' THEN
    RAISE EXCEPTION '% is append-only', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME;
  END IF;
  IF TG_LEVEL = 'ROW' AND TG_OP = 'UPDATE' THEN
    RETURN NEW;
  END IF;
  RETURN CASE WHEN TG_LEVEL = 'ROW' THEN OLD ELSE NULL END;
END
$fn$""",
    # Maintenance guard in meta capture (retention deletes must not recurse).
    """\
CREATE OR REPLACE FUNCTION audit_central.capture_meta() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  v_old     jsonb;
  v_new     jsonb;
  v_row     jsonb;
  v_ov      jsonb;
  v_nv      jsonb;
  v_changed text[];
  v_key     jsonb := '{}'::jsonb;
  v_pk      text[];
  v_root    oid;
  v_table   text;
BEGIN
  IF coalesce(current_setting('audit.maintenance', true), '') = 'on' THEN
    RETURN NULL;
  END IF;
  IF TG_TABLE_NAME = 'vasoolkaro_customer_audit_meta_log' AND pg_trigger_depth() > 1 THEN
    RETURN NULL;
  END IF;

  v_root := pg_partition_root(TG_RELID);
  SELECT c.relname INTO v_table FROM pg_class c WHERE c.oid = v_root;
  IF v_table IS NULL THEN v_table := TG_TABLE_NAME; END IF;

  IF TG_OP <> 'INSERT' THEN v_old := to_jsonb(OLD); END IF;
  IF TG_OP <> 'DELETE' THEN v_new := to_jsonb(NEW); END IF;
  v_row := coalesce(v_new, v_old);

  IF TG_OP = 'UPDATE' THEN
    SELECT array_agg(n.key ORDER BY n.key), jsonb_object_agg(n.key, o.value), jsonb_object_agg(n.key, n.value)
      INTO v_changed, v_ov, v_nv
      FROM jsonb_each(v_new) n
      JOIN jsonb_each(v_old) o USING (key)
     WHERE n.value::text IS DISTINCT FROM o.value::text;
    IF v_changed IS NULL THEN RETURN NULL; END IF;
  ELSIF TG_OP = 'INSERT' THEN
    v_nv := v_new;
  ELSE
    v_ov := v_old;
  END IF;

  v_pk := audit_central.pk_columns(v_root);
  IF coalesce(cardinality(v_pk), 0) > 0 THEN
    FOR i IN 1 .. cardinality(v_pk) LOOP
      v_key := v_key || jsonb_build_object(v_pk[i], v_row -> v_pk[i]);
    END LOOP;
  END IF;

  INSERT INTO audit_central.vasoolkaro_customer_audit_meta_log
    (audit_schema, audit_table, action, row_key, old_values, new_values,
     changed_columns, changed_by)
  VALUES
    (TG_TABLE_SCHEMA, v_table, lower(TG_OP),
     CASE WHEN v_key <> '{}'::jsonb THEN v_key END,
     v_ov, v_nv, v_changed,
     coalesce(audit_central.to_uuid(nullif(current_setting('app.user_id', true), '')),
              audit_central.to_uuid(v_row ->> 'changed_by')));
  RETURN NULL;
END
$fn$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.capture_meta_truncate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  v_n     bigint;
  v_root  oid;
  v_table text;
BEGIN
  IF coalesce(current_setting('audit.maintenance', true), '') = 'on' THEN
    RETURN NULL;
  END IF;
  IF TG_TABLE_NAME = 'vasoolkaro_customer_audit_meta_log' AND pg_trigger_depth() > 1 THEN
    RETURN NULL;
  END IF;
  v_root := pg_partition_root(TG_RELID);
  SELECT c.relname INTO v_table FROM pg_class c WHERE c.oid = v_root;
  IF v_table IS NULL THEN v_table := TG_TABLE_NAME; END IF;
  EXECUTE format('SELECT count(*) FROM ONLY %I.%I', TG_TABLE_SCHEMA, TG_TABLE_NAME) INTO v_n;
  INSERT INTO audit_central.vasoolkaro_customer_audit_meta_log
    (audit_schema, audit_table, action, old_values, changed_by)
  VALUES
    (TG_TABLE_SCHEMA, v_table, 'truncate',
     jsonb_build_object('rows_removed', v_n),
     audit_central.to_uuid(nullif(current_setting('app.user_id', true), '')));
  RETURN NULL;
END
$fn$""",
    # Scrub existing audit / meta payloads (migration may already hold secrets).
    """\
CREATE OR REPLACE FUNCTION audit_central.scrub_audit_row(p_row jsonb, p_depth int DEFAULT 3) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $fn$
DECLARE
  v      jsonb := p_row;
  v_s    text;
  v_t    text;
  v_old  jsonb;
  v_new  jsonb;
BEGIN
  IF v IS NULL OR jsonb_typeof(v) <> 'object' OR p_depth <= 0 THEN
    RETURN v;
  END IF;
  IF v ? 'schema_name' AND v ? 'table_name' THEN
    v_s := v ->> 'schema_name';
    v_t := v ->> 'table_name';
    IF v ? 'old_values' AND v -> 'old_values' IS NOT NULL AND v -> 'old_values' <> 'null'::jsonb THEN
      v := jsonb_set(v, '{old_values}', coalesce(audit_central.mask_row(v -> 'old_values', v_s, v_t), v -> 'old_values'), false);
    END IF;
    IF v ? 'new_values' AND v -> 'new_values' IS NOT NULL AND v -> 'new_values' <> 'null'::jsonb THEN
      v := jsonb_set(v, '{new_values}', coalesce(audit_central.mask_row(v -> 'new_values', v_s, v_t), v -> 'new_values'), false);
    END IF;
  END IF;
  IF v ? 'audit_schema' AND v ? 'audit_table' THEN
    v_s := v ->> 'audit_schema';
    v_t := v ->> 'audit_table';
    IF v ? 'old_values' AND v -> 'old_values' IS NOT NULL AND v -> 'old_values' <> 'null'::jsonb THEN
      v_old := coalesce(audit_central.mask_row(v -> 'old_values', v_s, v_t), v -> 'old_values');
      v := jsonb_set(v, '{old_values}', audit_central.scrub_audit_row(v_old, p_depth - 1), false);
    END IF;
    IF v ? 'new_values' AND v -> 'new_values' IS NOT NULL AND v -> 'new_values' <> 'null'::jsonb THEN
      v_new := coalesce(audit_central.mask_row(v -> 'new_values', v_s, v_t), v -> 'new_values');
      v := jsonb_set(v, '{new_values}', audit_central.scrub_audit_row(v_new, p_depth - 1), false);
    END IF;
  END IF;
  RETURN v;
END
$fn$""",
    "SELECT set_config('audit.maintenance', 'on', true)",
    f"""UPDATE {AUDIT_LOG}
   SET old_values = audit_central.mask_row(old_values, schema_name, table_name),
       new_values = audit_central.mask_row(new_values, schema_name, table_name)
 WHERE old_values IS NOT NULL OR new_values IS NOT NULL""",
    """UPDATE audit_central.vasoolkaro_customer_audit_meta_log
   SET old_values = audit_central.scrub_audit_row(old_values, 3),
       new_values = audit_central.scrub_audit_row(new_values, 3)
 WHERE old_values IS NOT NULL OR new_values IS NOT NULL""",
    "SELECT set_config('audit.maintenance', 'off', true)",
    "DROP FUNCTION IF EXISTS audit_central.scrub_audit_row(jsonb, int)",
    # --------------------------------------------- default partition alerts
    """\
CREATE TABLE IF NOT EXISTS audit_central.vasoolkaro_customer_audit_alerts (
  id          bigserial PRIMARY KEY,
  alerted_at  timestamptz NOT NULL DEFAULT now(),
  alert_type  text NOT NULL DEFAULT 'default_partition_row',
  source_schema text,
  source_table  text,
  action      text,
  record_key  jsonb,
  modified_on timestamptz,
  detail      jsonb NOT NULL DEFAULT '{}'::jsonb
)""",
    "CREATE INDEX IF NOT EXISTS audit_alert_type_time_idx ON audit_central.vasoolkaro_customer_audit_alerts (alert_type, alerted_at DESC)",
    """\
CREATE OR REPLACE FUNCTION audit_central.alert_default_partition() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
BEGIN
  INSERT INTO audit_central.vasoolkaro_customer_audit_alerts
    (alert_type, source_schema, source_table, action, record_key, modified_on, detail)
  VALUES
    ('default_partition_row', NEW.schema_name, NEW.table_name, NEW.action,
     NEW.record_key, NEW.modified_on,
     jsonb_build_object('partition', TG_TABLE_NAME, 'audit_log_id', NEW.id));
  RETURN NULL;
END
$fn$""",
    "DROP TRIGGER IF EXISTS zz_audit_default_partition_alert ON audit_central.vasoolkaro_customer_audit_log_default",
    """CREATE TRIGGER zz_audit_default_partition_alert
  AFTER INSERT ON audit_central.vasoolkaro_customer_audit_log_default
  FOR EACH ROW EXECUTE FUNCTION audit_central.alert_default_partition()""",
    # -------------------------------------------------- retention maintenance
    """\
CREATE OR REPLACE FUNCTION audit_central.prune_audit(
  p_audit_retention_days int DEFAULT 365,
  p_meta_retention_days int DEFAULT 365,
  p_alert_retention_days int DEFAULT 365
) RETURNS TABLE(audit_log_deleted bigint, meta_log_deleted bigint, alerts_deleted bigint)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  v_audit  bigint := 0;
  v_meta   bigint := 0;
  v_alerts bigint := 0;
BEGIN
  IF p_audit_retention_days < 1 OR p_meta_retention_days < 1 OR p_alert_retention_days < 1 THEN
    RAISE EXCEPTION 'retention days must be >= 1';
  END IF;
  PERFORM set_config('audit.maintenance', 'on', true);
  DELETE FROM audit_central.vasoolkaro_customer_audit_log
   WHERE modified_on < now() - make_interval(days => p_audit_retention_days);
  GET DIAGNOSTICS v_audit = ROW_COUNT;
  DELETE FROM audit_central.vasoolkaro_customer_audit_meta_log
   WHERE modified_on < now() - make_interval(days => p_meta_retention_days);
  GET DIAGNOSTICS v_meta = ROW_COUNT;
  DELETE FROM audit_central.vasoolkaro_customer_audit_alerts
   WHERE alerted_at < now() - make_interval(days => p_alert_retention_days);
  GET DIAGNOSTICS v_alerts = ROW_COUNT;
  PERFORM set_config('audit.maintenance', 'off', true);
  RETURN QUERY SELECT v_audit, v_meta, v_alerts;
EXCEPTION WHEN OTHERS THEN
  PERFORM set_config('audit.maintenance', 'off', true);
  RAISE;
END
$fn$""",
    # Meta audit triggers for the new config table.
    "DROP TRIGGER IF EXISTS zz_audit_meta ON audit_central.vasoolkaro_customer_audit_masked_columns",
    """CREATE TRIGGER zz_audit_meta AFTER INSERT OR UPDATE OR DELETE
  ON audit_central.vasoolkaro_customer_audit_masked_columns
  FOR EACH ROW EXECUTE FUNCTION audit_central.capture_meta()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta_trunc ON audit_central.vasoolkaro_customer_audit_masked_columns",
    """CREATE TRIGGER zz_audit_meta_trunc BEFORE TRUNCATE
  ON audit_central.vasoolkaro_customer_audit_masked_columns
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.capture_meta_truncate()""",
    # Extend partitions through a full year ahead.
    "SELECT audit_central.create_partitions(12)",
    # -------------------------------------------------- role / access control
    """\
DO $$
DECLARE
  v_role text := 'vasoolkaro_audit_owner';
  v_app  text := current_user;
  r      record;
BEGIN
  BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = v_role) THEN
      EXECUTE format('CREATE ROLE %I NOLOGIN', v_role);
    END IF;

    EXECUTE format('ALTER SCHEMA audit_central OWNER TO %I', v_role);

    FOR r IN
      SELECT c.relname, c.relkind
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = 'audit_central' AND c.relkind IN ('r', 'p', 'v')
    LOOP
      IF r.relkind IN ('r', 'p') THEN
        EXECUTE format('ALTER TABLE audit_central.%I OWNER TO %I', r.relname, v_role);
      ELSIF r.relkind = 'v' THEN
        EXECUTE format('ALTER VIEW audit_central.%I OWNER TO %I', r.relname, v_role);
      END IF;
    END LOOP;

    FOR r IN
      SELECT p.proname, pg_get_function_identity_arguments(p.oid) AS args
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = 'audit_central'
    LOOP
      IF r.proname IN ('sync_table', 'sync_all', 'on_ddl') THEN
        EXECUTE format('ALTER FUNCTION audit_central.%I(%s) OWNER TO %I', r.proname, r.args, v_app);
      ELSE
        EXECUTE format('ALTER FUNCTION audit_central.%I(%s) OWNER TO %I', r.proname, r.args, v_role);
      END IF;
    END LOOP;

    EXECUTE format('GRANT USAGE ON SCHEMA audit_central TO %I', v_app);
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA audit_central TO %I', v_app);
    EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA audit_central TO %I', v_app);
    EXECUTE format('REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA audit_central FROM %I', v_app);
    EXECUTE format('REVOKE CREATE ON SCHEMA audit_central FROM %I', v_app);
    -- capture_truncate() is SECURITY DEFINER as audit_owner and needs SELECT only
    -- to count rows removed by TRUNCATE on application tables.
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA public TO %I', v_role);
    EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO %I', v_role);
  EXCEPTION WHEN insufficient_privilege THEN
    RAISE NOTICE 'audit_central: role separation skipped (run migrations as superuser/CREATEROLE role); append-only triggers remain active';
    EXECUTE format('GRANT USAGE ON SCHEMA audit_central TO %I', v_app);
    EXECUTE format('GRANT SELECT ON ALL TABLES IN SCHEMA audit_central TO %I', v_app);
    EXECUTE format('GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA audit_central TO %I', v_app);
  END;
END $$""",
    "REVOKE ALL ON SCHEMA audit_central FROM PUBLIC",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS zz_audit_default_partition_alert ON audit_central.vasoolkaro_customer_audit_log_default")
    op.execute("DROP FUNCTION IF EXISTS audit_central.alert_default_partition()")
    op.execute("DROP TABLE IF EXISTS audit_central.vasoolkaro_customer_audit_alerts")
    op.execute("DROP FUNCTION IF EXISTS audit_central.prune_audit(int, int, int)")
    op.execute("DROP TRIGGER IF EXISTS zz_audit_meta ON audit_central.vasoolkaro_customer_audit_masked_columns")
    op.execute("DROP TRIGGER IF EXISTS zz_audit_meta_trunc ON audit_central.vasoolkaro_customer_audit_masked_columns")
    op.execute("DROP TABLE IF EXISTS audit_central.vasoolkaro_customer_audit_masked_columns")
    op.execute(f"DROP TRIGGER IF EXISTS mask_audit_log_row ON {AUDIT_LOG}")
    op.execute("DROP FUNCTION IF EXISTS audit_central.mask_audit_log_row()")
    op.execute("DROP FUNCTION IF EXISTS audit_central.mask_row(jsonb, text, text)")
