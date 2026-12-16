"""Store offers, retailers, payouts and scoped audit/reports (spec §§16-19, 11)."""

from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime

from src.core.db import SessionLocal
from src.db.models import Payout, PayoutEntry, Receipt, WalletLedger
from tests.test_stores_foundation import _staff, _store


def _seed_offer_receipt(store_id: _uuid.UUID, user_id: _uuid.UUID, offer_id: _uuid.UUID) -> None:
    with SessionLocal() as db:
        db.add(
            Receipt(
                id=_uuid.uuid4(),
                user_id=user_id,
                offer_id=offer_id,
                store_id=store_id,
                merchant_name="Test Stores",
                purchase_date=datetime.now(UTC).date(),
                total_cents=30000,
                receipt_number=f"CAT-{_uuid.uuid4().hex[:8]}",
                fingerprint=_uuid.uuid4().hex,
                status="APPROVED",
                cashback_cents=5000,
                submitted_at=datetime.now(UTC),
            )
        )
        db.commit()


def _seed_payout(store_id: _uuid.UUID, user_id: _uuid.UUID) -> None:
    with SessionLocal() as db:
        ledger = WalletLedger(
            id=_uuid.uuid4(),
            user_id=user_id,
            store_id=store_id,
            entry_type="RECEIPT_CASHBACK",
            amount_cents=5000,
            reference_key=f"catalog-{_uuid.uuid4().hex}",
        )
        db.add(ledger)
        db.flush()
        payout = Payout(
            id=_uuid.uuid4(),
            user_id=user_id,
            method="UPI",
            upi_id="user@upi",
            amount_cents=5000,
            status="REQUESTED",
        )
        db.add(payout)
        db.flush()
        db.add(PayoutEntry(ledger_id=ledger.id, payout_id=payout.id))
        db.commit()


def test_store_offers_retailers_payouts_and_scoped_audit(client, shopper, offer, retailer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Catalog Store")
    _seed_offer_receipt(store_id, _uuid.UUID(shopper["user"]["id"]), _uuid.UUID(offer["id"]))
    _seed_payout(store_id, _uuid.UUID(shopper["user"]["id"]))

    offers = client.get(f"/api/v1/stores/{store_id}/offers", headers=super_admin["headers"])
    assert offers.status_code == 200, offers.text
    offer_item = next(item for item in offers.json()["data"]["items"] if item["id"] == offer["id"])
    assert offer_item["active"] is True

    detail = client.get(f"/api/v1/stores/{store_id}/offers/{offer['id']}", headers=super_admin["headers"])
    assert detail.status_code == 200

    toggled = client.patch(
        f"/api/v1/stores/{store_id}/offers/{offer['id']}/status",
        headers=super_admin["headers"],
        json={"active": False},
    )
    assert toggled.status_code == 200, toggled.text
    assert toggled.json()["data"]["status"] in ("expired", "pending", "active")
    assert toggled.json()["data"]["active"] is False

    retailers = client.get(f"/api/v1/stores/{store_id}/retailers", headers=super_admin["headers"])
    assert retailers.status_code == 200
    retailer_item = next(item for item in retailers.json()["data"]["items"] if item["id"] == retailer["user"]["id"])
    assert retailer_item["initials"] == "TS"
    assert retailer_item["contact"] == retailer["user"]["email"]
    assert isinstance(retailer_item["cashbackIssuedCents"], int)
    assert isinstance(retailer_item["cashbackBalanceCents"], int)

    retailer_detail = client.get(
        f"/api/v1/stores/{store_id}/retailers/{retailer['user']['id']}", headers=super_admin["headers"]
    )
    assert retailer_detail.status_code == 200

    dashboard = client.get(f"/api/v1/stores/{store_id}/dashboard", headers=super_admin["headers"])
    assert dashboard.status_code == 200
    dash = dashboard.json()["data"]
    assert dash["retailerCount"] == 1
    assert dash["userCount"] == 1
    assert dash["offers"]["active"] + dash["offers"]["inactive"] == 1
    assert dash["receiptBreakdown"]["submitted"] == 1
    assert len(dash["activitySeries"]) == 7
    assert dash["recentActivity"]

    payouts = client.get(f"/api/v1/stores/{store_id}/payouts", headers=super_admin["headers"])
    assert payouts.status_code == 200
    assert payouts.json()["data"]["total"] >= 1

    audit = client.get(
        f"/api/v1/admin/audit-logs?store_id={store_id}&search=store.offer.status", headers=super_admin["headers"]
    )
    assert audit.status_code == 200
    entries = audit.json()["data"]["entries"]
    assert entries and entries[0]["id"]
    assert entries[0]["store_id"] == str(store_id)

    reports = client.get(f"/api/v1/admin/reports?store_id={store_id}", headers=super_admin["headers"])
    assert reports.status_code == 200
    assert reports.json()["data"]["items"]


def test_store_catalog_requires_scope(client, offer):
    admin = _staff(client, "admin")
    store_id = _store("Catalog Scope Store")
    for path in (
        f"/api/v1/stores/{store_id}/offers",
        f"/api/v1/stores/{store_id}/retailers",
        f"/api/v1/stores/{store_id}/payouts",
    ):
        assert client.get(path, headers=admin["headers"]).status_code == 403
