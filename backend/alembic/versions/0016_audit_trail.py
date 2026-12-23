r"""Install the trigger-based central audit trail in audit_central.

Revision ID: 0016_audit_trail
Revises: 0015_rename_tables
Create Date: 2026-12-22

The audit trail follows the Option A trigger architecture: one partitioned
audit log in the isolated ``audit_central`` schema, module mapping, config
tables for optional exclusions/ignored columns (empty by default: everything
is logged), row and TRUNCATE triggers on every table, DDL auto-install, and
coverage views. Audit tables themselves are also audited into
``vasoolkaro_customer_audit_meta_log`` and are append-only.
"""

from alembic import op

revision = "0016_audit_trail"
down_revision = "0015_rename_tables"
branch_labels = None
depends_on = None

AUDIT_LOG = "audit_central.vasoolkaro_customer_audit_log"
AUDIT_META = "audit_central.vasoolkaro_customer_audit_meta_log"

STATEMENTS: tuple[str, ...] = (
    "CREATE SCHEMA IF NOT EXISTS audit_central",
    "REVOKE ALL ON SCHEMA audit_central FROM PUBLIC",
    f"""\
CREATE TABLE IF NOT EXISTS {AUDIT_LOG} (
  id              bigserial,
  modified_on     timestamptz NOT NULL DEFAULT now(),
  module          text        NOT NULL DEFAULT 'default',
  schema_name     text        NOT NULL,
  table_name      text        NOT NULL,
  record_id       bigint,
  record_key      jsonb,
  action          text        NOT NULL,
  changed_by      uuid,
  customer_id     uuid,
  tenant_id       uuid,
  old_values      jsonb,
  new_values      jsonb,
  changed_columns text[],
  db_user         text        NOT NULL DEFAULT session_user,
  txid            bigint      NOT NULL DEFAULT txid_current(),
  PRIMARY KEY (id, modified_on)
) PARTITION BY RANGE (modified_on)""",
    """\
CREATE TABLE IF NOT EXISTS audit_central.vasoolkaro_customer_audit_log_default
  PARTITION OF audit_central.vasoolkaro_customer_audit_log DEFAULT""",
    f"CREATE INDEX IF NOT EXISTS audit_log_record_idx ON {AUDIT_LOG} (table_name, record_id)",
    f"CREATE INDEX IF NOT EXISTS audit_log_customer_idx ON {AUDIT_LOG} (customer_id, modified_on)",
    f"CREATE INDEX IF NOT EXISTS audit_log_tenant_idx ON {AUDIT_LOG} (tenant_id, modified_on)",
    f"CREATE INDEX IF NOT EXISTS audit_log_module_idx ON {AUDIT_LOG} (module, modified_on)",
    """\
CREATE TABLE IF NOT EXISTS audit_central.vasoolkaro_customer_audit_table_module (
  schema_pattern text NOT NULL,
  table_pattern  text NOT NULL,
  module         text NOT NULL CHECK (module ~ '^[a-z][a-z0-9_]*$'),
  PRIMARY KEY (schema_pattern, table_pattern)
)""",
    """\
CREATE TABLE IF NOT EXISTS audit_central.vasoolkaro_customer_audit_excluded_tables (
  schema_name text NOT NULL,
  table_name  text NOT NULL,
  reason      text NOT NULL,
  PRIMARY KEY (schema_name, table_name)
)""",
    """\
CREATE TABLE IF NOT EXISTS audit_central.vasoolkaro_customer_audit_ignored_columns (
  schema_name text NOT NULL,
  table_name  text NOT NULL,
  column_name text NOT NULL,
  reason      text NOT NULL,
  PRIMARY KEY (schema_name, table_name, column_name)
)""",
    f"""\
CREATE TABLE IF NOT EXISTS {AUDIT_META} (
  id              bigserial PRIMARY KEY,
  modified_on     timestamptz NOT NULL DEFAULT now(),
  audit_schema    text        NOT NULL,
  audit_table     text        NOT NULL,
  action          text        NOT NULL,
  row_key         jsonb,
  old_values      jsonb,
  new_values      jsonb,
  changed_columns text[],
  changed_by      uuid,
  db_user         text        NOT NULL DEFAULT session_user,
  txid            bigint      NOT NULL DEFAULT txid_current()
)""",
    f"CREATE INDEX IF NOT EXISTS audit_meta_table_idx ON {AUDIT_META} (audit_table, modified_on)",
    # ------------------------------------------------------------------ helpers
    """\
CREATE OR REPLACE FUNCTION audit_central.to_bigint(v text) RETURNS bigint
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN v ~ '^-?[0-9]{1,18}$' THEN v::bigint END
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.to_uuid(v text) RETURNS uuid
LANGUAGE sql IMMUTABLE AS $$
  SELECT CASE WHEN v ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
              THEN v::uuid END
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.module_for(p_schema text, p_table text) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT coalesce(
    (SELECT module FROM audit_central.vasoolkaro_customer_audit_table_module
      WHERE p_schema LIKE schema_pattern AND p_table LIKE table_pattern
      ORDER BY (table_pattern LIKE '%\\%%'), (schema_pattern LIKE '%\\%%'),
               length(table_pattern) DESC, length(schema_pattern) DESC
      LIMIT 1),
    'default')
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.pk_columns(p_rel oid) RETURNS text[]
LANGUAGE sql STABLE AS $$
  SELECT coalesce(array_agg(a.attname::text ORDER BY k.ord), '{}')
    FROM pg_index i
    CROSS JOIN LATERAL unnest(i.indkey::int2[]) WITH ORDINALITY k(attnum, ord)
    JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum
   WHERE i.indrelid = p_rel AND i.indisprimary
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.record_id_column(p_rel oid) RETURNS text
LANGUAGE sql STABLE AS $$
  SELECT a.attname::text
    FROM pg_index i JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
   WHERE i.indrelid = p_rel AND i.indisprimary AND i.indnkeyatts = 1
     AND a.atttypid IN ('int2'::regtype, 'int4'::regtype, 'int8'::regtype)
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.ignored_columns_for(p_rel oid) RETURNS text[]
LANGUAGE sql STABLE AS $$
  SELECT coalesce(array_agg(a.attname::text ORDER BY a.attnum), '{}')
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN audit_central.vasoolkaro_customer_audit_ignored_columns ic
      ON ic.schema_name = n.nspname AND ic.table_name = c.relname
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = ic.column_name
     AND a.attnum > 0 AND NOT a.attisdropped
   WHERE c.oid = p_rel
     AND a.attname::text <> ALL (audit_central.pk_columns(p_rel))
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.actor_for(v_row jsonb, v_table text) RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT audit_central.to_uuid(coalesce(
    nullif(current_setting('app.user_id', true), ''),
    v_row ->> 'actor_user_id',
    v_row ->> 'performed_by',
    v_row ->> 'uploaded_by',
    v_row ->> 'reviewer_id',
    v_row ->> 'updated_by',
    v_row ->> 'assigned_by',
    CASE WHEN v_table = 'vasoolkaro_customer_app_user' THEN v_row ->> 'id' END,
    v_row ->> 'user_id'))
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.customer_id_for(v_row jsonb, v_table text) RETURNS uuid
LANGUAGE sql IMMUTABLE AS $$
  SELECT coalesce(
    audit_central.to_uuid(v_row ->> 'user_id'),
    audit_central.to_uuid(v_row ->> 'recipient_id'),
    CASE WHEN v_table = 'vasoolkaro_customer_app_user'
         THEN audit_central.to_uuid(v_row ->> 'id') END)
$$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.tenant_id_for(v_row jsonb, v_table text) RETURNS uuid
LANGUAGE sql IMMUTABLE AS $$
  SELECT coalesce(
    audit_central.to_uuid(v_row ->> 'store_id'),
    CASE WHEN v_table = 'vasoolkaro_customer_tenant'
         THEN audit_central.to_uuid(v_row ->> 'id') END)
$$""",
    # ------------------------------------------------------ trigger functions
    """\
CREATE OR REPLACE FUNCTION audit_central.capture() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  v_old     jsonb;
  v_new     jsonb;
  v_row     jsonb;
  v_key     jsonb := '{}'::jsonb;
  v_ov      jsonb;
  v_nv      jsonb;
  v_changed text[];
  v_npk     int := 0;
  v_ignored text[] := '{}';
  v_record  bigint;
BEGIN
  IF TG_NARGS >= 3 AND TG_ARGV[2] ~ '^[0-9]+$' THEN
    v_npk := TG_ARGV[2]::int;
  ELSE
    RETURN NULL;
  END IF;
  IF TG_NARGS > 3 + v_npk THEN
    v_ignored := TG_ARGV[3 + v_npk : TG_NARGS - 1];
  END IF;
  IF TG_OP <> 'INSERT' THEN v_old := to_jsonb(OLD); END IF;
  IF TG_OP <> 'DELETE' THEN v_new := to_jsonb(NEW); END IF;
  v_row := coalesce(v_new, v_old);

  IF TG_OP = 'UPDATE' THEN
    SELECT array_agg(n.key ORDER BY n.key), jsonb_object_agg(n.key, o.value), jsonb_object_agg(n.key, n.value)
      INTO v_changed, v_ov, v_nv
      FROM jsonb_each(v_new) n
      JOIN jsonb_each(v_old) o USING (key)
     WHERE n.value::text IS DISTINCT FROM o.value::text
       AND n.key <> ALL (v_ignored);
    IF v_changed IS NULL THEN RETURN NULL; END IF;
  ELSIF TG_OP = 'INSERT' THEN
    v_nv := v_new;
  ELSE
    v_ov := v_old;
  END IF;

  IF v_npk > 0 THEN
    FOR i IN 0 .. v_npk - 1 LOOP
      v_key := v_key || jsonb_build_object(TG_ARGV[3 + i], v_row -> TG_ARGV[3 + i]);
    END LOOP;
  END IF;
  IF TG_ARGV[1] <> '' THEN
    v_record := audit_central.to_bigint(v_row ->> TG_ARGV[1]);
  END IF;

  INSERT INTO audit_central.vasoolkaro_customer_audit_log
    (module, schema_name, table_name, record_id, record_key, action, changed_by,
     customer_id, tenant_id, old_values, new_values, changed_columns)
  VALUES
    (coalesce(nullif(TG_ARGV[0], ''), audit_central.module_for(TG_TABLE_SCHEMA, TG_TABLE_NAME)),
     TG_TABLE_SCHEMA, TG_TABLE_NAME, v_record,
     CASE WHEN v_npk > 0 THEN v_key END, lower(TG_OP),
     audit_central.actor_for(v_row, TG_TABLE_NAME),
     audit_central.customer_id_for(v_row, TG_TABLE_NAME),
     audit_central.tenant_id_for(v_row, TG_TABLE_NAME),
     v_ov, v_nv, v_changed);
  RETURN NULL;
END
$fn$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.capture_truncate() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  v_n      bigint;
  v_module text;
BEGIN
  EXECUTE format('SELECT count(*) FROM ONLY %I.%I', TG_TABLE_SCHEMA, TG_TABLE_NAME) INTO v_n;
  v_module := coalesce(nullif(TG_ARGV[0], ''), audit_central.module_for(TG_TABLE_SCHEMA, TG_TABLE_NAME));
  INSERT INTO audit_central.vasoolkaro_customer_audit_log
    (module, schema_name, table_name, action, changed_by, old_values)
  VALUES
    (v_module, TG_TABLE_SCHEMA, TG_TABLE_NAME, 'truncate',
     audit_central.to_uuid(nullif(current_setting('app.user_id', true), '')),
     jsonb_build_object('rows_removed', v_n));
  RETURN NULL;
END
$fn$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.read_only() RETURNS trigger
LANGUAGE plpgsql AS $fn$
BEGIN
  IF coalesce(current_setting('audit.maintenance', true), '') <> 'on' THEN
    RAISE EXCEPTION '% is append-only', TG_TABLE_SCHEMA || '.' || TG_TABLE_NAME;
  END IF;
  RETURN CASE WHEN TG_LEVEL = 'ROW' THEN OLD ELSE NULL END;
END
$fn$""",
    # ------------------------------------------------------- audit-of-audit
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
  -- Direct writes to the meta trail are recorded once; writes made by the
  -- meta trail's own trigger are not recursively logged.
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
    # ------------------------------------------------------------ sync logic
    """\
CREATE OR REPLACE FUNCTION audit_central.sync_table(p_rel oid) RETURNS text
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  c        record;
  v_qual   text;
  v_args   text;
  v_def    text;
  v_inh    boolean;
  v_prev   text := coalesce(current_setting('audit_central.busy', true), '');
BEGIN
  SELECT cl.relname, n.nspname, cl.relkind, cl.relispartition INTO c
    FROM pg_class cl JOIN pg_namespace n ON n.oid = cl.relnamespace WHERE cl.oid = p_rel;
  IF NOT FOUND OR c.relkind NOT IN ('r', 'p')
     OR c.nspname IN ('pg_catalog', 'information_schema', 'audit_central', 'audit_module', 'audit')
     OR c.nspname LIKE 'pg\\_%' THEN
    RETURN 'skipped (not an application table)';
  END IF;
  v_qual := format('%I.%I', c.nspname, c.relname);
  PERFORM set_config('audit_central.busy', 'on', true);

  SELECT pg_get_triggerdef(oid), tgparentid <> 0 INTO v_def, v_inh
    FROM pg_trigger WHERE tgrelid = p_rel AND tgname = 'zz_audit_central';

  IF EXISTS (SELECT 1 FROM audit_central.vasoolkaro_customer_audit_excluded_tables
             WHERE schema_name = c.nspname AND table_name = c.relname) THEN
    IF v_def IS NOT NULL AND NOT v_inh THEN
      EXECUTE format('DROP TRIGGER zz_audit_central ON %s', v_qual);
    END IF;
    EXECUTE format('DROP TRIGGER IF EXISTS zz_audit_central_trunc ON %s', v_qual);
    PERFORM set_config('audit_central.busy', v_prev, true);
    RETURN 'excluded';
  END IF;

  SELECT string_agg(quote_literal(a), ', ' ORDER BY o) INTO v_args
    FROM unnest(ARRAY[audit_central.module_for(c.nspname, c.relname),
                      coalesce(audit_central.record_id_column(p_rel), ''),
                      cardinality(audit_central.pk_columns(p_rel))::text]
                || audit_central.pk_columns(p_rel)
                || audit_central.ignored_columns_for(p_rel)) WITH ORDINALITY u(a, o);

  IF NOT coalesce(v_inh, false) AND (v_def IS NULL OR v_def NOT LIKE '%capture(' || v_args || ')') THEN
    IF v_def IS NOT NULL THEN
      EXECUTE format('DROP TRIGGER zz_audit_central ON %s', v_qual);
    END IF;
    EXECUTE format('CREATE TRIGGER zz_audit_central AFTER INSERT OR UPDATE OR DELETE ON %s '
                   'FOR EACH ROW EXECUTE FUNCTION audit_central.capture(%s)', v_qual, v_args);
    EXECUTE format('ALTER TABLE %s ENABLE ALWAYS TRIGGER zz_audit_central', v_qual);
  END IF;

  IF c.relkind = 'r' THEN
    SELECT pg_get_triggerdef(oid) INTO v_def
      FROM pg_trigger WHERE tgrelid = p_rel AND tgname = 'zz_audit_central_trunc';
    IF v_def IS NULL OR v_def NOT LIKE '%capture_truncate('
                         || quote_literal(audit_central.module_for(c.nspname, c.relname)) || ')' THEN
      IF v_def IS NOT NULL THEN
        EXECUTE format('DROP TRIGGER zz_audit_central_trunc ON %s', v_qual);
      END IF;
      EXECUTE format('CREATE TRIGGER zz_audit_central_trunc BEFORE TRUNCATE ON %s '
                     'FOR EACH STATEMENT EXECUTE FUNCTION audit_central.capture_truncate(%L)',
                     v_qual, audit_central.module_for(c.nspname, c.relname));
      EXECUTE format('ALTER TABLE %s ENABLE ALWAYS TRIGGER zz_audit_central_trunc', v_qual);
    END IF;
  END IF;

  PERFORM set_config('audit_central.busy', v_prev, true);
  RETURN 'audited as module ' || audit_central.module_for(c.nspname, c.relname);
EXCEPTION WHEN OTHERS THEN
  PERFORM set_config('audit_central.busy', v_prev, true);
  RETURN 'ERROR: ' || SQLERRM;
END
$fn$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.sync_all() RETURNS TABLE (table_name text, result text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE r record;
BEGIN
  FOR r IN SELECT c.oid, format('%I.%I', n.nspname, c.relname) AS q
             FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
            ORDER BY (SELECT count(*) FROM pg_partition_ancestors(c.oid)), 2 LOOP
    table_name := r.q;
    result := audit_central.sync_table(r.oid);
    IF result NOT LIKE 'skipped%' THEN RETURN NEXT; END IF;
  END LOOP;
END
$fn$""",
    """\
CREATE OR REPLACE FUNCTION audit_central.on_ddl() RETURNS event_trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $fn$
DECLARE
  r       record;
  v_res   text;
  v_prev  text := coalesce(current_setting('audit_central.busy', true), '');
BEGIN
  IF v_prev = 'on' THEN RETURN; END IF;
  PERFORM set_config('audit_central.busy', 'on', true);
  FOR r IN
    WITH affected AS (
      SELECT DISTINCT d.objid AS relid
        FROM pg_event_trigger_ddl_commands() d
        JOIN pg_class cl ON cl.oid = d.objid AND d.classid = 'pg_class'::regclass
       WHERE cl.relkind IN ('r', 'p')
    )
    SELECT DISTINCT c.oid AS relid,
           (SELECT count(*) FROM pg_partition_ancestors(c.oid)) AS depth
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
      LEFT JOIN affected a ON a.relid = c.oid
     WHERE c.relkind IN ('r', 'p')
       AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'audit_central', 'audit_module', 'audit')
       AND n.nspname NOT LIKE 'pg\\_%'
       AND (a.relid IS NOT NULL
            OR NOT EXISTS (SELECT 1 FROM pg_trigger t
                            WHERE t.tgrelid = c.oid AND t.tgname = 'zz_audit_central'))
     ORDER BY 2, 1 LOOP
    v_res := audit_central.sync_table(r.relid);
    IF v_res LIKE 'ERROR%' THEN
      PERFORM set_config('audit_central.busy', v_prev, true);
      RAISE EXCEPTION 'audit_central: could not audit %: %', r.relid::regclass, v_res;
    END IF;
  END LOOP;
  PERFORM set_config('audit_central.busy', v_prev, true);
EXCEPTION WHEN OTHERS THEN
  PERFORM set_config('audit_central.busy', v_prev, true);
  RAISE;
END
$fn$""",
    # ------------------------------------------------------------ partitions
    """\
CREATE OR REPLACE FUNCTION audit_central.create_partitions(p_months int DEFAULT 3) RETURNS void
LANGUAGE plpgsql AS $fn$
DECLARE
  m       date;
  v_prev  text := coalesce(current_setting('audit_central.busy', true), '');
BEGIN
  PERFORM set_config('audit_central.busy', 'on', true);
  FOR m IN SELECT generate_series(date_trunc('month', now()),
                                  date_trunc('month', now()) + make_interval(months => p_months),
                                  '1 month')::date LOOP
    IF to_regclass(format('audit_central.vasoolkaro_customer_audit_log_%s', to_char(m, 'YYYY_MM'))) IS NULL THEN
      EXECUTE format('CREATE TABLE audit_central.%I PARTITION OF '
                     'audit_central.vasoolkaro_customer_audit_log FOR VALUES FROM (%L) TO (%L)',
                     'vasoolkaro_customer_audit_log_' || to_char(m, 'YYYY_MM'),
                     m, m + interval '1 month');
    END IF;
  END LOOP;
  PERFORM set_config('audit_central.busy', v_prev, true);
EXCEPTION WHEN OTHERS THEN
  PERFORM set_config('audit_central.busy', v_prev, true);
  RAISE;
END
$fn$""",
    # -------------------------------------------------------------- reporting
    """\
CREATE OR REPLACE VIEW audit_central.vasoolkaro_customer_audit_coverage AS
SELECT n.nspname AS schema_name, c.relname AS table_name,
       audit_central.module_for(n.nspname, c.relname) AS module,
       audit_central.pk_columns(c.oid) AS key_columns,
       CASE
         WHEN x.reason IS NOT NULL THEN 'EXCLUDED: ' || x.reason
         WHEN t.tgenabled IS NULL THEN 'NOT AUDITED: run SELECT * FROM audit_central.sync_all()'
         WHEN t.tgenabled = 'D' THEN 'NOT AUDITED: trigger disabled'
         ELSE 'AUDITED'
       END AS status,
       CASE WHEN cardinality(audit_central.pk_columns(c.oid)) = 0
              THEN 'no primary key: record_id/record_key empty, use old/new values'
            WHEN audit_central.record_id_column(c.oid) IS NULL
              THEN 'key is not one integer column: record_id empty, use record_key' END AS note,
       audit_central.ignored_columns_for(c.oid) AS ignored_columns
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_trigger t ON t.tgrelid = c.oid AND t.tgname = 'zz_audit_central'
  LEFT JOIN audit_central.vasoolkaro_customer_audit_excluded_tables x
    ON x.schema_name = n.nspname AND x.table_name = c.relname
 WHERE c.relkind IN ('r', 'p') AND n.nspname NOT LIKE 'pg\\_%'
   AND n.nspname NOT IN ('information_schema', 'audit_central', 'audit_module', 'audit')""",
    """\
CREATE OR REPLACE VIEW audit_central.vasoolkaro_customer_audit_ignored_column_rules AS
SELECT ic.schema_name, ic.table_name, ic.column_name, ic.reason,
       CASE
         WHEN c.oid IS NULL THEN 'NOT APPLIED: table does not exist'
         WHEN c.relispartition THEN 'NOT APPLIED: this is a partition; add the rule for its parent table'
         WHEN a.attname IS NULL THEN 'NOT APPLIED: column does not exist (renamed or dropped?)'
         WHEN ic.column_name = ANY (audit_central.pk_columns(c.oid))
           THEN 'NOT APPLIED: primary-key columns cannot be ignored'
         WHEN x.reason IS NOT NULL THEN 'NOT NEEDED: whole table is excluded'
         WHEN NOT EXISTS (SELECT 1 FROM pg_trigger t
                           WHERE t.tgrelid = c.oid AND t.tgname = 'zz_audit_central'
                             AND pg_get_triggerdef(t.oid) LIKE '%' || quote_literal(ic.column_name) || '%')
           THEN 'PENDING: run SELECT * FROM audit_central.sync_all()'
         ELSE 'ACTIVE'
       END AS status
  FROM audit_central.vasoolkaro_customer_audit_ignored_columns ic
  LEFT JOIN pg_namespace n ON n.nspname = ic.schema_name
  LEFT JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = ic.table_name AND c.relkind IN ('r', 'p')
  LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = ic.column_name
    AND a.attnum > 0 AND NOT a.attisdropped
  LEFT JOIN audit_central.vasoolkaro_customer_audit_excluded_tables x
    ON x.schema_name = ic.schema_name AND x.table_name = ic.table_name""",
    # --------------------------------------------------------- seed modules
    """\
INSERT INTO audit_central.vasoolkaro_customer_audit_table_module (schema_pattern, table_pattern, module) VALUES
  ('public', 'vasoolkaro_customer_app_user', 'identity'),
  ('public', 'vasoolkaro_customer_user_roles', 'identity'),
  ('public', 'vasoolkaro_customer_sessions', 'identity'),
  ('public', 'vasoolkaro_customer_password_reset_tokens', 'identity'),
  ('public', 'vasoolkaro_customer_tenant', 'tenant'),
  ('public', 'vasoolkaro_customer_admin_store_assignments', 'tenant'),
  ('public', 'vasoolkaro_customer_store_access_history', 'tenant'),
  ('public', 'vasoolkaro_customer_offers', 'offers'),
  ('public', 'vasoolkaro_customer_offer_activations', 'offers'),
  ('public', 'vasoolkaro_customer_saved_offers', 'offers'),
  ('public', 'vasoolkaro_customer_receipts', 'claims'),
  ('public', 'vasoolkaro_customer_receipt_images', 'claims'),
  ('public', 'vasoolkaro_customer_receipt_review_history', 'claims'),
  ('public', 'vasoolkaro_customer_wallet_ledger', 'wallet'),
  ('public', 'vasoolkaro_customer_payouts', 'wallet'),
  ('public', 'vasoolkaro_customer_payout_entries', 'wallet'),
  ('public', 'vasoolkaro_customer_referral_bonuses', 'wallet'),
  ('public', 'vasoolkaro_customer_cashback_transactions', 'wallet'),
  ('public', 'vasoolkaro_customer_admin_cashback_transactions', 'wallet'),
  ('public', 'vasoolkaro_customer_notifications', 'engagement'),
  ('public', 'vasoolkaro_customer_push_subscriptions', 'engagement'),
  ('public', 'vasoolkaro_customer_support_requests', 'engagement'),
  ('public', 'vasoolkaro_customer_todos', 'engagement'),
  ('public', 'vasoolkaro_customer_user_locations', 'engagement'),
  ('public', 'vasoolkaro_customer_audit_log', 'audit'),
  ('public', 'vasoolkaro_customer_system_settings', 'system'),
  ('public', 'vasoolkaro_customer_rate_limit_events', 'system'),
  ('public', 'master_vasoolkaro', 'migrations')
ON CONFLICT (schema_pattern, table_pattern) DO UPDATE SET module = EXCLUDED.module""",
    # -------------------------------------------------------- audit triggers
    f"DROP TRIGGER IF EXISTS zz_audit_meta ON {AUDIT_LOG}",
    f"""CREATE TRIGGER zz_audit_meta AFTER INSERT OR UPDATE OR DELETE ON {AUDIT_LOG}
  FOR EACH ROW EXECUTE FUNCTION audit_central.capture_meta()""",
    f"DROP TRIGGER IF EXISTS zz_audit_meta_trunc ON {AUDIT_LOG}",
    f"""CREATE TRIGGER zz_audit_meta_trunc BEFORE TRUNCATE ON {AUDIT_LOG}
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.capture_meta_truncate()""",
    f"DROP TRIGGER IF EXISTS read_only ON {AUDIT_LOG}",
    f"""CREATE TRIGGER read_only BEFORE UPDATE OR DELETE ON {AUDIT_LOG}
  FOR EACH ROW EXECUTE FUNCTION audit_central.read_only()""",
    f"DROP TRIGGER IF EXISTS read_only_trunc ON {AUDIT_LOG}",
    f"""CREATE TRIGGER read_only_trunc BEFORE TRUNCATE ON {AUDIT_LOG}
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.read_only()""",
    f"DROP TRIGGER IF EXISTS zz_audit_meta_self ON {AUDIT_META}",
    f"""CREATE TRIGGER zz_audit_meta_self AFTER INSERT OR UPDATE OR DELETE ON {AUDIT_META}
  FOR EACH ROW EXECUTE FUNCTION audit_central.capture_meta()""",
    f"DROP TRIGGER IF EXISTS read_only ON {AUDIT_META}",
    f"""CREATE TRIGGER read_only BEFORE UPDATE OR DELETE ON {AUDIT_META}
  FOR EACH ROW EXECUTE FUNCTION audit_central.read_only()""",
    f"DROP TRIGGER IF EXISTS read_only_trunc ON {AUDIT_META}",
    f"""CREATE TRIGGER read_only_trunc BEFORE TRUNCATE ON {AUDIT_META}
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.read_only()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta ON audit_central.vasoolkaro_customer_audit_table_module",
    """CREATE TRIGGER zz_audit_meta AFTER INSERT OR UPDATE OR DELETE
  ON audit_central.vasoolkaro_customer_audit_table_module
  FOR EACH ROW EXECUTE FUNCTION audit_central.capture_meta()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta_trunc ON audit_central.vasoolkaro_customer_audit_table_module",
    """CREATE TRIGGER zz_audit_meta_trunc BEFORE TRUNCATE
  ON audit_central.vasoolkaro_customer_audit_table_module
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.capture_meta_truncate()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta ON audit_central.vasoolkaro_customer_audit_excluded_tables",
    """CREATE TRIGGER zz_audit_meta AFTER INSERT OR UPDATE OR DELETE
  ON audit_central.vasoolkaro_customer_audit_excluded_tables
  FOR EACH ROW EXECUTE FUNCTION audit_central.capture_meta()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta_trunc ON audit_central.vasoolkaro_customer_audit_excluded_tables",
    """CREATE TRIGGER zz_audit_meta_trunc BEFORE TRUNCATE
  ON audit_central.vasoolkaro_customer_audit_excluded_tables
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.capture_meta_truncate()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta ON audit_central.vasoolkaro_customer_audit_ignored_columns",
    """CREATE TRIGGER zz_audit_meta AFTER INSERT OR UPDATE OR DELETE
  ON audit_central.vasoolkaro_customer_audit_ignored_columns
  FOR EACH ROW EXECUTE FUNCTION audit_central.capture_meta()""",
    "DROP TRIGGER IF EXISTS zz_audit_meta_trunc ON audit_central.vasoolkaro_customer_audit_ignored_columns",
    """CREATE TRIGGER zz_audit_meta_trunc BEFORE TRUNCATE
  ON audit_central.vasoolkaro_customer_audit_ignored_columns
  FOR EACH STATEMENT EXECUTE FUNCTION audit_central.capture_meta_truncate()""",
    # -------------------------------------------------------------- partition
    "SELECT audit_central.create_partitions(3)",
    # ------------------------------------------------------------ sync tables
    "SELECT count(*) FROM audit_central.sync_all()",
    # ----------------------------------------------------------- event trigger
    """\
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_event_trigger WHERE evtname = 'audit_central_ddl') THEN
    EXECUTE 'CREATE EVENT TRIGGER audit_central_ddl ON ddl_command_end '
            'WHEN TAG IN (''CREATE TABLE'', ''CREATE TABLE AS'', ''SELECT INTO'', ''ALTER TABLE'') '
            'EXECUTE FUNCTION audit_central.on_ddl()';
  END IF;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE 'audit_central: event trigger requires a superuser; run as superuser to enable automatic DDL trigger sync';
END $$""",
    "REVOKE ALL ON ALL TABLES IN SCHEMA audit_central FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION audit_central.capture(), audit_central.capture_truncate(), "
    "audit_central.capture_meta(), audit_central.capture_meta_truncate() TO PUBLIC",
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    op.execute("DROP EVENT TRIGGER IF EXISTS audit_central_ddl")
    op.execute("DROP SCHEMA IF EXISTS audit_central CASCADE")
