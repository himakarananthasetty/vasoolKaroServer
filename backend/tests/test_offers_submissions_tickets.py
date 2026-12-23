"""Offers CRUD, mobile submissions/review, and tickets/chat contracts."""

from __future__ import annotations

import uuid

from sqlalchemy import select, update

from src.core.db import SessionLocal
from src.db.models import Offer, WalletLedger
from tests.test_stores_foundation import _assign, _staff, _store

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 16 + b"IEND"


def _signup_shopper(client) -> dict:
    email = f"sub-other-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    r = client.post(
        "/api/v1/auth/signup",
        json={
            "email": email,
            "password": "Str0ng!pass9",
            "full_name": "Other Shopper",
            "account_type": "shopper",
            "date_of_birth": "1995-06-15",
        },
    )
    assert r.status_code == 201, r.text
    return {"headers": {"Authorization": f"Bearer {r.json()['access_token']}"}, "user": r.json()["user"]}


def _link_offer_store(offer_id: str, store_id: uuid.UUID) -> None:
    with SessionLocal() as db:
        db.execute(update(Offer).where(Offer.id == uuid.UUID(offer_id)).values(store_id=store_id))
        db.commit()


def _offer_payload(title: str, **overrides):
    payload = {
        "merchant_name": "Test Stores",
        "merchant_address": "12 Main Road",
        "title": title,
        "description": "Offer description",
        "category": "Grocery",
        "cashback_cents": 2500,
        "budget_cents": 50000,
        "min_purchase_cents": 1000,
        "per_user_limit": 2,
        "ends_at": "2030-12-31T00:00:00Z",
    }
    payload.update(overrides)
    return payload


def _submit(client, headers, offer, *, key=None, amount=30000, receipt_number=None, card_last4="1234", image_field="file"):
    h = dict(headers)
    h["Idempotency-Key"] = key or f"sub-key-{uuid.uuid4().hex[:10]}"
    data = {
        "offer_id": offer["id"],
        "merchant_name": offer["merchant_name"],
        "purchase_date": "2026-11-10",
        "total_cents": str(amount),
        "receipt_number": receipt_number or f"INV-{uuid.uuid4().hex[:10]}",
        "card_last4": card_last4,
    }
    files = {image_field: ("receipt.png", PNG, "image/png")}
    return client.post("/api/v1/submissions", headers=h, data=data, files=files)


def test_retailer_offer_crud_versioning_delete_and_claims_conflict(client, retailer):
    title = f"Retailer Offer {uuid.uuid4().hex[:6]}"
    created = client.post("/api/v1/offers", headers=retailer["headers"], json=_offer_payload(title))
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["version"] == 1 and row["title"] == title
    offer_id = row["id"]

    listed = client.get(
        "/api/v1/offers",
        headers=retailer["headers"],
        params={"limit": 20, "search": title, "status": "active"},
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["page_size"] == 20 and any(item["id"] == offer_id for item in body["items"])
    assert client.get(f"/api/v1/offers/{offer_id}", headers=retailer["headers"]).json()["id"] == offer_id

    stale = client.patch(
        f"/api/v1/offers/{offer_id}",
        headers=retailer["headers"],
        json={"title": "Stale title", "version": 99},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "version_conflict"
    assert stale.json()["current"]["id"] == offer_id

    patched = client.patch(
        f"/api/v1/offers/{offer_id}",
        headers=retailer["headers"],
        json={"title": title + " updated", "version": 1},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2 and patched.json()["title"].endswith("updated")

    # Claims freeze economic terms.
    shopper = _signup_shopper(client)
    claim = client.post(
        "/api/v1/claims/receipts",
        headers=shopper["headers"],
        json={
            "offer_id": offer_id,
            "merchant_name": "Test Stores",
            "purchase_date": "2026-11-10",
            "total_cents": 30000,
            "receipt_number": f"CLM-{uuid.uuid4().hex[:8]}",
        },
    )
    assert claim.status_code == 201, claim.text
    frozen = client.patch(
        f"/api/v1/offers/{offer_id}",
        headers=retailer["headers"],
        json={"cashback_cents": 3000, "version": 2},
    )
    assert frozen.status_code == 422
    blocked = client.delete(f"/api/v1/offers/{offer_id}", headers=retailer["headers"])
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "offer_has_claims"

    # A clean offer soft-deletes and disappears from lists.
    clean = client.post("/api/v1/offers", headers=retailer["headers"], json=_offer_payload(title + " clean")).json()
    deleted = client.delete(f"/api/v1/offers/{clean['id']}", headers=retailer["headers"])
    assert deleted.status_code == 204
    assert client.get(f"/api/v1/offers/{clean['id']}", headers=retailer["headers"]).status_code == 404
    remaining = client.get("/api/v1/offers", headers=retailer["headers"], params={"search": title}).json()["items"]
    assert all(item["id"] != clean["id"] for item in remaining)


def test_admin_offer_store_scope_for_new_offers_routes(client):
    store_a, store_b = _store("Offer Store A"), _store("Offer Store B")
    admin_a, admin_b = _staff(client, "admin"), _staff(client, "admin")
    _assign(admin_a["id"], store_a)
    _assign(admin_b["id"], store_b)
    created = client.post(
        "/api/v1/offers",
        headers=admin_a["headers"],
        json=_offer_payload("Admin scoped offer", cashback_cents=500, budget_cents=5000),
    )
    assert created.status_code == 201, created.text
    offer_id = created.json()["id"]
    assert client.get(f"/api/v1/offers/{offer_id}", headers=admin_a["headers"]).status_code == 200
    assert client.get(f"/api/v1/offers/{offer_id}", headers=admin_b["headers"]).status_code == 403
    assert client.patch(
        f"/api/v1/offers/{offer_id}", headers=admin_b["headers"], json={"title": "Nope", "version": 1}
    ).status_code == 403
    assert client.delete(f"/api/v1/offers/{offer_id}", headers=admin_b["headers"]).status_code == 403
    items_b = client.get("/api/v1/offers", headers=admin_b["headers"], params={"search": "Admin scoped offer"}).json()["items"]
    assert all(item["id"] != offer_id for item in items_b)


def test_submission_upload_validation_idempotency_cancel_and_review(client, shopper, offer):
    other = _signup_shopper(client)
    key = f"idem-{uuid.uuid4().hex[:10]}"
    receipt_no = f"MOB-{uuid.uuid4().hex[:10]}"
    first = _submit(client, shopper["headers"], offer, key=key, receipt_number=receipt_no)
    assert first.status_code == 201, first.text
    row = first.json()
    assert row["status"] == "pending" and row["version"] == 1 and row["image_url"]
    assert row["merchant_name"] == "Test Stores" and row["total_cents"] == 30000
    replay = _submit(client, shopper["headers"], offer, key=key, receipt_number=receipt_no)
    assert replay.status_code == 201 and replay.json()["id"] == row["id"]
    assert client.get(f"/api/v1/submissions/{row['id']}", headers=shopper["headers"]).status_code == 200
    assert client.get(f"/api/v1/submissions/{row['id']}", headers=other["headers"]).status_code == 403
    assert client.get(row["image_url"], headers=shopper["headers"]).status_code == 200

    dup = _submit(client, shopper["headers"], offer, receipt_number=receipt_no)
    assert dup.status_code == 422
    assert dup.json()["error"]["reason"] == "duplicate_receipt"

    invalid = client.post(
        "/api/v1/submissions",
        headers={**shopper["headers"], "Idempotency-Key": f"bad-{uuid.uuid4().hex[:8]}"},
        files={"file": ("bad.txt", b"not an image", "text/plain")},
        data={
            "offer_id": offer["id"],
            "merchant_name": "Test Stores",
            "purchase_date": "2026-11-10",
            "total_cents": "30000",
            "receipt_number": f"INV-{uuid.uuid4().hex[:8]}",
        },
    )
    assert invalid.status_code == 413, invalid.text

    assert client.post(f"/api/v1/submissions/{row['id']}/cancel", headers=other["headers"]).status_code == 403
    cancelled = client.post(f"/api/v1/submissions/{row['id']}/cancel", headers=shopper["headers"])
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    again = client.post(f"/api/v1/submissions/{row['id']}/cancel", headers=shopper["headers"])
    assert again.status_code == 409 and again.json()["error"]["code"] == "not_cancellable"

    # Review approval credits the wallet and releases the reservation.
    store = _store("Submission Store")
    _link_offer_store(offer["id"], store)
    reviewer = _staff(client, "reviewer")
    _assign(reviewer["id"], store)
    store_b = _store("Other Submission Store")
    other_reviewer = _staff(client, "reviewer")
    _assign(other_reviewer["id"], store_b)
    refund = _submit(client, shopper["headers"], offer, receipt_number=f"APR-{uuid.uuid4().hex[:8]}")
    sub_id = refund.json()["id"]
    assert client.get(f"/api/v1/submissions/{sub_id}", headers=other_reviewer["headers"]).status_code == 403
    approved = client.post(f"/api/v1/submissions/{sub_id}/approve", headers=reviewer["headers"])
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    balance = client.get("/api/v1/wallet/balance", headers=shopper["headers"]).json()
    assert balance["available_cents"] >= 5000
    with SessionLocal() as db:
        ledger = db.scalar(select(WalletLedger).where(WalletLedger.reference_key == f"submission:{sub_id}"))
        assert ledger is not None and ledger.amount_cents == 5000
    assert client.post(f"/api/v1/submissions/{sub_id}/approve", headers=reviewer["headers"]).status_code == 409

    rejected_sub = _submit(client, shopper["headers"], offer, receipt_number=f"REJ-{uuid.uuid4().hex[:8]}").json()["id"]
    short = client.post(f"/api/v1/submissions/{rejected_sub}/reject", headers=reviewer["headers"], json={"reason": "bad"})
    assert short.status_code == 422
    rejected = client.post(
        f"/api/v1/submissions/{rejected_sub}/reject", headers=reviewer["headers"], json={"reason": "Blurry receipt"}
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected" and rejected.json()["rejection_reason"] == "Blurry receipt"

    # A reviewer who owns the submission cannot review it.
    self_reviewer = _staff(client, "reviewer")
    _assign(self_reviewer["id"], store)
    own = _submit(client, self_reviewer["headers"], offer, receipt_number=f"SELF-{uuid.uuid4().hex[:8]}")
    assert own.status_code == 201, own.text
    assert client.post(f"/api/v1/submissions/{own.json()['id']}/approve", headers=self_reviewer["headers"]).status_code == 403


def test_tickets_assignment_status_messages_and_scope(client, shopper, offer):
    store, other_store = _store("Ticket Store"), _store("Other Ticket Store")
    _link_offer_store(offer["id"], store)
    agent = _staff(client, "admin")
    _assign(agent["id"], store)
    other_agent = _staff(client, "admin")
    _assign(other_agent["id"], other_store)
    super_admin = _staff(client, "super_admin")
    other_customer = _signup_shopper(client)

    submission_id = _submit(client, shopper["headers"], offer, receipt_number=f"TKT-{uuid.uuid4().hex[:8]}").json()["id"]
    ticket_resp = client.post(
        f"/api/v1/submissions/{submission_id}/ticket",
        headers=shopper["headers"],
        json={"message": "Hello support"},
    )
    assert ticket_resp.status_code == 201, ticket_resp.text
    ticket = ticket_resp.json()
    assert ticket["status"] == "open" and ticket["created_by"] == shopper["user"]["id"]
    ticket_id = ticket["id"]
    again = client.post(f"/api/v1/submissions/{submission_id}/ticket", headers=shopper["headers"])
    assert again.status_code == 200 and again.json()["id"] == ticket_id
    assert client.post(f"/api/v1/submissions/{submission_id}/ticket", headers=other_customer["headers"]).status_code == 403

    listed_owner = client.get("/api/v1/tickets", headers=shopper["headers"])
    assert listed_owner.status_code == 200 and listed_owner.json()["total"] >= 1
    assert any(t["id"] == ticket_id for t in listed_owner.json()["items"])
    assert client.get(f"/api/v1/tickets/{ticket_id}", headers=other_customer["headers"]).status_code == 403
    assert client.get("/api/v1/tickets", headers=agent["headers"]).status_code == 200
    assert client.get("/api/v1/tickets", headers=other_agent["headers"]).status_code == 200

    assigned = client.patch(
        f"/api/v1/tickets/{ticket_id}", headers=super_admin["headers"], json={"assigned_to": str(agent["id"])}
    )
    assert assigned.status_code == 200 and assigned.json()["assigned_to"] == str(agent["id"])
    assert client.get(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"]).status_code == 200
    assert client.get(f"/api/v1/tickets/{ticket_id}", headers=other_agent["headers"]).status_code == 403
    assert client.patch(
        f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"assigned_to": str(other_agent["id"])}
    ).status_code == 403
    pending = client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "pending"})
    assert pending.status_code == 200 and pending.json()["status"] == "pending"
    reopened = client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "open"})
    assert reopened.status_code == 200 and reopened.json()["status"] == "open"
    resolved = client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "resolved"})
    assert resolved.status_code == 200
    closed = client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "closed"})
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    assert client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "open"}).status_code == 409

    msgs = client.get(f"/api/v1/tickets/{ticket_id}/messages", headers=shopper["headers"])
    assert msgs.status_code == 200 and len(msgs.json()) == 1 and msgs.json()[0]["sender_role"] == "customer"
    first_id = msgs.json()[0]["id"]
    assert client.get(
        f"/api/v1/tickets/{ticket_id}/messages", headers=shopper["headers"], params={"after": first_id}
    ).json() == []
    assert client.get(f"/api/v1/tickets/{ticket_id}/messages", headers=other_customer["headers"]).status_code == 403
    closed_msg = client.post(
        f"/api/v1/tickets/{ticket_id}/messages", headers=agent["headers"], json={"body": "Too late"}
    )
    assert closed_msg.status_code == 409

    second_sub = _submit(client, shopper["headers"], offer, receipt_number=f"TKT2-{uuid.uuid4().hex[:8]}").json()["id"]
    second_ticket = client.post(f"/api/v1/submissions/{second_sub}/ticket", headers=shopper["headers"]).json()["id"]
    message = client.post(
        f"/api/v1/tickets/{second_ticket}/messages", headers=shopper["headers"], json={"body": "  More help  "}
    )
    assert message.status_code == 201 and message.json()["body"] == "More help"
    admin_msg = client.post(
        f"/api/v1/tickets/{second_ticket}/messages", headers=super_admin["headers"], json={"body": "On it"}
    )
    assert admin_msg.status_code == 201 and admin_msg.json()["sender_role"] == "super_admin"
    after = client.get(
        f"/api/v1/tickets/{second_ticket}/messages",
        headers=shopper["headers"],
        params={"after": message.json()["id"]},
    ).json()
    assert [m["body"] for m in after] == ["On it"]
