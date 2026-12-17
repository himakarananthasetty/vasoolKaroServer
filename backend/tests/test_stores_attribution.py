"""Retailer store attribution, revocable-grant picker and detail contracts."""

from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.db.models import Offer, Receipt, Store, User, WalletLedger
from tests.test_stores_foundation import _assign, _staff, _store


def _linked_user(
    client,
    *,
    account_type: str = "shopper",
    store_id: _uuid.UUID | None = None,
    business_name: str | None = None,
    full_name: str = "Test User",
) -> dict:
    email = f"{account_type}-{_uuid.uuid4().hex[:10]}@test.vasoolkaro"
    with SessionLocal() as db:
        user, _session, _raw = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name=full_name,
            account_type=account_type,
            business_name=business_name,
            date_of_birth=None,
        )
        if store_id is not None:
            user.store_id = store_id
        db.commit()
        uid = user.id
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert login.status_code == 200, login.text
    return {"id": uid, "headers": {"Authorization": f"Bearer {login.json()['access_token']}"}}


def _create_offer(owner_id: _uuid.UUID, merchant_name: str = "Linked Mart") -> _uuid.UUID:
    offer_id = _uuid.uuid4()
    now = datetime.now(UTC)
    with SessionLocal() as db:
        db.add(
            Offer(
                id=offer_id,
                owner_id=owner_id,
                merchant_name=merchant_name,
                title="Linked Store Offer",
                description="Offer used for store attribution contract tests",
                category="groceries",
                cashback_cents=500,
                budget_cents=100000,
                min_purchase_cents=100,
                per_user_limit=5,
                starts_at=now - timedelta(days=1),
                ends_at=now + timedelta(days=30),
                active=True,
            )
        )
        db.commit()
    return offer_id


def _key() -> str:
    return f"attr-{_uuid.uuid4().hex[:16]}"


def test_retailer_store_link_attributes_new_receipts_and_views(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Attribution Store")
    retailer = _linked_user(
        client,
        account_type="retailer",
        store_id=store_id,
        business_name="Linked Mart",
    )
    offer_id = _create_offer(retailer["id"])
    shopper = _linked_user(client, full_name="Ravi Kumar")

    submitted = client.post(
        "/api/v1/claims/receipts",
        headers=shopper["headers"],
        json={
            "offer_id": str(offer_id),
            "merchant_name": "Linked Mart",
            "purchase_date": datetime.now(UTC).date().isoformat(),
            "total_cents": 10000,
            "receipt_number": f"RC-{_uuid.uuid4().hex[:10]}",
        },
    )
    assert submitted.status_code == 201, submitted.text
    receipt_id = _uuid.UUID(submitted.json()["id"])

    with SessionLocal() as db:
        receipt = db.get(Receipt, receipt_id)
        assert receipt is not None
        assert receipt.store_id == store_id
        ledger_rows = db.scalars(
            select(WalletLedger).where(WalletLedger.source_id == receipt_id)
        ).all()
        assert len(ledger_rows) == 1
        assert ledger_rows[0].store_id == store_id

    receipts = client.get(f"/api/v1/stores/{store_id}/receipts", headers=super_admin["headers"])
    assert receipts.status_code == 200, receipts.text
    assert receipts.json()["data"]["total"] == 1
    assert receipts.json()["data"]["items"][0]["id"] == str(receipt_id)

    offers = client.get(f"/api/v1/stores/{store_id}/offers", headers=super_admin["headers"])
    assert offers.status_code == 200, offers.text
    assert [item["id"] for item in offers.json()["data"]["items"]] == [str(offer_id)]

    retailers = client.get(f"/api/v1/stores/{store_id}/retailers", headers=super_admin["headers"])
    assert retailers.status_code == 200, retailers.text
    assert retailers.json()["data"]["total"] == 1
    assert retailers.json()["data"]["items"][0]["id"] == str(retailer["id"])

    users = client.get(f"/api/v1/stores/{store_id}/users", headers=super_admin["headers"])
    assert users.status_code == 200, users.text
    assert [item["id"] for item in users.json()["data"]["items"]] == [str(shopper["id"])]

    dashboard = client.get(f"/api/v1/stores/{store_id}/dashboard", headers=super_admin["headers"])
    assert dashboard.status_code == 200, dashboard.text
    data = dashboard.json()["data"]
    assert data["retailerCount"] == 1
    assert data["userCount"] == 1
    assert data["receiptBreakdown"]["approved"] + data["receiptBreakdown"]["pending"] == 1


def test_revocable_grants_picker_filters_remaining_and_scope(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Grants Picker Store")
    other_store = _store("Other Picker Store")
    uid = _linked_user(client, full_name="Asha Verma")["id"]

    first = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 5000, "reason": "Festival grant", "idempotency_key": _key()},
    )
    assert first.status_code == 200, first.text
    first_id = first.json()["data"]["id"]
    second = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 3000, "reason": "Service recovery", "idempotency_key": _key()},
    )
    assert second.status_code == 200, second.text
    second_id = second.json()["data"]["id"]

    full_revoke = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 5000,
            "source_transaction_id": first_id,
            "reason": "Full reversal",
            "idempotency_key": _key(),
        },
    )
    assert full_revoke.status_code == 200, full_revoke.text
    partial_revoke = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 1000,
            "source_transaction_id": second_id,
            "reason": "Partial reversal",
            "idempotency_key": _key(),
        },
    )
    assert partial_revoke.status_code == 200, partial_revoke.text

    revocable = client.get(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?revocable=true",
        headers=super_admin["headers"],
    )
    assert revocable.status_code == 200, revocable.text
    revocable_data = revocable.json()["data"]
    assert revocable_data["total"] == 1
    assert revocable_data["items"][0]["id"] == second_id
    assert revocable_data["items"][0]["type"] == "grant"
    assert revocable_data["items"][0]["revocableCents"] == 2000
    assert revocable_data["items"][0]["revocable"] is True

    all_grants = client.get(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants",
        headers=super_admin["headers"],
    ).json()["data"]
    assert all_grants["total"] == 2
    by_id = {item["id"]: item for item in all_grants["items"]}
    assert by_id[first_id]["revocable"] is False
    assert by_id[first_id]["revocableCents"] == 0
    assert by_id[second_id]["revocableCents"] == 2000

    searched = client.get(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?revocable=true&search=recovery",
        headers=super_admin["headers"],
    ).json()["data"]
    assert [item["id"] for item in searched["items"]] == [second_id]
    by_tx_id = client.get(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?revocable=true&search={second_id[:13]}",
        headers=super_admin["headers"],
    ).json()["data"]
    assert [item["id"] for item in by_tx_id["items"]] == [second_id]

    assert (
        client.get(
            f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?revocable=maybe",
            headers=super_admin["headers"],
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?page_size=101",
            headers=super_admin["headers"],
        ).status_code
        == 422
    )

    outsider = _linked_user(client, full_name="No Store User")["id"]
    not_in_store = client.get(
        f"/api/v1/stores/{store_id}/users/{outsider}/cashback/grants",
        headers=super_admin["headers"],
    )
    assert not_in_store.status_code == 404, not_in_store.text

    other_user = _linked_user(client, store_id=other_store, full_name="Other Store User")["id"]
    granted_other = client.post(
        f"/api/v1/stores/{other_store}/users/{other_user}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 1000, "reason": "Other store grant", "idempotency_key": _key()},
    )
    assert granted_other.status_code == 200, granted_other.text
    cross_store = client.get(
        f"/api/v1/stores/{store_id}/users/{other_user}/cashback/grants",
        headers=super_admin["headers"],
    )
    assert cross_store.status_code == 404, cross_store.text

    # Retailer variant + store scope.
    retailer = _linked_user(
        client,
        account_type="retailer",
        store_id=store_id,
        business_name="Picker Retailer",
    )
    retailer_grant = client.post(
        f"/api/v1/stores/{store_id}/retailers/{retailer['id']}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 4000, "reason": "Retailer bonus", "idempotency_key": _key()},
    )
    assert retailer_grant.status_code == 200, retailer_grant.text
    retailer_grants = client.get(
        f"/api/v1/stores/{store_id}/retailers/{retailer['id']}/cashback/grants?revocable=true",
        headers=super_admin["headers"],
    )
    assert retailer_grants.status_code == 200, retailer_grants.text
    assert retailer_grants.json()["data"]["total"] == 1
    assert retailer_grants.json()["data"]["items"][0]["revocableCents"] == 4000

    other_retailer = _linked_user(
        client,
        account_type="retailer",
        store_id=other_store,
        business_name="Other Retailer",
    )
    cross_retailer = client.get(
        f"/api/v1/stores/{store_id}/retailers/{other_retailer['id']}/cashback/grants",
        headers=super_admin["headers"],
    )
    assert cross_retailer.status_code == 404, cross_retailer.text

    admin = _staff(client, "admin")
    denied = client.get(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?revocable=true",
        headers=admin["headers"],
    )
    assert denied.status_code == 403, denied.text
    _assign(admin["id"], store_id)
    allowed = client.get(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grants?revocable=true",
        headers=admin["headers"],
    )
    assert allowed.status_code == 200, allowed.text


def test_detail_endpoints_contract_and_cross_store_404(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Detail Store")
    other_store = _store("Other Detail Store")
    retailer = _linked_user(
        client,
        account_type="retailer",
        store_id=store_id,
        business_name="Detail Retailer",
    )
    offer_id = _create_offer(retailer["id"], merchant_name="Detail Retailer")
    shopper = _linked_user(client, full_name="Detail Shopper")
    with SessionLocal() as db:
        db.add(
            Receipt(
                id=_uuid.uuid4(),
                user_id=shopper["id"],
                offer_id=offer_id,
                store_id=store_id,
                merchant_name="Detail Retailer",
                purchase_date=datetime.now(UTC).date(),
                total_cents=5000,
                receipt_number=f"D-{_uuid.uuid4().hex[:8]}",
                fingerprint=_uuid.uuid4().hex,
                status="APPROVED",
                cashback_cents=500,
                submitted_at=datetime.now(UTC),
                decided_at=datetime.now(UTC),
            )
        )
        db.commit()
        receipt = db.scalar(select(Receipt).where(Receipt.user_id == shopper["id"]))

    assert receipt is not None
    receipt_id = receipt.id

    user_detail = client.get(
        f"/api/v1/stores/{store_id}/users/{shopper['id']}", headers=super_admin["headers"]
    )
    assert user_detail.status_code == 200, user_detail.text
    user_data = user_detail.json()["data"]
    for key in ("phone", "registeredAt", "approvedReceipts", "rejectedReceipts"):
        assert key in user_data
    assert (
        client.get(
            f"/api/v1/stores/{other_store}/users/{shopper['id']}", headers=super_admin["headers"]
        ).status_code
        == 404
    )

    receipt_detail = client.get(
        f"/api/v1/stores/{store_id}/receipts/{receipt_id}", headers=super_admin["headers"]
    )
    assert receipt_detail.status_code == 200, receipt_detail.text
    receipt_data = receipt_detail.json()["data"]
    assert "reviewedAt" in receipt_data
    assert receipt_data["fingerprint"] == receipt.fingerprint
    assert (
        client.get(
            f"/api/v1/stores/{other_store}/receipts/{receipt_id}", headers=super_admin["headers"]
        ).status_code
        == 404
    )

    retailer_detail = client.get(
        f"/api/v1/stores/{store_id}/retailers/{retailer['id']}", headers=super_admin["headers"]
    )
    assert retailer_detail.status_code == 200, retailer_detail.text
    retailer_data = retailer_detail.json()["data"]
    assert retailer_data["receiptsCount"] == 1
    assert "joinedAt" in retailer_data
    assert retailer_data["transactions"] == []
    assert (
        client.get(
            f"/api/v1/stores/{other_store}/retailers/{retailer['id']}",
            headers=super_admin["headers"],
        ).status_code
        == 404
    )

    # Unknown UUIDs stay 404; out-of-scope existing store is 403.
    assert (
        client.get(
            f"/api/v1/stores/{store_id}/receipts/{_uuid.uuid4()}", headers=super_admin["headers"]
        ).status_code
        == 404
    )
    admin = _staff(client, "admin")
    denied = client.get(
        f"/api/v1/stores/{store_id}/users/{shopper['id']}", headers=admin["headers"]
    )
    assert denied.status_code == 403


def test_me_stores_requires_session_and_status_contract(client):
    assert client.get("/api/v1/me/stores").status_code == 401
    super_admin = _staff(client, "super_admin")
    store_id = _uuid.uuid4()
    with SessionLocal() as db:
        db.add(Store(id=store_id, name="Pending Store", location="Pune", status="pending"))
        db.commit()
    response = client.get("/api/v1/me/stores", headers=super_admin["headers"])
    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["data"]["items"]}
    assert items[str(store_id)]["status"] == "pending"
    assert all(item["status"] in ("active", "pending", "suspended") for item in items.values())


def test_admin_retailer_creation_accepts_store_link(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Creation Store")
    email = f"created-retailer-{_uuid.uuid4().hex[:8]}@test.vasoolkaro"
    created = client.post(
        "/api/v1/admin/retailers",
        headers=super_admin["headers"],
        json={
            "owner_name": "Meera Nair",
            "email": email,
            "business_name": "FreshMart",
            "store_id": str(store_id),
        },
    )
    assert created.status_code == 201, created.text
    retailer_id = _uuid.UUID(created.json()["data"]["id"])
    with SessionLocal() as db:
        user = db.get(User, retailer_id)
        assert user is not None
        assert user.store_id == store_id

    missing_store = client.post(
        "/api/v1/admin/retailers",
        headers=super_admin["headers"],
        json={
            "owner_name": "No Store",
            "email": f"no-store-{_uuid.uuid4().hex[:8]}@test.vasoolkaro",
            "business_name": "No Store Mart",
            "store_id": str(_uuid.uuid4()),
        },
    )
    assert missing_store.status_code == 404, missing_store.text
