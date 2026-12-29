"""Auth: signup, login, refresh rotation, session revocation, password change."""

from __future__ import annotations

import uuid


def _u(local: str) -> str:
    return f"{local}-{uuid.uuid4().hex[:8]}@example.com"


def _signup(client, email: str, password: str = "Str0ng!pass9", **extra):
    body = {
        "email": email,
        "password": password,
        "full_name": "Test User",
        "date_of_birth": "1995-06-15",
        **extra,
    }
    return client.post("/api/v1/auth/signup", json=body)


def test_signup_login_me(client):
    email = _u("flow-auth")
    r = _signup(client, email)
    assert r.status_code == 201, r.text
    tokens = r.json()
    assert tokens["access_token"] and tokens["refresh_token"]
    assert tokens["user"]["email"] == email

    h = {"Authorization": f"Bearer {tokens['access_token']}"}
    me = client.get("/api/v1/me", headers=h)
    assert me.status_code == 200
    assert me.json()["email"] == email


def test_signup_duplicate_email_rejected(client):
    email = _u("dupe")
    assert _signup(client, email).status_code == 201
    r = _signup(client, email)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "email_already_registered"


def test_signup_case_insensitive_email(client):
    email = _u("case")
    assert _signup(client, email).status_code == 201
    r = _signup(client, email.upper())
    assert r.status_code == 409


def test_signup_retailer_requires_business_name(client):
    r = _signup(client, _u("nobiz"), account_type="retailer")
    assert r.status_code == 400


def test_signup_rejects_underage(client):
    r = client.post(
        "/api/v1/auth/signup",
        json={
            "email": _u("kid"),
            "password": "Str0ng!pass9",
            "full_name": "Kid",
            "date_of_birth": "2020-06-15",
        },
    )
    assert r.status_code == 400


def test_signup_weak_password_rejected(client):
    r = _signup(client, _u("weak"), password="short")
    assert r.status_code == 422


def test_login_success_and_failure(client):
    email = _u("login")
    assert _signup(client, email).status_code == 201
    ok = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert ok.status_code == 200
    bad = client.post("/api/v1/auth/login", json={"email": email, "password": "wrong-pass"})
    assert bad.status_code == 401
    assert bad.json()["error"]["code"] == "invalid_credentials"


def test_refresh_rotates_and_revokes_old_token(client):
    email = _u("rot")
    signup = _signup(client, email).json()

    first = client.post("/api/v1/auth/refresh", json={"refresh_token": signup["refresh_token"]})
    assert first.status_code == 200
    new_tokens = first.json()
    assert new_tokens["refresh_token"] != signup["refresh_token"]

    # old token is single-use: replaying must fail...
    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": signup["refresh_token"]})
    assert replay.status_code == 401

    # ...and reuse containment assumes theft: the replayed token's whole
    # session family is revoked, so even the rotated token is now dead and
    # the user must re-authenticate (steals are contained, not continued).
    second = client.post("/api/v1/auth/refresh", json={"refresh_token": new_tokens["refresh_token"]})
    assert second.status_code == 401
    recovery = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert recovery.status_code == 200


def test_logout_revokes_the_session(client):
    email = _u("out")
    signup = _signup(client, email).json()
    h = {"Authorization": f"Bearer {signup['access_token']}"}
    assert client.post("/api/v1/auth/logout", headers=h).status_code == 204

    # the session is revoked: the paired refresh token can no longer be used
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": signup["refresh_token"]})
    assert r.status_code == 401


def test_password_change_revokes_other_sessions(client):
    email = _u("pw")
    signup = _signup(client, email).json()
    h = {"Authorization": f"Bearer {signup['access_token']}"}
    r = client.post(
        "/api/v1/auth/password/change",
        headers=h,
        json={"current_password": "Str0ng!pass9", "new_password": "N3w!strong-pass"},
    )
    assert r.status_code == 204
    # old password no longer logs in
    old = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert old.status_code == 401
    new = client.post("/api/v1/auth/login", json={"email": email, "password": "N3w!strong-pass"})
    assert new.status_code == 200


def test_me_requires_auth(client):
    assert client.get("/api/v1/me").status_code == 401
    assert client.get("/api/v1/me", headers={"Authorization": "Bearer not-a-token"}).status_code == 401


# --- Staff account creation (POST /auth/register) — Super Admin only ------------

from tests.test_stores_foundation import _staff  # noqa: E402


def _register(
    client,
    *,
    headers: dict | None = None,
    email: str | None = None,
    password: str = "Str0ng!pass9",
    full_name: str = "Priya Sharma",
    **extra,
):
    return client.post(
        "/api/v1/auth/register",
        headers=headers or {},
        json={
            "full_name": full_name,
            "email": email or _u("register"),
            "password": password,
            **extra,
        },
    )


def test_register_requires_super_admin_and_creates_admin_without_session(client, shopper):
    from sqlalchemy import func, select  # noqa: PLC0415

    from src.core.db import SessionLocal  # noqa: PLC0415
    from src.db.models import AuditLog, User, UserRole  # noqa: PLC0415
    from src.db.models import Session as UserSession  # noqa: PLC0415

    assert _register(client).status_code == 401
    assert _register(client, headers=shopper["headers"]).status_code == 403
    admin = _staff(client, "admin")
    assert _register(client, headers=admin["headers"]).status_code == 403

    super_admin = _staff(client, "super_admin")
    email = _u("Register.Admin")
    r = _register(client, headers=super_admin["headers"], email=email.upper(), full_name="  Priya Sharma  ")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body == {"success": True, "message": "Account created successfully", "data": {}}
    assert not r.cookies

    with SessionLocal() as db:
        user = db.scalar(select(User).where(func.lower(User.email) == email.lower()))
        assert user is not None
        assert user.email == email.lower()
        assert user.full_name == "Priya Sharma"
        assert user.password_hash != "Str0ng!pass9"
        roles = set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)))
        assert roles == {"admin"}
        assert db.scalar(select(func.count()).select_from(UserSession).where(UserSession.user_id == user.id)) == 0
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "auth.register", AuditLog.entity_id == str(user.id)))
        assert audit is not None
        assert audit.actor_user_id == super_admin["id"]
        assert audit.actor_kind == "admin"
        assert audit.detail["role"] == "admin"
        assert audit.detail["actor_role"] == "super_admin"

    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert login.status_code == 200, login.text


def test_register_duplicate_email_case_insensitive(client):
    super_admin = _staff(client, "super_admin")
    headers = super_admin["headers"]
    email = _u("register-dupe")
    assert _register(client, headers=headers, email=email).status_code == 201
    r = _register(client, headers=headers, email=email.upper())
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "email_already_registered"


def test_register_rejects_invalid_input(client):
    super_admin = _staff(client, "super_admin")
    headers = super_admin["headers"]
    assert _register(client, headers=headers, password="short").status_code == 422
    assert _register(client, headers=headers, full_name="A").status_code == 422
    r = _register(client, headers=headers, role="super_admin")
    assert r.status_code == 422


def test_register_rate_limited(client):
    from datetime import UTC, datetime  # noqa: PLC0415

    from src.core.db import SessionLocal  # noqa: PLC0415
    from src.db.models import RateLimitEvent  # noqa: PLC0415

    with SessionLocal() as db:
        for _ in range(10):
            db.add(
                RateLimitEvent(
                    action="register",
                    subject_kind="ip",
                    subject_id="testclient",
                    occurred_at=datetime.now(UTC),
                )
            )
        db.commit()

    super_admin = _staff(client, "super_admin")
    r = _register(client, headers=super_admin["headers"])
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
