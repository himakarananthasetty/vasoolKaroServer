# PostgreSQL backup & recovery

- `scripts/pg_backup.sh` -> `pg_dump --format=custom`. Consistent snapshot; store encrypted, off-host, retention per policy.
- RPO/RTO are operator decisions; PITR (WAL archiving) if sub-backup-window recovery needed.
- `scripts/pg_restore_verify.sh` -> restore into a THROWAWAY scratch DB, `alembic upgrade head`, smoke queries, reconcile wallet totals.
- NOT claimed recoverable until an actual restore drill succeeds in your environment.
- `vasoolkaro_customer_wallet_ledger` is append-only (DB trigger); restoring must preserve it; `vasoolkaro_customer_audit_log` preserved.
- The central audit store is `audit_central` (`vasoolkaro_customer_audit_log`, `..._meta_log`, `..._masked_columns`, `..._alerts`, config tables, trigger functions/event trigger). Secrets are masked in audit payloads (`[REDACTED]`) but full non-secret row images remain sensitive. `pg_dump` includes it; after restore verify coverage has no non-`AUDITED` rows, default partition is empty, and run `python -m scripts.sync_audit_triggers` (as superuser for ownership/DDL trigger) and `python -m scripts.prune_retention` per schedule.
