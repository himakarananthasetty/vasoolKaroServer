from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from src.core.config import get_settings

settings = get_settings()

engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout_seconds,
    pool_recycle=settings.db_pool_recycle_seconds,
    future=True,
    connect_args={"prepare_threshold": None, "connect_timeout": settings.db_connect_timeout_seconds},
)

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, future=True)


def set_audit_actor(db: Session, user_id: object | None) -> None:
    """Expose the authenticated actor to audit triggers for this transaction.

    The setting is transaction-local (``is_local=true``) and is read by the
    ``audit_central.capture`` trigger through ``current_setting('app.user_id')``.
    """
    value = "" if user_id is None else str(user_id)
    db.execute(text("SELECT set_config('app.user_id', :uid, true)"), {"uid": value})


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
