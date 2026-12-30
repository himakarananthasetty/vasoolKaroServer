from __future__ import annotations

import ipaddress

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.orm import Session

from src.auth import service
from src.auth.dependencies import client_ip, csrf_protect, get_session_for_logout, get_user_session, require_roles
from src.auth.schemas import (
    LoginIn,
    PasswordChangeIn,
    PasswordRecoveryConfirmIn,
    PasswordRecoveryIn,
    ProfileOut,
    RefreshIn,
    RegisterIn,
    SignupIn,
    TokenOut,
)
from src.common.email import send_recovery_email
from src.common.envelope import ok
from src.common.rate_limit import check_rate_limit
from src.core.db import get_db
from src.core.errors import RateLimited
from src.core.security import create_access_token_with_session
from src.db.models import Session as UserSession
from src.db.models import User
from src.terms import service as terms_service

router = APIRouter(prefix="/auth", tags=["auth"])


def _signup_platform(request: Request) -> str:
    header = (request.headers.get("x-platform") or "").strip().lower()
    if header in terms_service.PLATFORMS:
        return header
    agent = (request.headers.get("user-agent") or "").lower()
    if "android" in agent:
        return "android"
    if any(token in agent for token in ("iphone", "ipad", "ios", "darwin")):
        return "ios"
    return "web"


def _signup_ip(request: Request) -> str | None:
    try:
        return str(ipaddress.ip_address(client_ip(request)))
    except ValueError:
        return None


def _record_signup_terms(db: Session, user: User, terms_id, request: Request) -> None:
    terms_service.validate_signup_terms(
        db,
        user,
        terms_id,
        platform=_signup_platform(request),
        ip_address=_signup_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:500] or None,
    )


def _tokens(db: Session, user: User, session: UserSession, raw_refresh: str) -> TokenOut:
    access, ttl = create_access_token_with_session(str(user.id), user.account_type, session.id)
    return TokenOut(
        access_token=access,
        refresh_token=raw_refresh,
        expires_in=ttl,
        user=ProfileOut.model_validate(user),
    )


def _set_session_cookies(response: Response, access: str) -> None:
    """Shared server-side session cookie (HttpOnly, SameSite=Lax, Secure in prod)
    + readable CSRF double-submit cookie. Bearer tokens still returned in body."""
    import secrets  # noqa: PLC0415

    from src.auth.dependencies import ACCESS_COOKIE, CSRF_COOKIE, SESSION_COOKIE  # noqa: PLC0415
    from src.core.config import get_settings  # noqa: PLC0415

    secure = get_settings().environment == "production"
    response.set_cookie(SESSION_COOKIE, access, httponly=True, samesite="lax", secure=secure, path="/")
    response.set_cookie(ACCESS_COOKIE, access, httponly=True, samesite="lax", secure=secure, path="/")
    response.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(24), httponly=False, samesite="lax", secure=secure, path="/")


@router.post("/signup", response_model=TokenOut, status_code=201)
def signup(body: SignupIn, request: Request, db: Session = Depends(get_db)):
    check_rate_limit(
        db,
        action="signup",
        subject_kind="ip",
        subject_id=client_ip(request),
        limit=10,
        window_seconds=3600,
    )
    user, session, raw_refresh = service.register_user(
        db,
        email=body.email,
        password=body.password,
        full_name=body.full_name,
        account_type=body.account_type,
        business_name=body.business_name,
        date_of_birth=body.date_of_birth,
    )
    _record_signup_terms(db, user, body.terms_id, request)
    db.commit()
    return _tokens(db, user, session, raw_refresh)


@router.post("/register", status_code=201, dependencies=[Depends(csrf_protect)])
def register(
    body: RegisterIn,
    request: Request,
    user: User = Depends(require_roles("super_admin")),
    db: Session = Depends(get_db),
):
    """Super-Admin-only staff account creation (strict RBAC).

    Creates an ``admin`` staff account without a session; the dashboard sends
    the user to the sign-in screen. Returns the standard envelope. Public
    anonymous self-registration is never permitted to mint an admin account.
    """
    check_rate_limit(
        db,
        action="register",
        subject_kind="ip",
        subject_id=client_ip(request),
        limit=10,
        window_seconds=900,
        error_factory=lambda wait: RateLimited("Too many registration attempts.", retry_after_seconds=wait),
    )
    created = service.register_staff(db, email=body.email, password=body.password, full_name=body.full_name, actor=user)
    _record_signup_terms(db, created, body.terms_id, request)
    db.commit()
    return ok({}, message="Account created successfully")


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    ip = client_ip(request)
    check_rate_limit(
        db,
        action="login",
        subject_kind="ip",
        subject_id=ip,
        limit=10,
        window_seconds=900,
        error_factory=lambda wait: RateLimited("Too many login attempts.", retry_after_seconds=wait),
    )
    # Persist the rate-limit event before credentials are checked: a failed
    # login rolls the request transaction back, which would otherwise erase
    # the event and silently disable brute-force throttling.
    db.commit()
    try:
        user, session, raw_refresh = service.login(db, body.email, body.password)
    except Exception:
        from src.core import metrics  # noqa: PLC0415

        metrics.inc("login_failures_total")
        raise
    db.commit()
    tokens = _tokens(db, user, session, raw_refresh)
    _set_session_cookies(response, tokens.access_token)
    return tokens


@router.post("/refresh", response_model=TokenOut)
def refresh(body: RefreshIn, response: Response, db: Session = Depends(get_db)):
    user, session, raw_refresh = service.rotate_refresh_token(db, body.refresh_token)
    db.commit()
    tokens = _tokens(db, user, session, raw_refresh)
    _set_session_cookies(response, tokens.access_token)
    return tokens


@router.post("/logout", status_code=204, dependencies=[Depends(csrf_protect)])
def logout(
    response: Response,
    session: UserSession | None = Depends(get_session_for_logout),
    db: Session = Depends(get_db),
):
    if session is not None:
        service.revoke_session(db, session.id)
        db.commit()
    from src.auth.dependencies import ACCESS_COOKIE, CSRF_COOKIE, SESSION_COOKIE  # noqa: PLC0415

    for name in (SESSION_COOKIE, ACCESS_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, path="/")


@router.post("/logout-other-sessions")
def logout_other_sessions(
    session: UserSession = Depends(get_user_session),
    db: Session = Depends(get_db),
):
    revoked = service.revoke_all_other_sessions(db, session.user_id, session.id)
    db.commit()
    return {"revoked": revoked}


@router.post("/password/change", status_code=204)
def password_change(
    body: PasswordChangeIn,
    session: UserSession = Depends(get_user_session),
    db: Session = Depends(get_db),
):
    user = db.get(User, session.user_id)
    assert user is not None
    service.change_password(db, user, body.current_password, body.new_password)
    service.revoke_all_other_sessions(db, user.id, session.id)
    db.commit()


@router.post("/password/forgot", status_code=202)
@router.post("/password/recovery", status_code=202)
def password_recovery(body: PasswordRecoveryIn, request: Request, db: Session = Depends(get_db)):
    check_rate_limit(
        db,
        action="password_recovery",
        subject_kind="ip",
        subject_id=client_ip(request),
        limit=5,
        window_seconds=3600,
    )
    raw = service.request_password_reset(db, body.email)
    db.commit()
    # Email sending is a pluggable adapter; in dev the token is logged, not returned.
    # SMTP runs inside the request today; a hung server must not hold the worker
    # forever (bounded socket timeout) and an outage must answer 202 with the
    # token already persisted, not a 500 (the user can still retry calmly).
    import socket  # noqa: PLC0415

    from src.core.config import get_settings  # noqa: PLC0415

    old_timeout = socket.getdefaulttimeout()
    try:
        socket.setdefaulttimeout(get_settings().smtp_send_timeout_seconds)
        send_recovery_email(body.email, raw)
    except Exception:  # noqa: BLE001
        import logging  # noqa: PLC0415

        logging.getLogger("vasoolkaro.email").warning(
            "recovery email send failed", extra={"error_type": type(Exception).__name__}
        )
    finally:
        socket.setdefaulttimeout(old_timeout)
    return {"ok": True}


@router.post("/password/reset", status_code=204)
@router.post("/password/recovery/confirm", status_code=204)
def password_recovery_confirm(body: PasswordRecoveryConfirmIn, db: Session = Depends(get_db)):
    service.confirm_password_reset(db, body.token, body.new_password)
    db.commit()
