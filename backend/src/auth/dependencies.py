"""Auth dependencies: resolve current user / roles from the bearer token."""

from __future__ import annotations

import uuid

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.db import get_db
from src.core.errors import Forbidden, InvalidCredentials, Unauthorized
from src.core.security import verify_access_token
from src.db.models import Session as UserSession
from src.db.models import User, UserRole

_bearer = HTTPBearer(auto_error=False)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        # Trust only the last hop appended by a trusted reverse proxy, not a
        # client-supplied first entry (anti-spoofing for IP rate limits).
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "0.0.0.0"


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> User:
    if credentials is None:
        raise Unauthorized()
    payload = verify_access_token(credentials.credentials)
    user = db.get(User, uuid.UUID(payload["sub"]))
    if user is None or user.deleted_at is not None:
        raise InvalidCredentials()
    if user.deactivated_at is not None:
        raise Forbidden("Account is deactivated.")
    # Access tokens carry the issuing session id; logout/other-session revocation
    # must cut off live access tokens too, not just the refresh token.
    sid = payload.get("sid")
    if sid is not None:
        session = db.get(UserSession, uuid.UUID(sid))
        if session is None or session.user_id != user.id or session.revoked_at is not None:
            raise Unauthorized()
    return user


def require_roles(*allowed: str):
    def checker(user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
        roles = db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all()
        if not any(r in allowed for r in roles):
            raise Forbidden()
        return user

    return checker


def get_user_session(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> UserSession:
    if credentials is None:
        raise Unauthorized()
    payload = verify_access_token(credentials.credentials)
    session = db.get(UserSession, uuid.UUID(payload.get("sid", "00000000-0000-0000-0000-000000000000")))
    if session is None or session.revoked_at is not None:
        raise Unauthorized()
    return session


def client_ip(request: Request) -> str:
    return _client_ip(request)
