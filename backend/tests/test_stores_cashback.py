"""Store cashback grant/revoke: idempotent, atomic, audited (spec section 15)."""

from __future__ import annotations

import uuid as _uuid

from sqlalchemy import select

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.db.models import AuditLog, CashbackTransaction, UserRole, WalletLedger
from tests.test_stores_foundation import _staff, _store


def _key() -> str:
    return f"grant-{_uuid.uuid4().hex[:16]}"


def test_grant_replay_and_revoke_are_atomic(client, shopper):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Cashback Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    key = _key()
    body = {"amountCents": 5000, "reason": "Goodwill credit", "idempotency_key": key}

    first = client.post(f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant", headers=super_admin["headers"], json=body)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["previousBalanceCents"] == 0
    assert data["balanceCents"] == 5000
    assert data["type"] == "grant"
    assert data["recipientType"] == "user"

    replay = client.post(f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant", headers=super_admin["headers"], json=body)
    assert replay.status_code == 200
    assert replay.json()["data"]["id"] == data["id"]

    balance = client.get(f"/api/v1/stores/{store_id}/users/{uid}/cashback/balance", headers=super_admin["headers"]).json()[
        "data"
    ]
    assert balance["availableCents"] == 5000

    revoke_key = _key()
    revoke = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 2500,
            "source_transaction_id": data["id"],
            "reason": "Duplicate cashback correction",
            "idempotency_key": revoke_key,
        },
    )
    assert revoke.status_code == 200, revoke.text
    assert revoke.json()["data"]["balanceCents"] == 2500

    replay_revoke = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 2500,
            "source_transaction_id": data["id"],
            "reason": "Duplicate cashback correction",
            "idempotency_key": revoke_key,
        },
    )
    assert replay_revoke.json()["data"]["id"] == revoke.json()["data"]["id"]

    with SessionLocal() as db:
        txs = db.scalars(select(CashbackTransaction).where(CashbackTransaction.store_id == _uuid.UUID(str(store_id)))).all()
        assert len(txs) == 2
        assert db.query(WalletLedger).filter(WalletLedger.store_id == _uuid.UUID(str(store_id))).count() == 2
        assert db.query(AuditLog).filter(AuditLog.store_id == _uuid.UUID(str(store_id))).count() == 2

    summary = client.get(f"/api/v1/stores/{store_id}/cashback/summary", headers=super_admin["headers"]).json()["data"]
    assert summary["totalIssuedCents"] == 5000
    assert summary["revokedCents"] == 2500
    assert summary["availableCents"] == 2500

    ledger = client.get(f"/api/v1/stores/{store_id}/cashback/transactions", headers=super_admin["headers"]).json()["data"]
    assert ledger["total"] == 2


def test_cashback_validation_and_scope(client, shopper, retailer):
    admin = _staff(client, "admin")
    super_admin = _staff(client, "super_admin")
    store_id = _store("Restricted Cashback Store")
    uid = _uuid.UUID(shopper["user"]["id"])

    denied = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=admin["headers"],
        json={"amountCents": 5000, "reason": "Goodwill credit", "idempotency_key": _key()},
    )
    assert denied.status_code == 403

    invalid = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 5000, "reason": "x", "idempotency_key": _key()},
    )
    assert invalid.status_code == 422

    retailer_id = _uuid.UUID(retailer["user"]["id"])
    granted = client.post(
        f"/api/v1/stores/{store_id}/retailers/{retailer_id}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 1000, "reason": "Retailer goodwill", "idempotency_key": _key()},
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["data"]["recipientType"] == "retailer"

    revoke_too_much = client.post(
        f"/api/v1/stores/{store_id}/retailers/{retailer_id}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 9000,
            "source_transaction_id": granted.json()["data"]["id"],
            "reason": "Too large reversal",
            "idempotency_key": _key(),
        },
    )
    assert revoke_too_much.status_code in (400, 409, 422)


def test_idempotency_key_conflict_with_different_payload(client, shopper):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Idempotency Conflict Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    key = _key()
    first = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 5000, "reason": "Goodwill credit", "idempotency_key": key},
    )
    assert first.status_code == 200, first.text

    conflict = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 6000, "reason": "Goodwill credit", "idempotency_key": key},
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["success"] is False


def test_cookie_session_mutation_requires_csrf_header(client):
    email = f"super-{_uuid.uuid4().hex[:10]}@test.vasoolkaro"
    with SessionLocal() as db:
        user, _session, _raw = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name="CSRF Staff",
            account_type="shopper",
            business_name=None,
            date_of_birth=None,
        )
        db.add(UserRole(user_id=user.id, role="super_admin"))
        db.commit()
        uid = user.id
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert login.status_code == 200, login.text
    csrf = client.cookies.get("vk_csrf")
    assert csrf
    store_id = _store("CSRF Store")

    denied = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        json={"amountCents": 5000, "reason": "Cookie auth credit", "idempotency_key": _key()},
    )
    assert denied.status_code == 403, denied.text
    assert denied.json()["success"] is False

    allowed = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers={"X-CSRF-Token": csrf},
        json={"amountCents": 5000, "reason": "Cookie auth credit", "idempotency_key": _key()},
    )
    assert allowed.status_code == 200, allowed.text
