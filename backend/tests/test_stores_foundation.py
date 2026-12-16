"""Foundation for store-level access: tables, scope checks, aliases, assignments."""

from __future__ import annotations

import uuid as _uuid

from sqlalchemy import select

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.db.models import AdminStoreAssignment, Store, StoreAccessHistory, UserRole


def _staff(client, role: str = "admin"):
    email = f"{role}-{_uuid.uuid4().hex[:10]}@test.vasoolkaro"
    with SessionLocal() as db:
        user, _session, _raw = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name="Staff Member",
            account_type="shopper",
            business_name=None,
            date_of_birth=None,
        )
        db.add(UserRole(user_id=user.id, role=role))
        db.commit()
        uid = user.id
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert login.status_code == 200, login.text
    return {"headers": {"Authorization": f"Bearer {login.json()['access_token']}"}, "id": uid, "email": email}


def _store(name: str, location: str = "Delhi") -> _uuid.UUID:
    store_id = _uuid.uuid4()
    with SessionLocal() as db:
        db.add(Store(id=store_id, name=name, location=location))
        db.commit()
    return store_id


def _assign(admin_id: _uuid.UUID, store_id: _uuid.UUID) -> None:
    with SessionLocal() as db:
        db.add(AdminStoreAssignment(admin_id=admin_id, store_id=store_id))
        db.commit()


def test_super_admin_sees_all_stores_admin_only_assigned(client):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")
    unassigned = _staff(client, "admin")
    first, second = _store("First Store"), _store("Second Store")
    _assign(admin["id"], first)

    all_stores = client.get("/api/v1/me/stores", headers=super_admin["headers"])
    assert all_stores.status_code == 200
    assert all_stores.json()["success"] is True
    assert {item["id"] for item in all_stores.json()["data"]["items"]} >= {str(first), str(second)}

    own = client.get("/api/v1/me/stores", headers=admin["headers"])
    assert {item["id"] for item in own.json()["data"]["items"]} == {str(first)}

    none = client.get("/api/v1/me/stores", headers=unassigned["headers"])
    assert none.json()["data"]["items"] == []


def test_store_scope_403_for_unassigned_404_for_missing(client):
    admin = _staff(client, "admin")
    store_id = _store("Scoped Store")

    outside = client.get(f"/api/v1/stores/{_uuid.uuid4()}", headers=admin["headers"])
    assert outside.status_code == 404
    assert outside.json()["error"]["code"] == "not_found"

    for path in (
        f"/api/v1/stores/{store_id}",
        f"/api/v1/stores/{store_id}/dashboard",
        f"/api/v1/stores/{store_id}/activity",
    ):
        denied = client.get(path, headers=admin["headers"])
        assert denied.status_code == 403, denied.text
        assert denied.json()["error"]["code"] == "FORBIDDEN"

    _assign(admin["id"], store_id)
    allowed = client.get(f"/api/v1/stores/{store_id}", headers=admin["headers"])
    assert allowed.status_code == 200
    with SessionLocal() as db:
        assert (
            db.scalar(
                select(StoreAccessHistory)
                .where(StoreAccessHistory.store_id == store_id, StoreAccessHistory.user_id == admin["id"])
                .limit(1)
            )
            is not None
        )


def test_store_dashboard_and_activity_contract(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Dashboard Store")
    dash = client.get(f"/api/v1/stores/{store_id}/dashboard", headers=super_admin["headers"])
    assert dash.status_code == 200
    data = dash.json()["data"]
    for key in (
        "metrics",
        "activitySeries",
        "cashbackGoal",
        "receiptBreakdown",
        "cashbackBreakdown",
        "offers",
        "recentActivity",
    ):
        assert key in data
    activity = client.get(f"/api/v1/stores/{store_id}/activity", headers=super_admin["headers"])
    assert activity.status_code == 200
    assert activity.json()["data"]["total"] == 0


def test_admin_store_assignment_endpoint_super_only(client):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")
    store_id = _store("Assignable Store")

    denied = client.put(
        f"/api/v1/super-admin/admin-team/{admin['id']}/stores",
        headers=admin["headers"],
        json={"store_ids": [str(store_id)]},
    )
    assert denied.status_code == 403

    done = client.put(
        f"/api/v1/super-admin/admin-team/{admin['id']}/stores",
        headers=super_admin["headers"],
        json={"store_ids": [str(store_id)]},
    )
    assert done.status_code == 200, done.text
    assert done.json()["data"]["store_ids"] == [str(store_id)]

    team = client.get("/api/v1/super-admin/admin-team", headers=super_admin["headers"]).json()["data"]["items"]
    member = next(item for item in team if item["id"] == str(admin["id"]))
    assert member["stores"] == [{"id": str(store_id), "name": "Assignable Store"}]


def test_password_recovery_aliases_are_live(client):
    forgot = client.post("/api/v1/auth/password/forgot", json={"email": "nobody@test.vasoolkaro"})
    assert forgot.status_code == 202
    reset = client.post(
        "/api/v1/auth/password/reset",
        json={"token": "invalid-token-too-short-but-long-enough-1234", "new_password": "Str0ng!pass9"},
    )
    assert reset.status_code in (400, 401), reset.text
