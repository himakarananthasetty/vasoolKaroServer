"""Section J: user management, account administration, platform cashback."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.db.models import (
    AdminCashbackTransaction,
    AdminStoreAssignment,
    AuditLog,
    Payout,
    PayoutEntry,
    User,
    UserRole,
    WalletLedger,
)
from tests.test_stores_foundation import _assign, _staff, _store


def _email(base: str = "managed") -> str:
    return f"{base}-{uuid.uuid4().hex[:10]}@test.vasoolkaro"


def _key() -> str:
    return f"key-{uuid.uuid4().hex[:16]}"


def _shopper_account(client) -> dict:
    email = _email("shopper")
    r = client.post(
        "/api/v1/auth/signup",
        json={
            "email": email,
            "password": "Str0ng!pass9",
            "full_name": "Managed Shopper",
            "account_type": "shopper",
        },
    )
    assert r.status_code == 201, r.text
    data = r.json()
    return {
        "id": data["user"]["id"],
        "email": email,
        "headers": {"Authorization": f"Bearer {data['access_token']}"},
    }


def _link_user_to_store(user_id: str, store_id: uuid.UUID, amount: int = 100) -> None:
    with SessionLocal() as db:
        db.add(
            WalletLedger(
                id=uuid.uuid4(),
                user_id=uuid.UUID(str(user_id)),
                store_id=store_id,
                entry_type="STORE_GRANT",
                amount_cents=amount,
                reference_key=f"link-{uuid.uuid4().hex}",
                description="store scope link",
            )
        )
        db.commit()


def test_list_users_stats_shape_search_and_validation(client):
    super_admin = _staff(client, "super_admin")
    shopper = _shopper_account(client)
    r = client.get("/api/v1/admin/users", headers=super_admin["headers"], params={"page_size": 100})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["success"] is True
    data = body["data"]
    assert {"stats", "items", "total"} <= set(data)
    assert {"total", "active", "blocked", "recently_registered", "with_balance"} <= set(data["stats"])
    item = next(i for i in data["items"] if i["id"] == shopper["id"])
    for key in (
        "id",
        "initials",
        "name",
        "phone",
        "email",
        "registered_at",
        "status",
        "transactions_count",
        "cashback_earned_cents",
        "balance_cents",
        "last_active_at",
        "tone",
    ):
        assert key in item
    assert item["status"] == "active"
    assert item["email"] == shopper["email"]

    searched = client.get(
        "/api/v1/admin/users",
        headers=super_admin["headers"],
        params={"search": shopper["email"], "sort_by": "name", "sort_order": "asc"},
    )
    assert searched.status_code == 200
    assert any(i["id"] == shopper["id"] for i in searched.json()["data"]["items"])

    bad = client.get(
        "/api/v1/admin/users", headers=super_admin["headers"], params={"sort_by": "bad_sort"}
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "validation_error"

    denied = client.get("/api/v1/admin/users", headers=shopper["headers"])
    assert denied.status_code == 403


def test_admin_list_and_detail_store_scope_and_staff_protection(client):
    admin = _staff(client, "admin")
    super_admin = _staff(client, "super_admin")
    store_id = _store("Scoped Users Store")
    _assign(admin["id"], store_id)
    linked = _shopper_account(client)
    unlinked = _shopper_account(client)
    _link_user_to_store(linked["id"], store_id)

    listed = client.get("/api/v1/admin/users", headers=admin["headers"], params={"page_size": 100})
    assert listed.status_code == 200, listed.text
    ids = {i["id"] for i in listed.json()["data"]["items"]}
    assert linked["id"] in ids
    assert unlinked["id"] not in ids
    assert str(super_admin["id"]) not in ids

    detail = client.get(f"/api/v1/admin/users/{linked['id']}", headers=admin["headers"])
    assert detail.status_code == 200, detail.text
    d = detail.json()["data"]
    assert d["activity"] is not None
    for key in (
        "total_transactions",
        "total_receipts",
        "approved_receipts",
        "rejected_receipts",
        "total_cashback_earned_cents",
        "total_cashback_redeemed_cents",
        "current_balance_cents",
        "last_login_at",
        "last_active_at",
        "creation_source",
        "recent_activity",
    ):
        assert key in d["activity"]
    assert d["activity"]["current_balance_cents"] == 100

    assert client.get(f"/api/v1/admin/users/{unlinked['id']}", headers=admin["headers"]).status_code == 404
    assert client.get(f"/api/v1/admin/users/{super_admin['id']}", headers=admin["headers"]).status_code == 404
    # Admin cannot manage staff accounts.
    assert (
        client.patch(
            f"/api/v1/admin/users/{super_admin['id']}/access",
            headers=admin["headers"],
            json={"status": "suspended", "reason": "No permission"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/v1/admin/users/{unlinked['id']}/cashback/grant",
            headers=admin["headers"],
            json={"amount_cents": 500, "reason": "Out of scope", "idempotency_key": _key()},
        ).status_code
        == 404
    )


def test_create_user_and_admin_accounts(client):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")

    email = _email("created")
    created = client.post(
        "/api/v1/admin/users",
        headers=admin["headers"],
        json={"full_name": "Created User", "email": email.upper(), "phone": "+919876543210"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["success"] is True
    assert body["data"]["email"] == email.lower()
    assert body["data"]["phone"] == "+919876543210"
    assert "password" not in created.text.lower()
    new_id = uuid.UUID(body["data"]["id"])
    with SessionLocal() as db:
        new_user = db.get(User, new_id)
        assert new_user is not None
        assert new_user.must_change_password is True
        assert new_user.phone_number == "+919876543210"

    duplicate = client.post(
        "/api/v1/admin/users",
        headers=super_admin["headers"],
        json={"full_name": "Created User", "email": email},
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["success"] is False

    store_id = _store("Admin Account Store")
    denied = client.post(
        "/api/v1/admin/admins",
        headers=admin["headers"],
        json={"full_name": "New Admin", "email": _email("admin"), "store_ids": [str(store_id)]},
    )
    assert denied.status_code == 403

    admin_email = _email("newadmin")
    made_admin = client.post(
        "/api/v1/admin/admins",
        headers=super_admin["headers"],
        json={
            "full_name": "New Admin",
            "email": admin_email,
            "password": "TempPass123",
            "store_ids": [str(store_id)],
        },
    )
    assert made_admin.status_code == 201, made_admin.text
    assert "TempPass123" not in made_admin.text
    admin_id = uuid.UUID(made_admin.json()["data"]["id"])
    with SessionLocal() as db:
        roles = set(db.scalars(select(UserRole.role).where(UserRole.user_id == admin_id)).all())
        assert roles == {"admin"}
        assignment = db.scalar(
            select(AdminStoreAssignment).where(
                AdminStoreAssignment.admin_id == admin_id, AdminStoreAssignment.store_id == store_id
            )
        )
        assert assignment is not None
        assert db.get(User, admin_id).must_change_password is False

    empty_stores = client.post(
        "/api/v1/admin/admins",
        headers=super_admin["headers"],
        json={"full_name": "No Store", "email": _email("nostore"), "store_ids": []},
    )
    assert empty_stores.status_code == 422
    unknown_store = client.post(
        "/api/v1/admin/admins",
        headers=super_admin["headers"],
        json={"full_name": "Bad Store", "email": _email("badstore"), "store_ids": [str(uuid.uuid4())]},
    )
    assert unknown_store.status_code in (400, 422)
    hidden_field = client.post(
        "/api/v1/admin/users",
        headers=super_admin["headers"],
        json={"full_name": "Bad Fields", "email": _email("badfield"), "role": "super_admin"},
    )
    assert hidden_field.status_code == 422


def test_patch_user_password_reset_and_access_suspension(client):
    super_admin = _staff(client, "super_admin")
    shopper = _shopper_account(client)
    uid = shopper["id"]

    patched = client.patch(
        f"/api/v1/admin/users/{uid}",
        headers=super_admin["headers"],
        json={"full_name": "Updated Name", "phone": "+911234567890"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["name"] == "Updated Name"
    assert patched.json()["data"]["phone"] == "+911234567890"

    new_password = "NewTemp123"
    reset = client.post(
        f"/api/v1/admin/users/{uid}/password/reset",
        headers=super_admin["headers"],
        json={"new_password": new_password},
    )
    assert reset.status_code == 200, reset.text
    assert new_password not in reset.text
    assert reset.json()["data"]["must_change_password"] is True
    # Old access token is invalidated by session revocation.
    assert client.get("/api/v1/me", headers=shopper["headers"]).status_code == 401
    login = client.post("/api/v1/auth/login", json={"email": shopper["email"], "password": new_password})
    assert login.status_code == 200, login.text
    assert login.json()["user"]["must_change_password"] is True
    fresh_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    missing_reason = client.patch(
        f"/api/v1/admin/users/{uid}/access",
        headers=super_admin["headers"],
        json={"status": "suspended"},
    )
    assert missing_reason.status_code == 400
    suspended = client.patch(
        f"/api/v1/admin/users/{uid}/access",
        headers=super_admin["headers"],
        json={"status": "suspended", "reason": "Chargeback investigation"},
    )
    assert suspended.status_code == 200, suspended.text
    assert suspended.json()["data"]["status"] == "suspended"
    assert client.get("/api/v1/me", headers=fresh_headers).status_code in (401, 403)
    blocked_login = client.post(
        "/api/v1/auth/login", json={"email": shopper["email"], "password": new_password}
    )
    assert blocked_login.status_code == 403

    # Restore requires no reason and allows login again.
    restored = client.patch(
        f"/api/v1/admin/users/{uid}/access",
        headers=super_admin["headers"],
        json={"status": "active"},
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["data"]["status"] == "active"
    assert client.post("/api/v1/auth/login", json={"email": shopper["email"], "password": new_password}).status_code == 200

    with SessionLocal() as db:
        actions = db.scalars(
            select(AuditLog.action)
            .where(AuditLog.entity_type == "user", AuditLog.entity_id == uid)
            .order_by(AuditLog.created_at.asc())
        ).all()
        assert "admin.user.password_reset" in actions
        assert "admin.user.access.suspend" in actions
        assert "admin.user.access.restore" in actions
        suspend_log = db.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "user",
                AuditLog.entity_id == uid,
                AuditLog.action == "admin.user.access.suspend",
            )
        )
        assert suspend_log is not None
        assert suspend_log.actor_user_id == super_admin["id"]
        assert suspend_log.detail["reason"] == "Chargeback investigation"
        assert suspend_log.detail["actor_role"] == "super_admin"
        assert suspend_log.detail["target_user_id"] == uid


def test_platform_cashback_grant_replay_revoke_history_and_audit(client):
    super_admin = _staff(client, "super_admin")
    shopper = _shopper_account(client)
    uid = shopper["id"]
    key = _key()
    body = {"amount_cents": 5000, "reason": "Goodwill credit", "idempotency_key": key}

    first = client.post(
        f"/api/v1/admin/users/{uid}/cashback/grant", headers=super_admin["headers"], json=body
    )
    assert first.status_code == 200, first.text
    tx = first.json()["data"]
    assert tx["type"] == "grant"
    assert tx["amountCents"] == 5000
    assert tx["balanceCents"] == 5000
    assert tx["previousBalanceCents"] == 0
    assert tx["recipientType"] == "user"

    replay = client.post(
        f"/api/v1/admin/users/{uid}/cashback/grant", headers=super_admin["headers"], json=body
    )
    assert replay.status_code == 200
    assert replay.json()["data"]["id"] == tx["id"]

    conflict = client.post(
        f"/api/v1/admin/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={**body, "amount_cents": 6000},
    )
    assert conflict.status_code == 409
    assert conflict.json()["success"] is False

    # Each admin's idempotency key scope is independent.
    other_super = _staff(client, "super_admin")
    other_tx = client.post(
        f"/api/v1/admin/users/{uid}/cashback/grant", headers=other_super["headers"], json=body
    )
    assert other_tx.status_code == 200
    assert other_tx.json()["data"]["id"] != tx["id"]
    assert other_tx.json()["data"]["balanceCents"] == 10000

    history = client.get(
        f"/api/v1/admin/users/{uid}/cashback/transactions",
        headers=super_admin["headers"],
        params={"search": "Goodwill"},
    )
    assert history.status_code == 200, history.text
    h = history.json()["data"]
    assert h["total"] >= 2
    assert all(i["type"] == "grant" for i in h["items"])

    revocable = client.get(
        f"/api/v1/admin/users/{uid}/cashback/transactions",
        headers=super_admin["headers"],
        params={"revocable": "true", "page_size": 100},
    ).json()["data"]
    grant_ids = {i["id"] for i in revocable["items"]}
    assert tx["id"] in grant_ids
    assert all(i["revocable"] is True for i in revocable["items"])

    revoke_key = _key()
    revoke_body = {
        "amount_cents": 2500,
        "reason": "Duplicate cashback correction",
        "idempotency_key": revoke_key,
        "source_transaction_id": tx["id"],
    }
    revoked = client.post(
        f"/api/v1/admin/users/{uid}/cashback/revoke", headers=super_admin["headers"], json=revoke_body
    )
    assert revoked.status_code == 200, revoked.text
    r = revoked.json()["data"]
    assert r["type"] == "revoke"
    assert r["amountCents"] == 2500
    assert r["balanceCents"] == 7500
    assert r["revocable"] is False

    replay_revoke = client.post(
        f"/api/v1/admin/users/{uid}/cashback/revoke", headers=super_admin["headers"], json=revoke_body
    )
    assert replay_revoke.status_code == 200
    assert replay_revoke.json()["data"]["id"] == r["id"]

    over = client.post(
        f"/api/v1/admin/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amount_cents": 3000,
            "reason": "Too much",
            "idempotency_key": _key(),
            "source_transaction_id": tx["id"],
        },
    )
    assert over.status_code in (400, 409, 422)

    detail = client.get(f"/api/v1/admin/users/{uid}", headers=super_admin["headers"]).json()["data"]
    assert detail["balance_cents"] == 7500
    assert detail["activity"]["total_cashback_earned_cents"] == 10000
    assert detail["activity"]["total_transactions"] >= 3

    with SessionLocal() as db:
        ledger_types = set(
            db.scalars(select(WalletLedger.entry_type).where(WalletLedger.user_id == uuid.UUID(uid))).all()
        )
        assert "ADMIN_GRANT" in ledger_types
        assert "ADMIN_REVOKE" in ledger_types
        tx_rows = db.scalars(
            select(AdminCashbackTransaction).where(AdminCashbackTransaction.recipient_id == uuid.UUID(uid))
        ).all()
        assert len(tx_rows) == 3
        grant_log = db.scalar(
            select(AuditLog).where(
                AuditLog.entity_type == "user",
                AuditLog.entity_id == uid,
                AuditLog.action == "admin.user.cashback.grant",
            )
        )
        assert grant_log is not None
        assert grant_log.detail["reason"] == "Goodwill credit"
        assert grant_log.detail["idempotency_key"] == key
        assert grant_log.detail["actor_role"] == "super_admin"
        assert grant_log.detail["target_user_id"] == uid
        assert grant_log.detail["amount_cents"] == 5000
        assert grant_log.detail["resulting_balance_cents"] == 5000


def test_platform_cashback_revoke_balance_floor_and_admin_scope(client):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")
    store_id = _store("Cashback Scope Store")
    _assign(admin["id"], store_id)
    in_scope = _shopper_account(client)
    out_scope = _shopper_account(client)
    _link_user_to_store(in_scope["id"], store_id)

    allowed = client.post(
        f"/api/v1/admin/users/{in_scope['id']}/cashback/grant",
        headers=admin["headers"],
        json={"amount_cents": 1000, "reason": "Store user credit", "idempotency_key": _key()},
    )
    assert allowed.status_code == 200, allowed.text
    grant_id = allowed.json()["data"]["id"]

    denied = client.post(
        f"/api/v1/admin/users/{out_scope['id']}/cashback/grant",
        headers=admin["headers"],
        json={"amount_cents": 1000, "reason": "Out of scope credit", "idempotency_key": _key()},
    )
    assert denied.status_code == 404

    # Reserve the available balance via a payout link; revocation must fail 409.
    uid = uuid.UUID(in_scope["id"])
    with SessionLocal() as db:
        ledger = db.scalar(
            select(WalletLedger).where(
                WalletLedger.user_id == uid, WalletLedger.entry_type == "ADMIN_GRANT"
            )
        )
        assert ledger is not None
        payout = Payout(
            id=uuid.uuid4(),
            user_id=uid,
            method="UPI",
            upi_id="user@upi",
            amount_cents=1000,
            status="REQUESTED",
            idempotency_key=_key(),
        )
        db.add(payout)
        db.flush()
        db.add(PayoutEntry(ledger_id=ledger.id, payout_id=payout.id))
        db.commit()

    blocked = client.post(
        f"/api/v1/admin/users/{in_scope['id']}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amount_cents": 500,
            "reason": "Balance floor test",
            "idempotency_key": _key(),
            "source_transaction_id": grant_id,
        },
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "REVOKED_INSUFFICIENT_BALANCE"


def test_new_mutation_requires_csrf_for_cookie_session(client):
    email = _email("csrf")
    with SessionLocal() as db:
        user, _session, _raw = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name="CSRF User",
            account_type="shopper",
            business_name=None,
            date_of_birth=None,
        )
        db.add(UserRole(user_id=user.id, role="super_admin"))
        db.commit()
        target_id = user.id
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert login.status_code == 200
    csrf = client.cookies.get("vk_csrf")
    assert csrf
    payload = {"amount_cents": 100, "reason": "Csrf check", "idempotency_key": _key()}
    denied = client.post(
        f"/api/v1/admin/users/{target_id}/cashback/grant", json=payload
    )
    assert denied.status_code == 403
    allowed = client.post(
        f"/api/v1/admin/users/{target_id}/cashback/grant",
        headers={"X-CSRF-Token": csrf},
        json=payload,
    )
    assert allowed.status_code == 200, allowed.text
