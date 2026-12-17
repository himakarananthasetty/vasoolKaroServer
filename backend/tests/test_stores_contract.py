"""Stores list/detail contract: validation, filtering, sorting, pagination, guards.

Covers docs/STORES_BACKEND_API_REQUIREMENTS.md Parts 1-3 and the Part 6
checklist for the store-scoped endpoints.
"""

from __future__ import annotations

import uuid as _uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.db.models import CashbackTransaction, Offer, Payout, PayoutEntry, Receipt, User
from tests.test_stores_foundation import _staff, _store


def _make_user(name: str, email: str, account_type: str = "shopper") -> _uuid.UUID:
    with SessionLocal() as db:
        user, _session, _raw = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name=name,
            account_type=account_type,
            business_name="Test Stores" if account_type == "retailer" else None,
            date_of_birth=None,
        )
        db.commit()
        return user.id


def _seed_receipt(
    store_id: _uuid.UUID,
    user_id: _uuid.UUID,
    offer_id: _uuid.UUID,
    *,
    status: str,
    amount_cents: int,
    submitted_at: datetime,
    merchant_name: str = "FreshMart",
) -> _uuid.UUID:
    receipt_id = _uuid.uuid4()
    with SessionLocal() as db:
        db.add(
            Receipt(
                id=receipt_id,
                user_id=user_id,
                offer_id=offer_id,
                store_id=store_id,
                merchant_name=merchant_name,
                purchase_date=submitted_at.date(),
                total_cents=amount_cents,
                receipt_number=f"RC-{receipt_id.hex[:8]}",
                fingerprint=_uuid.uuid4().hex,
                status=status,
                cashback_cents=500,
                submitted_at=submitted_at,
            )
        )
        db.commit()
    return receipt_id


def _key() -> str:
    return f"contract-{_uuid.uuid4().hex[:16]}"


def test_store_lists_validate_unknown_query_values(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Validation Store")
    base = f"/api/v1/stores/{store_id}"

    for path in (
        f"{base}/users",
        f"{base}/receipts",
        f"{base}/offers",
        f"{base}/retailers",
        f"{base}/payouts",
        f"{base}/cashback/transactions",
    ):
        unknown_sort = client.get(f"{path}?sort_by=not_a_column", headers=super_admin["headers"])
        assert unknown_sort.status_code == 422, (path, unknown_sort.text)
        bad_order = client.get(f"{path}?sort_by=status&sort_order=sideways", headers=super_admin["headers"])
        assert bad_order.status_code == 422, (path, bad_order.text)
        long_search = client.get(f"{path}?search={'x' * 201}", headers=super_admin["headers"])
        assert long_search.status_code == 422, (path, long_search.text)
        bad_page = client.get(f"{path}?page=0", headers=super_admin["headers"])
        assert bad_page.status_code == 422, (path, bad_page.text)

    assert client.get(f"{base}/users?status=deleted", headers=super_admin["headers"]).status_code == 422
    assert client.get(f"{base}/receipts?status=missing", headers=super_admin["headers"]).status_code == 422
    assert client.get(f"{base}/offers?status=expired", headers=super_admin["headers"]).status_code == 422
    assert client.get(f"{base}/retailers?status=missing", headers=super_admin["headers"]).status_code == 422
    assert client.get(f"{base}/payouts?status=missing", headers=super_admin["headers"]).status_code == 422
    assert client.get(f"{base}/cashback/transactions?type=missing", headers=super_admin["headers"]).status_code == 422
    assert client.get(f"{base}/cashback/transactions?recipient_type=other", headers=super_admin["headers"]).status_code == 422


def test_store_receipts_status_mapping_search_sort_and_pagination(client, offer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Receipts Contract Store")
    offer_id = _uuid.UUID(offer["id"])
    alice = _make_user("Alice Kumar", f"alice-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    bob = _make_user("Bob Nair", f"bob-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    now = datetime.now(UTC)
    submitted = _seed_receipt(
        store_id, alice, offer_id, status="SUBMITTED", amount_cents=10000, submitted_at=now - timedelta(hours=4)
    )
    reviewing = _seed_receipt(
        store_id, alice, offer_id, status="REVIEWING", amount_cents=30000, submitted_at=now - timedelta(hours=3)
    )
    approved = _seed_receipt(
        store_id,
        bob,
        offer_id,
        status="APPROVED",
        amount_cents=20000,
        submitted_at=now - timedelta(hours=2),
        merchant_name="Corner Shop",
    )
    rejected = _seed_receipt(
        store_id, bob, offer_id, status="REJECTED", amount_cents=40000, submitted_at=now - timedelta(hours=1)
    )
    base = f"/api/v1/stores/{store_id}/receipts"

    pending = client.get(f"{base}?status=pending", headers=super_admin["headers"]).json()["data"]
    assert pending["total"] == 2
    assert {item["id"] for item in pending["items"]} == {str(submitted), str(reviewing)}

    submitted_only = client.get(f"{base}?status=submitted", headers=super_admin["headers"]).json()["data"]
    assert submitted_only["total"] == 1
    assert submitted_only["items"][0]["id"] == str(submitted)

    approved_only = client.get(f"{base}?status=approved", headers=super_admin["headers"]).json()["data"]
    assert approved_only["total"] == 1
    assert approved_only["items"][0]["id"] == str(approved)

    rejected_only = client.get(f"{base}?status=rejected", headers=super_admin["headers"]).json()["data"]
    assert rejected_only["total"] == 1
    assert rejected_only["items"][0]["id"] == str(rejected)

    by_customer = client.get(f"{base}?search=alice", headers=super_admin["headers"]).json()["data"]
    assert by_customer["total"] == 2
    assert {item["id"] for item in by_customer["items"]} == {str(submitted), str(reviewing)}

    by_merchant = client.get(f"{base}?search=Corner", headers=super_admin["headers"]).json()["data"]
    assert by_merchant["total"] == 1
    assert by_merchant["items"][0]["id"] == str(approved)

    by_id = client.get(f"{base}?search={str(rejected)[:13]}", headers=super_admin["headers"]).json()["data"]
    assert any(item["id"] == str(rejected) for item in by_id["items"])

    first_page = client.get(
        f"{base}?sort_by=amount_cents&sort_order=asc&page=1&page_size=2", headers=super_admin["headers"]
    ).json()["data"]
    assert first_page["total"] == 4
    assert [item["amountCents"] for item in first_page["items"]] == [10000, 20000]
    second_page = client.get(
        f"{base}?sort_by=amount_cents&sort_order=asc&page=2&page_size=2", headers=super_admin["headers"]
    ).json()["data"]
    assert [item["amountCents"] for item in second_page["items"]] == [30000, 40000]

    descending = client.get(
        f"{base}?sort_by=submitted_at&sort_order=desc&page=1&page_size=1", headers=super_admin["headers"]
    ).json()["data"]
    assert descending["items"][0]["id"] == str(rejected)


def test_store_users_filters_and_sorting(client, offer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Users Contract Store")
    offer_id = _uuid.UUID(offer["id"])
    uid_a = _make_user("Zara Khan", f"zara-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    uid_b = _make_user("Aarav Rao", f"aarav-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    uid_suspended = _make_user("Sana Suspended", f"sana-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    with SessionLocal() as db:
        user = db.get(User, uid_suspended)
        assert user is not None
        user.deactivated_at = datetime.now(UTC)
        db.commit()

    now = datetime.now(UTC)
    for uid, offset in ((uid_a, 1), (uid_b, 2), (uid_suspended, 3)):
        with SessionLocal() as db:
            db.add(
                Receipt(
                    id=_uuid.uuid4(),
                    user_id=uid,
                    offer_id=offer_id,
                    store_id=store_id,
                    merchant_name="Store",
                    purchase_date=now.date(),
                    total_cents=10000,
                    receipt_number=f"U-{_uuid.uuid4().hex[:8]}",
                    fingerprint=_uuid.uuid4().hex,
                    status="APPROVED",
                    cashback_cents=500,
                    submitted_at=now - timedelta(hours=offset),
                )
            )
            db.commit()

    base = f"/api/v1/stores/{store_id}/users"
    all_users = client.get(f"{base}", headers=super_admin["headers"]).json()["data"]
    assert all_users["total"] == 3

    active = client.get(f"{base}?status=active", headers=super_admin["headers"]).json()["data"]
    assert {item["id"] for item in active["items"]} == {str(uid_a), str(uid_b)}

    suspended = client.get(f"{base}?status=suspended", headers=super_admin["headers"]).json()["data"]
    assert {item["id"] for item in suspended["items"]} == {str(uid_suspended)}

    pending = client.get(f"{base}?status=pending", headers=super_admin["headers"]).json()["data"]
    assert pending == {"items": [], "total": 0}

    ascending = client.get(f"{base}?sort_by=name&sort_order=asc", headers=super_admin["headers"]).json()["data"]
    assert [item["name"] for item in ascending["items"]] == ["Aarav Rao", "Sana Suspended", "Zara Khan"]

    by_search = client.get(f"{base}?search=zara", headers=super_admin["headers"]).json()["data"]
    assert [item["id"] for item in by_search["items"]] == [str(uid_a)]

    paged = client.get(f"{base}?sort_by=name&sort_order=asc&page=2&page_size=2", headers=super_admin["headers"]).json()["data"]
    assert paged["total"] == 3
    assert [item["name"] for item in paged["items"]] == ["Zara Khan"]


def test_store_offer_status_contract_and_transitions(client, offer, retailer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Offers Contract Store")
    uid = _make_user("Offer Shopper", f"offer-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    _seed_receipt(
        store_id,
        uid,
        _uuid.UUID(offer["id"]),
        status="APPROVED",
        amount_cents=20000,
        submitted_at=datetime.now(UTC),
    )
    base = f"/api/v1/stores/{store_id}/offers"

    listed = client.get(f"{base}?sort_by=cashback_cents&sort_order=desc", headers=super_admin["headers"]).json()["data"]
    assert listed["total"] == 1
    item = listed["items"][0]
    assert item["id"] == offer["id"]
    assert item["status"] in ("active", "inactive")
    assert item["retailer"] == "Test Stores"
    assert isinstance(item["redemptions"], int)
    assert isinstance(item["cashbackCents"], int)
    assert "ends" in item

    filtered_active = client.get(f"{base}?status=active", headers=super_admin["headers"]).json()["data"]
    assert filtered_active["total"] == 1

    disabled = client.patch(f"{base}/{offer['id']}/status", headers=super_admin["headers"], json={"active": False})
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["data"]["status"] == "inactive"
    assert disabled.json()["data"]["active"] is False

    filtered_inactive = client.get(f"{base}?status=inactive", headers=super_admin["headers"]).json()["data"]
    assert filtered_inactive["total"] == 1
    assert filtered_inactive["items"][0]["status"] == "inactive"
    assert client.get(f"{base}?status=active", headers=super_admin["headers"]).json()["data"]["total"] == 0

    empty_body = client.patch(f"{base}/{offer['id']}/status", headers=super_admin["headers"], json={})
    assert empty_body.status_code == 422
    bad_status = client.patch(f"{base}/{offer['id']}/status", headers=super_admin["headers"], json={"status": "expired"})
    assert bad_status.status_code == 422

    with SessionLocal() as db:
        row = db.get(Offer, _uuid.UUID(offer["id"]))
        assert row is not None
        row.spent_cents = row.budget_cents
        row.ends_at = datetime.now(UTC) - timedelta(days=1)
        db.commit()
    blocked_enable = client.patch(f"{base}/{offer['id']}/status", headers=super_admin["headers"], json={"active": True})
    assert blocked_enable.status_code == 409, blocked_enable.text

    # Retailers list contract: filter/sort/search over the offer owner.
    retailers_base = f"/api/v1/stores/{store_id}/retailers"
    retailers = client.get(f"{retailers_base}?sort_by=name&sort_order=asc", headers=super_admin["headers"]).json()["data"]
    assert retailers["total"] == 1
    retailer_item = retailers["items"][0]
    assert retailer_item["id"] == retailer["user"]["id"]
    assert retailer_item["status"] == "active"
    suspended = client.get(f"{retailers_base}?status=suspended", headers=super_admin["headers"]).json()["data"]
    assert suspended == {"items": [], "total": 0}
    found = client.get(f"{retailers_base}?search=Test%20Stores", headers=super_admin["headers"]).json()["data"]
    assert found["total"] == 1


def test_store_cashback_transactions_ledger_and_revoke_guards(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Cashback Contract Store")
    uid = _make_user("Asha Verma", f"asha-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    other = _make_user("Other User", f"other-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    first = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 5000, "reason": "Festival goodwill", "idempotency_key": _key()},
    )
    assert first.status_code == 200, first.text
    grant_id = first.json()["data"]["id"]

    listed = client.get(
        f"/api/v1/stores/{store_id}/cashback/transactions?type=grant&sort_by=amount_cents&sort_order=asc",
        headers=super_admin["headers"],
    ).json()["data"]
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == grant_id
    assert listed["items"][0]["type"] == "grant"
    assert listed["items"][0]["recipientId"] == str(uid)
    assert listed["items"][0]["amountCents"] == 5000
    assert listed["items"][0]["balanceCents"] == 5000
    assert listed["items"][0]["revocable"] is True

    by_search = client.get(
        f"/api/v1/stores/{store_id}/cashback/transactions?search=Festival",
        headers=super_admin["headers"],
    ).json()["data"]
    assert by_search["total"] == 1

    by_recipient = client.get(
        f"/api/v1/stores/{store_id}/cashback/transactions?user_id={other}",
        headers=super_admin["headers"],
    ).json()["data"]
    assert by_recipient == {"items": [], "total": 0}

    # Source from another recipient is rejected without creating a ledger row.
    wrong_source = client.post(
        f"/api/v1/stores/{store_id}/users/{other}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 1000,
            "source_transaction_id": grant_id,
            "reason": "Wrong recipient revoke",
            "idempotency_key": _key(),
        },
    )
    assert wrong_source.status_code == 404, wrong_source.text

    # Partial revocation works; cumulative revocation beyond the grant is 422.
    revoked = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 3000,
            "source_transaction_id": grant_id,
            "reason": "Partial correction",
            "idempotency_key": _key(),
        },
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["data"]["balanceCents"] == 2000

    over_remaining = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 3000,
            "source_transaction_id": grant_id,
            "reason": "Too much remaining",
            "idempotency_key": _key(),
        },
    )
    assert over_remaining.status_code == 422, over_remaining.text

    revoke_list = client.get(
        f"/api/v1/stores/{store_id}/cashback/transactions?type=revoke",
        headers=super_admin["headers"],
    ).json()["data"]
    assert revoke_list["total"] == 1
    assert revoke_list["items"][0]["type"] == "revoke"
    assert revoke_list["items"][0]["recipientId"] == str(uid)

    # Consume the remaining balance with a payout allocation: a valid reversal
    # now fails with the 409 business code and never drives the balance negative.
    grant_tx_id = _uuid.UUID(grant_id)
    with SessionLocal() as db:
        tx = db.get(CashbackTransaction, grant_tx_id)
        assert tx is not None and tx.ledger_id is not None
        payout = Payout(
            id=_uuid.uuid4(),
            user_id=uid,
            method="UPI",
            upi_id="user@upi",
            amount_cents=2000,
            status="REQUESTED",
        )
        db.add(payout)
        db.flush()
        db.add(PayoutEntry(ledger_id=tx.ledger_id, payout_id=payout.id))
        db.commit()

    insufficient = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/revoke",
        headers=super_admin["headers"],
        json={
            "amountCents": 2000,
            "source_transaction_id": grant_id,
            "reason": "Balance committed to payout",
            "idempotency_key": _key(),
        },
    )
    assert insufficient.status_code == 409, insufficient.text
    assert insufficient.json()["error"]["code"] == "REVOKED_INSUFFICIENT_BALANCE"

    with SessionLocal() as db:
        revokes = db.scalars(
            select(CashbackTransaction).where(
                CashbackTransaction.store_id == store_id, CashbackTransaction.direction == "revoke"
            )
        ).all()
        assert len(revokes) == 1


def test_store_payouts_filters_sort_and_search(client):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Payouts Contract Store")
    uid = _make_user("Payout User", f"payout-{_uuid.uuid4().hex[:8]}@test.vasoolkaro")
    from src.db.models import WalletLedger  # noqa: PLC0415

    with SessionLocal() as db:
        for amount, status, reference in ((15000, "REQUESTED", None), (25000, "PAID", f"UTR-REF-{_uuid.uuid4().hex[:8]}")):
            ledger = WalletLedger(
                id=_uuid.uuid4(),
                user_id=uid,
                store_id=store_id,
                entry_type="RECEIPT_CASHBACK",
                amount_cents=amount,
                reference_key=f"payout-ledger-{_uuid.uuid4().hex}",
            )
            db.add(ledger)
            db.flush()
            payout = Payout(
                id=_uuid.uuid4(),
                user_id=uid,
                method="UPI",
                upi_id="payout@upi",
                amount_cents=amount,
                status=status,
                payment_reference=reference,
                settled_at=datetime.now(UTC) if status == "PAID" else None,
            )
            db.add(payout)
            db.flush()
            db.add(PayoutEntry(ledger_id=ledger.id, payout_id=payout.id))
        db.commit()

    base = f"/api/v1/stores/{store_id}/payouts"
    all_rows = client.get(base, headers=super_admin["headers"]).json()["data"]
    assert all_rows["total"] == 2

    requested = client.get(f"{base}?status=requested", headers=super_admin["headers"]).json()["data"]
    assert requested["total"] == 1
    assert requested["items"][0]["status"] == "requested"

    paid_search = client.get(f"{base}?search=UTR-REF", headers=super_admin["headers"]).json()["data"]
    assert paid_search["total"] == 1
    assert paid_search["items"][0]["status"] == "paid"

    ascending = client.get(f"{base}?sort_by=amount_cents&sort_order=asc", headers=super_admin["headers"]).json()["data"]
    assert [item["amountCents"] for item in ascending["items"]] == [15000, 25000]
    descending = client.get(f"{base}?sort_by=amount_cents&sort_order=desc", headers=super_admin["headers"]).json()["data"]
    assert [item["amountCents"] for item in descending["items"]] == [25000, 15000]
    by_name = client.get(f"{base}?search=Payout%20User", headers=super_admin["headers"]).json()["data"]
    assert by_name["total"] == 2
