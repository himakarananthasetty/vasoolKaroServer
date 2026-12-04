#!/bin/sh
# Consistent PostgreSQL backup. Requires pg_dump. Store output encrypted off-host.
set -eu
DB="${DATABASE_URL:?set DATABASE_URL}"
OUT="${1:-backup-$(date -u +%Y%m%dT%H%M%SZ).dump}"
pg_dump --format=custom --no-owner --no-acl "$DB" -f "$OUT"
echo "wrote $OUT"
