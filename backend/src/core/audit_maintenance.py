"""Lightweight audit partition maintenance for application startup.

PostgreSQL triggers cannot create partitions per insert safely, so the API
rolls the monthly partition horizon forward at startup (once per UTC day per
process). ``scripts/sync_audit_triggers.py`` provides the scheduled/ops path.
Rows reaching the default partition are recorded in
``audit_central.vasoolkaro_customer_audit_alerts`` by a trigger and flagged by
the sync script.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from threading import Lock

from sqlalchemy import text

from src.core.db import engine

logger = logging.getLogger("vasoolkaro.audit")
_lock = Lock()
_last_ensured_on: date | None = None


def ensure_audit_partitions(*, force: bool = False, months: int = 12) -> bool:
    """Create upcoming monthly audit partitions if needed.

    Safe to call repeatedly; failures are logged by type only and never block
    application startup (the default partition still catches writes).
    """
    global _last_ensured_on
    today = datetime.now(UTC).date()
    if not force and _last_ensured_on == today:
        return True
    with _lock:
        if not force and _last_ensured_on == today:
            return True
        try:
            with engine.begin() as conn:
                conn.execute(text("SELECT audit_central.create_partitions(:months)"), {"months": months})
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "audit partition maintenance failed",
                extra={"error_type": type(exc).__name__},
            )
            return False
        _last_ensured_on = today
        return True
