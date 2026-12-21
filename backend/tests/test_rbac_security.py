"""Strict RBAC escalation and super-admin boundary regression tests."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from src.core.db import SessionLocal
from src.db.models import AuditLog, User, UserRole
from tests.test_stores_foundation import _staff


def test_public_and_admin_cannot_register_staff_account(client, shopper):
    email = f"escalate-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    payload = {"full_name": "Escalate Admin", "email": email, "password": "Str0ng!pass9"}
    assert client.post("/api/v1/auth/register", json=payload).status_code == 401

    admin = _staff(client, "admin")
    denied = client.post("/api/v1/auth/register", headers=admin["headers"], json=payload)
    assert denied.status_code == 403
    denied_regular = client.post("/api/v1/auth/register", headers=shopper["headers"], json=payload)
    assert denied_regular.status_code == 403
    with SessionLocal() as db:
        assert db.scalar(select(User.id).where(User.email == email)) is None

    super_admin = _staff(client, "super_admin")
    allowed = client.post("/api/v1/auth/register", headers=super_admin["headers"], json=payload)
    assert allowed.status_code == 201, allowed.text
    with SessionLocal() as db:
        created = db.scalar(select(User).where(User.email == email))
        assert created is not None
        roles = set(db.scalars(select(UserRole.role).where(UserRole.user_id == created.id)).all())
        assert roles == {"admin"}
        audit = db.scalar(select(AuditLog).where(AuditLog.action == "auth.register", AuditLog.entity_id == str(created.id)))
        assert audit is not None
        assert audit.actor_user_id == super_admin["id"]
        assert audit.actor_kind == "admin"
        assert audit.detail["actor_role"] == "super_admin"


def test_public_signup_cannot_self_assign_privileged_fields(client):
    email = f"signup-escalate-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    rejected_type = client.post(
        "/api/v1/auth/signup",
        json={
            "email": email,
            "password": "Str0ng!pass9",
            "full_name": "Escalator",
            "account_type": "admin",
        },
    )
    assert rejected_type.status_code == 422
    rejected_extra = client.post(
        "/api/v1/auth/signup",
        json={
            "email": email,
            "password": "Str0ng!pass9",
            "full_name": "Escalator",
            "account_type": "shopper",
            "role": "super_admin",
            "admin_level": "super_admin",
        },
    )
    assert rejected_extra.status_code == 422
    assert client.get("/api/v1/admin/dashboard/overview").status_code == 401


def test_profile_and_admin_user_updates_cannot_change_roles(client, shopper):
    uid = shopper["user"]["id"]
    # Protected role fields are ignored by the profile allow-list and never applied.
    patched = client.patch(
        "/api/v1/me",
        headers=shopper["headers"],
        json={
            "full_name": "Still Shopper",
            "role": "super_admin",
            "admin_level": "super_admin",
            "account_type": "retailer",
            "is_admin": True,
        },
    )
    assert patched.status_code == 200
    assert patched.json()["account_type"] == "shopper"
    assert patched.json()["admin_level"] is None
    assert patched.json()["role"] != "super_admin"
    me = client.get("/api/v1/me", headers=shopper["headers"]).json()
    assert me["account_type"] == "shopper" and me["admin_level"] is None

    admin = _staff(client, "admin")
    forbidden = client.patch(
        f"/api/v1/admin/users/{uid}",
        headers=admin["headers"],
        json={"full_name": "Escalate", "role": "super_admin"},
    )
    assert forbidden.status_code == 422

    super_admin = _staff(client, "super_admin")
    strict = client.patch(
        f"/api/v1/admin/users/{uid}",
        headers=super_admin["headers"],
        json={"role": "admin"},
    )
    assert strict.status_code == 422
    with SessionLocal() as db:
        roles = set(db.scalars(select(UserRole.role).where(UserRole.user_id == uuid.UUID(uid))).all())
        assert roles == {"shopper"}


def test_admin_cannot_call_super_admin_only_customer_and_team_apis(client, shopper):
    admin = _staff(client, "admin")
    super_admin = _staff(client, "super_admin")
    for path in (
        "/api/v1/admin/audit-logs",
        f"/api/v1/admin/customers/{shopper['user']['id']}",
        f"/api/v1/admin/customers/{shopper['user']['id']}/merchant-breakdown",
        f"/api/v1/admin/customers/{shopper['user']['id']}/transactions",
        "/api/v1/super-admin/system/settings",
        "/api/v1/super-admin/admin-team",
    ):
        denied = client.get(path, headers=admin["headers"])
        assert denied.status_code == 403, (path, denied.status_code)
        allowed = client.get(path, headers=super_admin["headers"])
        assert allowed.status_code not in (401, 403), (path, allowed.status_code)

    # Admin can still call ordinary Admin APIs.
    assert client.get("/api/v1/admin/dashboard/overview", headers=admin["headers"]).status_code == 200
    assert client.get("/api/v1/admin/analytics/overview", headers=admin["headers"]).status_code == 200


def test_regular_user_cannot_call_admin_or_store_or_report_apis(client, shopper, retailer):
    for headers in (shopper["headers"], retailer["headers"]):
        for path in (
            "/api/v1/admin/dashboard/overview",
            "/api/v1/admin/users",
            "/api/v1/admin/analytics/overview",
            "/api/v1/admin/payouts",
            "/api/v1/admin/reports",
            "/api/v1/reports/overview",
            "/api/v1/stores",
            "/api/v1/me/stores",
            "/api/v1/super-admin/admin-team",
            "/api/v1/super-admin/system/settings",
        ):
            r = client.get(path, headers=headers)
            assert r.status_code == 403, (path, r.status_code)

    # Store endpoints reject regular users before existence/scope lookup.
    store_id = uuid.uuid4()
    for path in (
        f"/api/v1/stores/{store_id}",
        f"/api/v1/stores/{store_id}/dashboard",
        f"/api/v1/stores/{store_id}/users",
        f"/api/v1/stores/{store_id}/receipts",
        f"/api/v1/stores/{store_id}/cashback/summary",
    ):
        assert client.get(path, headers=shopper["headers"]).status_code == 403, path
