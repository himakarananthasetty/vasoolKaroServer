#!/bin/sh
# Production deployment verification checklist (prints; does NOT claim success).
set -eu
BASE="${1:-http://localhost:8000}"
echo "== health =="; curl -fsS "$BASE/healthz"; echo
echo "== readiness =="; curl -fsS "$BASE/readyz"; echo
echo "== metrics =="; curl -fsS "$BASE/metrics" | head -20; echo
echo "Check manually: reverse proxy forwarded headers + trusted_proxy_hosts, TLS, HSTS, CSP, CORS allowlist,"
echo "JWT key rotation, cookie Secure/SameSite/HttpOnly, DB secrets, SMTP, VAPID, INTERNAL_SERVICE_TOKEN,"
echo "metrics scrape auth, pool sizing, graceful shutdown, alembic upgrade head, backup+restore drill."
