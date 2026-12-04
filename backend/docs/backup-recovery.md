# PostgreSQL backup & recovery

- `scripts/pg_backup.sh` -> `pg_dump --format=custom`. Consistent snapshot; store encrypted, off-host, retention per policy.
- RPO/RTO are operator decisions; PITR (WAL archiving) if sub-backup-window recovery needed.
- `scripts/pg_restore_verify.sh` -> restore into a THROWAWAY scratch DB, `alembic upgrade head`, smoke queries, reconcile wallet totals.
- NOT claimed recoverable until an actual restore drill succeeds in your environment.
- `wallet_ledger` is append-only (DB trigger); restoring must preserve it; `audit_log` preserved.
