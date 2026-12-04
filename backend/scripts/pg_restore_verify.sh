#!/bin/sh
# Restore drill into a THROWAWAY database and verify; never run against prod.
set -eu
DUMP="${1:?usage: pg_restore_verify.sh <dump> <scratch-db-url>}"
SCRATCH="${2:?usage: pg_restore_verify.sh <dump> <scratch-db-url>}"
dropdb --if-exists "$(basename "$SCRATCH")" 2>/dev/null || true
createdb "$(basename "$SCRATCH")" 2>/dev/null || true
pg_restore --no-owner --no-acl --dbname="$SCRATCH" "$DUMP"
echo "restored to $SCRATCH; run alembic upgrade head + smoke queries + reconcile wallet totals"
