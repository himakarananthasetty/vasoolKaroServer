"""Account-level serialization for account deletion vs concurrent user writes.

Lock ordering (always acquire in this order; never reverse):
  1. payout row FOR UPDATE (if any) / receipt row FOR UPDATE (if any)
  2. account-level pg_advisory_xact_lock(hashtext('account:<user_id>'))
  3. per-resource advisory (e.g. payout:<user_id>) — request_payout takes
     payout: BEFORE account:; ordering there is payout -> account.
Every applicable writer then checks account deleted_at under the lock.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

ACCOUNT_LOCK_KEY = "account:{}"


def lock_account(db: Session, user_id: uuid.UUID | str) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": ACCOUNT_LOCK_KEY.format(str(user_id))})


def account_is_active(db: Session, user_id: uuid.UUID | str) -> bool:
    row = db.execute(
        text("SELECT 1 FROM vasoolkaro_customer_app_user WHERE id = :id AND deleted_at IS NULL"),
        {"id": str(user_id)},
    ).first()
    return row is not None
