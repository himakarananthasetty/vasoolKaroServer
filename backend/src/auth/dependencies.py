"""Auth dependencies: resolve current user / roles from the bearer token."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.core.db import get_db, set_audit_actor
from src.core.errors import Forbidden, InvalidCredentials, TermsNotAccepted, TokenExpired, Unauthorized
from src.core.security import verify_access_token
from src.db.models import Session as UserSession
from src.db.models import User, UserRole

_bearer = HTTPBearer(auto_error=False)

# Cookie-session transport (additive; Bearer remains supported for existing clients).
SESSION_COOKIE = "vk_session"
ACCESS_COOKIE = "vk_access"
CSRF_COOKIE = "vk_csrf"
CSRF_HEADER = "x-csrf-token"


_TERMS_EXEMPT_EXACT = {
    "/api/v1/auth/login",
    "/api/v1/auth/logout",
    "/api/v1/auth/signup",
    "/api/v1/auth/refresh",
    "/api/v1/auth/password/forgot",
    "/api/v1/auth/password/recovery",
    "/api/v1/auth/password/reset",
    "/api/v1/auth/password/recovery/confirm",
}


def _terms_path_exempt(request: Request | None) -> bool:
    if request is None:
        return False
    path = request.url.path.rstrip("/") or "/"
    if path in _TERMS_EXEMPT_EXACT:
        return True
    return path == "/api/v1/terms" or path.startswith("/api/v1/terms/")


def _enforce_terms(db: Session, user: User, request: Request | None) -> None:
    if _terms_path_exempt(request):
        return
    from src.terms.service import user_must_accept_terms  # noqa: PLC0415

    if user_must_accept_terms(db, user):
        raise TermsNotAccepted()


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        # Trust only the last hop appended by a trusted reverse proxy, not a
        # client-supplied first entry (anti-spoofing for IP rate limits).
        return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "0.0.0.0"


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    request: Request = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
) -> User:
    # Bearer takes priority; otherwise accept a shared server-side session cookie.
    token: str | None = None
    if credentials is not None:
        token = credentials.credentials
    elif request is not None:
        token = request.cookies.get(SESSION_COOKIE) or request.cookies.get(ACCESS_COOKIE)
    if token is None:
        raise Unauthorized()
    payload = verify_access_token(token)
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
        if session.expires_at < datetime.now(UTC):
            # Retention sweeps run on a delay; an expired-but-unrevoked session
            # row must still be treated as logged out (fail closed).
            session.revoked_at = datetime.now(UTC)
            db.commit()
            raise TokenExpired()
    _enforce_terms(db, user, request)
    set_audit_actor(db, user.id)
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
    request: Request = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
) -> UserSession:
    token: str | None = None
    if credentials is not None:
        token = credentials.credentials
    elif request is not None:
        token = request.cookies.get(SESSION_COOKIE) or request.cookies.get(ACCESS_COOKIE)
    if token is None:
        raise Unauthorized()
    payload = verify_access_token(token)
    session = db.get(UserSession, uuid.UUID(payload.get("sid", "00000000-0000-0000-0000-000000000000")))
    if session is None or session.revoked_at is not None:
        raise Unauthorized()
    if session.expires_at < datetime.now(UTC):
        # Retention sweeps run on a delay; an expired-but-unrevoked session row
        # must still be treated as logged out (fail closed).
        from src.auth import service as auth_service  # noqa: PLC0415 (avoids import cycle)

        auth_service.revoke_expired_session(db, session)
        db.commit()
        raise TokenExpired()
    session_user = db.get(User, session.user_id)
    if session_user is not None:
        _enforce_terms(db, session_user, request)
    set_audit_actor(db, session.user_id)
    return session


def get_session_for_logout(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    request: Request = None,  # type: ignore[assignment]
    db: Session = Depends(get_db),
) -> UserSession | None:
    """Escape hatch for the setup/dead-end flow: logout must never trap the
    user. A validly signed but expired token revokes its session and logs
    out; an unknown/revoked token is treated as already logged out (return
    None) so the caller still clears cookies with a 204. Only a bad signature
    is rejected."""
    token: str | None = None
    if credentials is not None:
        token = credentials.credentials
    elif request is not None:
        token = request.cookies.get(SESSION_COOKIE) or request.cookies.get(ACCESS_COOKIE)
    if token is None:
        raise Unauthorized()
    payload = verify_access_token(token, allow_expired=True)
    session = db.get(UserSession, uuid.UUID(payload.get("sid", "00000000-0000-0000-0000-000000000000")))
    if session is None or session.revoked_at is not None:
        return None
    if session.expires_at < datetime.now(UTC):
        from src.auth import service as auth_service  # noqa: PLC0415 (avoids import cycle)

        auth_service.revoke_expired_session(db, session)
        db.commit()
        return session
    session_user = db.get(User, session.user_id)
    if session_user is not None:
        _enforce_terms(db, session_user, request)
    set_audit_actor(db, session.user_id)
    return session


def client_ip(request: Request) -> str:
    return _client_ip(request)


def check_csrf(request: Request | None) -> None:
    """Double-submit CSRF check for cookie-authenticated mutating requests.

    Bearer-token callers are not CSRF-vulnerable and are exempt. Cookie
    callers must send X-CSRF-Token matching the readable vk_csrf cookie.
    """
    if request is None:
        return
    if request.headers.get("authorization", "").lower().startswith("bearer"):
        return
    # Unauthenticated (no session cookie): let auth produce 401, don't mask it.
    has_session = request.cookies.get(SESSION_COOKIE) or request.cookies.get(ACCESS_COOKIE)
    if not has_session:
        return
    cookie_token = request.cookies.get(CSRF_COOKIE)
    header_token = request.headers.get(CSRF_HEADER)
    if not cookie_token or not header_token or cookie_token != header_token:
        raise Forbidden("CSRF token missing or invalid.")


def csrf_protect(request: Request) -> None:
    check_csrf(request)
