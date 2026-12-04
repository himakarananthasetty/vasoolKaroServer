# Load testing

`scripts/load_test.py --base-url ... --token <jwt> --concurrency N --duration S [--scenario ...]`.
Scenarios: me, offers, wallet_balance, admin_dashboard, admin_customers. Records requests/rps, error rate, p50/p95/p99, mean. Real measurements only; no synthetic production claims. Requires running app + seeded data + admin token for admin scenarios. k6 external optional. NOT run at production scale here.
