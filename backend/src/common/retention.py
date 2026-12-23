"""Retention cleanup for operational and audit data.

All windows are configurable via ``Settings`` and validated to be >= 1 day.
Callers own the transaction and commit/rollback. Application tables keep their
normal audit triggers; deletions inside ``audit_central`` go through the
SECURITY DEFINER ``audit_central.prune_audit`` function so the application role
never needs direct DELETE/UPDATE/TRUNCATE privileges on audit tables.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, or_, text
from sqlalchemy.orm import Session

from src.common.rate_limit import prune_rate_limit_events
from src.core.config import Settings, get_settings
from src.db.models import PasswordResetToken
from src.db.models import Session as UserSession


def _require_days(name: str, value: int) -> None:
    if value < 1:
        raise ValueError(f"{name} must be >= 1 day")


def prune_audit_trail(
    db: Session,
    *,
    audit_retention_days: int,
    meta_retention_days: int,
    alert_retention_days: int,
) -> dict[str, int]:
    _require_days("audit_retention_days", audit_retention_days)
    _require_days("meta_retention_days", meta_retention_days)
    _require_days("alert_retention_days", alert_retention_days)
    row = db.execute(
        text(
            "SELECT audit_log_deleted, meta_log_deleted, alerts_deleted "
            "FROM audit_central.prune_audit(:audit_days, :meta_days, :alert_days)"
        ),
        {
            "audit_days": audit_retention_days,
            "meta_days": meta_retention_days,
            "alert_days": alert_retention_days,
        },
    ).one()
    return {
        "audit_log_deleted": int(row[0]),
        "meta_log_deleted": int(row[1]),
        "alerts_deleted": int(row[2]),
    }


def prune_expired_sessions(db: Session, *, retention_days: int) -> int:
    _require_days("session_retention_days", retention_days)
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    res = db.execute(
        delete(UserSession).where(
            or_(UserSession.expires_at < cutoff, UserSession.revoked_at < cutoff)
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)


def prune_expired_password_reset_tokens(db: Session, *, retention_days: int) -> int:
    _require_days("password_reset_token_retention_days", retention_days)
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    res = db.execute(
        delete(PasswordResetToken).where(
            or_(PasswordResetToken.expires_at < cutoff, PasswordResetToken.used_at < cutoff)
        )
    )
    return int(getattr(res, "rowcount", 0) or 0)


def run_retention(db: Session, settings: Settings | None = None) -> dict[str, int]:
    settings = settings or get_settings()
    result = prune_audit_trail(
        db,
        audit_retention_days=settings.audit_log_retention_days,
        meta_retention_days=settings.audit_meta_retention_days,
        alert_retention_days=settings.audit_alert_retention_days,
    )
    result["sessions_deleted"] = prune_expired_sessions(db, retention_days=settings.session_retention_days)
    result["password_reset_tokens_deleted"] = prune_expired_password_reset_tokens(
        db, retention_days=settings.password_reset_token_retention_days
    )
    result["rate_limit_events_deleted"] = prune_rate_limit_events(
        db, retention_seconds=settings.rate_limit_retention_seconds
    )
    return result
