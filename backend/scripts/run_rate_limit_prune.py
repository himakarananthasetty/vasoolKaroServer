"""Scheduled rate-limit retention sweep. Run periodically (e.g. hourly).

Uses src.common.rate_limit.prune_rate_limit_events with configured retention;
never deletes events inside active windows. Idempotent.
"""

from __future__ import annotations

from src.common.rate_limit import prune_rate_limit_events
from src.core.config import get_settings
from src.core.db import SessionLocal


def main() -> int:
    s = get_settings()
    retention = s.rate_limit_retention_seconds
    with SessionLocal() as db:
        removed = prune_rate_limit_events(db, retention_seconds=retention, batch_size=5000)
        db.commit()
    print(f"pruned {removed} rate_limit_events (retention={retention}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
