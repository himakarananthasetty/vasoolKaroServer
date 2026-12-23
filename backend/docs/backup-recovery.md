# PostgreSQL backup & recovery

- `scripts/pg_backup.sh` -> `pg_dump --format=custom`. Consistent snapshot; store encrypted, off-host, retention per policy.
- RPO/RTO are operator decisions; PITR (WAL archiving) if sub-backup-window recovery needed.
- `scripts/pg_restore_verify.sh` -> restore into a THROWAWAY scratch DB, `alembic upgrade head`, smoke queries, reconcile wallet totals.
- NOT claimed recoverable until an actual restore drill succeeds in your environment.
- `vasoolkaro_customer_wallet_ledger` is append-only (DB trigger); restoring must preserve it; `vasoolkaro_customer_audit_log` preserved.
- The central audit store is `audit_central` (`vasoolkaro_customer_audit_log`, `..._meta_log`, config tables, trigger functions/event trigger). `pg_dump` of the database includes it; after restore verify `SELECT count(*) FILTER (WHERE status <> 'AUDITED') FROM audit_central.vasoolkaro_customer_audit_coverage` is 0 and run `python -m scripts.sync_audit_triggers` (also as superuser if the DDL event trigger is missing).
