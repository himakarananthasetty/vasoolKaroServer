# Metrics

`GET /metrics` Prometheus text. Process-local counters in `src.core.metrics`.

- `auth_failures_total{kind}`, `csrf_failures_total`, `payout_failures_total{code}`, each with `worker`.
- Multi-worker: scrape EVERY worker exactly once; Prometheus sums; `worker` label prevents double counting; not a cross-process aggregate. No Redis added absent requirement.
- `receipt_review_queue` metric NOT implemented. Protect `/metrics` scrape in production. No PII/financial values.
- request id `X-Request-ID`; structured JSON logs; no JWT/cookie/password/SQL-in-logs.
