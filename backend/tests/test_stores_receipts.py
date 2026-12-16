"""Store-scoped receipts and review history (spec section 10)."""

from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime

from sqlalchemy import select

from src.core.db import SessionLocal
from src.db.models import Notification, Receipt, WalletLedger
from tests.test_stores_foundation import _staff, _store


def _seed_reviewing(store_id: _uuid.UUID, user_id: _uuid.UUID, offer_id: _uuid.UUID) -> _uuid.UUID:
    receipt_id = _uuid.uuid4()
    with SessionLocal() as db:
        db.add(
            Receipt(
                id=receipt_id,
                user_id=user_id,
                offer_id=offer_id,
                store_id=store_id,
                merchant_name="Test Stores",
                purchase_date=datetime.now(UTC).date(),
                total_cents=30000,
                receipt_number=f"REV-{_uuid.uuid4().hex[:8]}",
                fingerprint=_uuid.uuid4().hex,
                status="REVIEWING",
                cashback_cents=5000,
                submitted_at=datetime.now(UTC),
            )
        )
        db.commit()
    return receipt_id


def test_store_receipt_list_detail_image_and_history(client, shopper, offer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Receipts Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    receipt_id = _seed_reviewing(store_id, uid, _uuid.UUID(offer["id"]))

    listed = client.get(f"/api/v1/stores/{store_id}/receipts?status=REVIEWING", headers=super_admin["headers"])
    assert listed.status_code == 200, listed.text
    assert any(item["id"] == str(receipt_id) for item in listed.json()["data"]["items"])

    detail = client.get(f"/api/v1/stores/{store_id}/receipts/{receipt_id}", headers=super_admin["headers"])
    assert detail.status_code == 200
    assert detail.json()["data"]["status"] == "reviewing"

    image = client.get(f"/api/v1/stores/{store_id}/receipts/{receipt_id}/image", headers=super_admin["headers"])
    assert image.status_code == 404

    approved = client.post(
        f"/api/v1/stores/{store_id}/receipts/{receipt_id}/review",
        headers=super_admin["headers"],
        json={"approve": True},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["status"] == "approved"

    history = client.get(f"/api/v1/stores/{store_id}/receipts/{receipt_id}/history", headers=super_admin["headers"])
    assert history.json()["data"]["total"] == 1
    assert history.json()["data"]["items"][0]["fromStatus"] == "reviewing"
    assert history.json()["data"]["items"][0]["toStatus"] == "approved"

    with SessionLocal() as db:
        assert db.query(WalletLedger).filter_by(source_id=receipt_id).count() == 1
        note = db.scalar(select(Notification).where(Notification.receipt_id == receipt_id))
        assert note is not None
        assert note.kind == "RECEIPT_APPROVED"
        assert note.user_id == uid


def test_store_receipt_requires_scope(client, shopper, offer):
    admin = _staff(client, "admin")
    store_id = _store("Receipt Scope Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    receipt_id = _seed_reviewing(store_id, uid, _uuid.UUID(offer["id"]))
    denied = client.get(f"/api/v1/stores/{store_id}/receipts/{receipt_id}", headers=admin["headers"])
    assert denied.status_code == 403
