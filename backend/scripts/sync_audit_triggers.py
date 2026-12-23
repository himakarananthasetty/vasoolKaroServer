"""Maintain the audit_central audit trail.

Run from ``backend/`` after changing module mappings/exclusions/ignored columns,
after a migration that was applied by a non-superuser, or on a schedule to add
monthly partitions:

    python -m scripts.sync_audit_triggers

It creates upcoming monthly partitions, installs/refreshes ``zz_audit_central``
and ``zz_audit_central_trunc`` on every application table, and prints coverage.
The DDL event trigger needs a superuser; when run as the application role that
step is reported and the existing triggers are still refreshed.
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.append(str(BACKEND_DIR))

from sqlalchemy import text  # noqa: E402

from src.core.db import engine  # noqa: E402


def main() -> int:
    with engine.begin() as conn:
        conn.execute(text("SELECT audit_central.create_partitions(12)"))
        synced = conn.execute(text("SELECT * FROM audit_central.sync_all()")).all()
        errors = [row for row in synced if str(row.result).startswith("ERROR")]
        try:
            conn.exec_driver_sql(
                """DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_event_trigger WHERE evtname = 'audit_central_ddl') THEN
    EXECUTE 'CREATE EVENT TRIGGER audit_central_ddl ON ddl_command_end '
            'WHEN TAG IN (''CREATE TABLE'', ''CREATE TABLE AS'', ''SELECT INTO'', ''ALTER TABLE'') '
            'EXECUTE FUNCTION audit_central.on_ddl()';
  END IF;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE 'audit_central: DDL event trigger requires superuser';
END $$;"""
            )
        except Exception as exc:  # noqa: BLE001
            print(f"DDL trigger note: {type(exc).__name__}: {exc}")
        coverage = conn.execute(
            text(
                "SELECT schema_name, table_name, module, status "
                "FROM audit_central.vasoolkaro_customer_audit_coverage ORDER BY schema_name, table_name"
            )
        ).all()
        default_rows = conn.execute(
            text("SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_log_default")
        ).scalar_one()
        alerts = conn.execute(
            text(
                "SELECT alert_type, source_schema, source_table, action, alerted_at "
                "FROM audit_central.vasoolkaro_customer_audit_alerts ORDER BY id DESC LIMIT 5"
            )
        ).all()

    for row in coverage:
        print(f"{row.schema_name}.{row.table_name} [{row.module}] {row.status}")
    if errors:
        for row in errors:
            print(f"ERROR: {row.table_name}: {row.result}", file=sys.stderr)
        return 1
    not_audited = [row for row in coverage if row.status != "AUDITED"]
    if not_audited:
        print(f"{len(not_audited)} table(s) are not fully audited", file=sys.stderr)
        return 1
    if alerts:
        print("recent audit alerts:")
        for alert in alerts:
            print(
                f"  {alert.alert_type}: {alert.source_schema}.{alert.source_table} "
                f"{alert.action} at {alert.alerted_at}"
            )
    if int(default_rows) > 0:
        print(
            f"DEFAULT PARTITION ALERT: {int(default_rows)} audit row(s) landed in "
            "audit_central.vasoolkaro_customer_audit_log_default; create partitions or investigate",
            file=sys.stderr,
        )
        return 1
    print(f"audit_central ready: {len(coverage)} table(s) audited")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
