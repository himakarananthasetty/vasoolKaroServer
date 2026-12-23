"""Delete data past its configured retention window.

Run daily (cron/ops scheduler) from ``backend/``:

    python -m scripts.prune_retention

Windows: AUDIT_LOG_RETENTION_DAYS (365), AUDIT_META_RETENTION_DAYS (365),
AUDIT_ALERT_RETENTION_DAYS (365), SESSION_RETENTION_DAYS (30),
PASSWORD_RESET_TOKEN_RETENTION_DAYS (7), RATE_LIMIT_RETENTION_SECONDS (7 days).
Audit/maintenance deletion uses ``audit_central.prune_audit`` (SECURITY
DEFINER) so the application role does not need direct audit-table DELETE.
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.append(str(BACKEND_DIR))

from src.common.retention import run_retention  # noqa: E402
from src.core.db import SessionLocal  # noqa: E402


def main() -> int:
    with SessionLocal() as db:
        try:
            result = run_retention(db)
            db.commit()
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            print(f"retention failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    print("retention complete: " + ", ".join(f"{key}={value}" for key, value in sorted(result.items())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
