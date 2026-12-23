# Production deployment checklist

Repo does NOT verify your live environment. Run `scripts/verify_deployment.sh` + manual checks. Never claim an unexecuted check passed.

- Reverse proxy forwarded headers; `TRUSTED_PROXY_HOSTS`; never `*`.
- TLS termination; `Strict-Transport-Security`, `X-Content-Type-Options`, `CSP`, `X-Frame-Options`, `Referrer-Policy`.
- CORS explicit allowlist (not `*`) with credentials.
- `JWT_SECRET` strong; `JWT_SECRET_PREVIOUS` for rotation; `kid`; retire old key only after `ACCESS_TOKEN_TTL_SECONDS`+`REFRESH_TOKEN_TTL_SECONDS`. `JWT_ISSUER`/`JWT_AUDIENCE`.
- Cookie `Secure`,`HttpOnly`,`SameSite`, `vk_csrf`; CSRF on cookie mutations; Bearer unaffected.
- `INTERNAL_SERVICE_TOKEN`, `DATABASE_URL`, `EMAIL_SMTP_URL`, `PUSH_VAPID_*`, production checks; no dev defaults.
- `DB_POOL_SIZE`/`DB_MAX_OVERFLOW`/`DB_POOL_TIMEOUT_SECONDS`/`DB_POOL_RECYCLE_SECONDS`/`DB_CONNECT_TIMEOUT_SECONDS`.
- uvicorn `--proxy-headers`, `--timeout-graceful-shutdown`; `healthz`,`readyz`.
- `alembic upgrade head` before traffic; `scripts/verify_deployment.sh`.
- backup + restore drill (docs/backup-recovery.md).
- metrics scrape auth (docs/metrics.md); no secrets in logs.
- rate-limit pruning schedule (docs/rate-limit-cleanup.md).
- `audit_central` coverage 28/28 `AUDITED`; run migrations as superuser/CREATEROLE so `vasoolkaro_audit_owner` owns audit objects and app role is read/execute-only; run `python -m scripts.sync_audit_triggers` as superuser once + after every migration/monthly for DDL trigger, partitions and coverage; verify `audit_masked_columns` rules, no rows in `vasoolkaro_customer_audit_log_default`, recent `vasoolkaro_customer_audit_alerts` clear, append-only audit/meta tables; schedule `python -m scripts.prune_retention` daily (audit/meta/alerts 365d, sessions 30d, reset tokens 7d, rate-limit 7d); backup/restore audit schema with the database; treat non-secret full-row audit data as sensitive.
