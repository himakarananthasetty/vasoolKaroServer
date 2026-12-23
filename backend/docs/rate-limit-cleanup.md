# vasoolkaro_customer_rate_limit_events retention

- `src.common.rate_limit.prune_rate_limit_events(retention_seconds, batch_size)`. cutoff=`now-retention`. Never deletes events in active windows (retention >= largest `*_window_seconds`). Batched `DELETE ... LIMIT`. Idempotent. Concurrent pruners safe (row locks).
- `RATE_LIMIT_RETENTION_SECONDS` (default 7d). Index `idx_rle_occurred_at`. Physical table `vasoolkaro_customer_rate_limit_events`; every prune DELETE is also captured in `audit_central` (full-row audit; no exclusion). Also pruned opportunistically per action by `check_rate_limit`.
- Schedule `scripts/run_rate_limit_prune.py` hourly; monitor; retries safe.
