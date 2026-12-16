"""Store user lists, access history and per-user cashback (spec section 14)."""

from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime

from src.core.db import SessionLocal
from src.db.models import Receipt, WalletLedger
from tests.test_stores_foundation import _assign, _staff, _store


def _seed_store_data(store_id: _uuid.UUID, user_id: _uuid.UUID, offer_id: _uuid.UUID) -> None:
    with SessionLocal() as db:
        receipt = Receipt(
            id=_uuid.uuid4(),
            user_id=user_id,
            offer_id=offer_id,
            store_id=store_id,
            merchant_name="Test Stores",
            purchase_date=datetime.now(UTC).date(),
            total_cents=30000,
            receipt_number=f"STORE-{_uuid.uuid4().hex[:8]}",
            fingerprint=_uuid.uuid4().hex,
            status="APPROVED",
            cashback_cents=5000,
            submitted_at=datetime.now(UTC),
            decided_at=datetime.now(UTC),
        )
        db.add(receipt)
        db.add(
            WalletLedger(
                id=_uuid.uuid4(),
                user_id=user_id,
                store_id=store_id,
                entry_type="RECEIPT_CASHBACK",
                amount_cents=5000,
                source_id=receipt.id,
                reference_key=f"receipt:{receipt.id}",
                description="Test Stores cashback",
            )
        )
        db.commit()


def test_store_users_and_related_views(client, shopper, offer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Users Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    _seed_store_data(store_id, uid, _uuid.UUID(offer["id"]))

    users = client.get(f"/api/v1/stores/{store_id}/users", headers=super_admin["headers"])
    assert users.status_code == 200, users.text
    item = next(i for i in users.json()["data"]["items"] if i["id"] == str(uid))
    assert item["relation"] == "registered"
    assert item["receipts"] == 1
    assert item["approvedReceipts"] == 1
    assert item["cashbackCents"] == 5000
    assert item["visits"] == 0

    detail = client.get(f"/api/v1/stores/{store_id}/users/{uid}", headers=super_admin["headers"])
    assert detail.status_code == 200
    assert detail.json()["data"]["id"] == str(uid)

    receipts = client.get(f"/api/v1/stores/{store_id}/users/{uid}/receipts", headers=super_admin["headers"])
    assert receipts.status_code == 200
    assert receipts.json()["data"]["total"] == 1

    cashback = client.get(f"/api/v1/stores/{store_id}/users/{uid}/cashback", headers=super_admin["headers"])
    assert cashback.status_code == 200
    assert cashback.json()["data"]["grantedCents"] == 5000
    assert cashback.json()["data"]["availableCents"] == 5000


def test_store_users_require_scope(client, shopper, offer):
    admin = _staff(client, "admin")
    store_id = _store("Restricted Users Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    _seed_store_data(store_id, uid, _uuid.UUID(offer["id"]))

    denied = client.get(f"/api/v1/stores/{store_id}/users", headers=admin["headers"])
    assert denied.status_code == 403
    _assign(admin["id"], store_id)
    allowed = client.get(f"/api/v1/stores/{store_id}/users", headers=admin["headers"])
    assert allowed.status_code == 200
