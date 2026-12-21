"""Store authorization: super admins are global, admins need an assignment."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.auth.dependencies import require_roles
from src.core.db import get_db
from src.core.errors import Forbidden, NotFound
from src.db.models import AdminStoreAssignment, Store, StoreAccessHistory, User, UserRole

AdminUserDep = Annotated[User, Depends(require_roles("admin", "super_admin"))]
SuperAdminDep = Annotated[User, Depends(require_roles("super_admin"))]


def is_super_admin(db: Session, user: User) -> bool:
    return bool(db.scalar(select(UserRole.role).where(UserRole.user_id == user.id, UserRole.role == "super_admin").limit(1)))


def accessible_store_ids(db: Session, user: User) -> list[uuid.UUID] | None:
    """All store ids for super admins; assigned ids for admins; never None for admins."""
    if is_super_admin(db, user):
        return None
    return list(db.scalars(select(AdminStoreAssignment.store_id).where(AdminStoreAssignment.admin_id == user.id)).all())


def store_scope(
    store_id: uuid.UUID,
    user: User = Depends(require_roles("admin", "super_admin")),
    db: Session = Depends(get_db),
) -> Store:
    """Resolve a store from the path and enforce caller role + scope.

    Regular users are rejected with 403 before store existence is checked.
    Out-of-scope *existing* stores return 403 (never 404, which would leak existence).
    Nonexistent stores return 404.
    """
    store = db.get(Store, store_id)
    if store is None:
        raise NotFound("Store not found.")
    if not is_super_admin(db, user):
        assignment = db.get(AdminStoreAssignment, (user.id, store.id))
        if assignment is None:
            raise Forbidden("You do not have permission to access this store.")
    return store


StoreScopeDep = Annotated[Store, Depends(store_scope)]


def record_store_access(db: Session, store_id: uuid.UUID, user_id: uuid.UUID) -> None:
    """Best-effort access event for firstAccess/lastAccess/visits reporting."""
    db.add(StoreAccessHistory(store_id=store_id, user_id=user_id))
    db.flush()
