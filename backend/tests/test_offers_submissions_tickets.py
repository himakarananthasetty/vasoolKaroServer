"""Admin offer CRUD, mobile submissions/review, and ticket/chat contracts."""

from __future__ import annotations

import uuid

from sqlalchemy import update

from src.core.db import SessionLocal
from src.db.models import Offer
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


def _submit(client, headers, offer_id, *, key=None, amount=30000, metadata='{"note":"receipt"}'):
    h = dict(headers)
    h["Idempotency-Key"] = key or f"sub-key-{uuid.uuid4().hex[:10]}"
    return client.post(
        "/api/v1/submissions",
        headers=h,
        files={"image": ("receipt.png", PNG, "image/png")},
        data={"offer_id": offer_id, "amount_cents": str(amount), "metadata": metadata},
    )


def test_super_admin_offer_crud_versioning_and_soft_delete(client):
    admin = _staff(client, "super_admin")
    title = f"Admin Offer {uuid.uuid4().hex[:6]}"
    created = client.post(
        "/api/v1/admin/offers",
        headers=admin["headers"],
        json={
            "title": title,
            "retailer": "Admin Retailer",
            "category": "grocery",
            "cashback_cents": 2500,
            "budget_cents": 50000,
            "end_date": "2030-12-31",
            "status": "active",
        },
    )
    assert created.status_code == 201, created.text
    row = created.json()["data"]
    assert row["version"] == 1 and row["cashbackCents"] == 2500 and row["cashback_cents"] == 2500
    offer_id = row["id"]

    listed = client.get(
        "/api/v1/admin/offers", headers=admin["headers"], params={"search": title, "sort_by": "version", "sort_order": "desc"}
    )
    assert listed.status_code == 200
    assert any(item["id"] == offer_id for item in listed.json()["data"]["items"])

    detail = client.get(f"/api/v1/admin/offers/{offer_id}", headers=admin["headers"])
    assert detail.status_code == 200 and detail.json()["data"]["id"] == offer_id

    stale = client.patch(
        f"/api/v1/admin/offers/{offer_id}",
        headers=admin["headers"],
        json={"title": "Stale edit", "version": 99},
    )
    assert stale.status_code == 409
    assert stale.json()["current"]["id"] == offer_id

    patched = client.patch(
        f"/api/v1/admin/offers/{offer_id}",
        headers=admin["headers"],
        json={"title": title + " updated", "budget_cents": 70000, "version": 1},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["version"] == 2

    deleted = client.delete(f"/api/v1/admin/offers/{offer_id}", headers=admin["headers"])
    assert deleted.status_code == 200, deleted.text
    assert client.get(f"/api/v1/admin/offers/{offer_id}", headers=admin["headers"]).status_code == 404
    assert client.delete(f"/api/v1/admin/offers/{offer_id}", headers=admin["headers"]).status_code == 409
    listed_after = client.get("/api/v1/admin/offers", headers=admin["headers"], params={"search": title})
    assert all(item["id"] != offer_id for item in listed_after.json()["data"]["items"])


def test_offer_crud_is_store_scoped_for_admins(client):
    store_a, store_b = _store("Offer Store A"), _store("Offer Store B")
    admin_a, admin_b = _staff(client, "admin"), _staff(client, "admin")
    _assign(admin_a["id"], store_a)
    _assign(admin_b["id"], store_b)
    created = client.post(
        "/api/v1/admin/offers",
        headers=admin_a["headers"],
        json={
            "title": "Scoped Offer",
            "retailer": "Unique Retailer Not In Users",
            "category": "retail",
            "cashback_cents": 500,
            "budget_cents": 5000,
            "end_date": "2030-12-31",
            "status": "active",
        },
    )
    assert created.status_code == 201, created.text
    offer_id = created.json()["data"]["id"]
    assert client.get(f"/api/v1/admin/offers/{offer_id}", headers=admin_a["headers"]).status_code == 200
    assert client.get(f"/api/v1/admin/offers/{offer_id}", headers=admin_b["headers"]).status_code == 403
    assert (
        client.patch(
            f"/api/v1/admin/offers/{offer_id}", headers=admin_b["headers"], json={"title": "Nope", "version": 1}
        ).status_code
        == 403
    )
    assert client.delete(f"/api/v1/admin/offers/{offer_id}", headers=admin_b["headers"]).status_code == 403
    items_b = client.get("/api/v1/admin/offers", headers=admin_b["headers"], params={"search": "Scoped Offer"}).json()["data"][
        "items"
    ]
    assert all(item["id"] != offer_id for item in items_b)


def test_submission_upload_idempotency_visibility_and_cancel(client, shopper, offer):
    other = _signup_shopper(client)
    key = f"idem-{uuid.uuid4().hex[:10]}"
    first = _submit(client, shopper["headers"], offer["id"], key=key)
    assert first.status_code == 201, first.text
    row = first.json()["data"]
    assert row["status"] == "pending" and row["metadata"] == {"note": "receipt"}
    replay = _submit(client, shopper["headers"], offer["id"], key=key)
    assert replay.status_code == 201 and replay.json()["data"]["id"] == row["id"]

    assert client.get(f"/api/v1/submissions/{row['id']}", headers=shopper["headers"]).status_code == 200
    assert client.get(f"/api/v1/submissions/{row['id']}", headers=other["headers"]).status_code == 404
    assert (
        client.get(f"/api/v1/submissions/{row['id']}", headers=shopper["headers"], params={}).json()["data"]["status"]
        == "pending"
    )

    denied_cancel = client.post(f"/api/v1/submissions/{row['id']}/cancel", headers=other["headers"])
    assert denied_cancel.status_code in (403, 404)
    cancelled = client.post(f"/api/v1/submissions/{row['id']}/cancel", headers=shopper["headers"])
    assert cancelled.status_code == 200 and cancelled.json()["data"]["status"] == "cancelled"
    assert client.post(f"/api/v1/submissions/{row['id']}/cancel", headers=shopper["headers"]).status_code == 409

    bad_image = client.post(
        "/api/v1/submissions",
        headers={**shopper["headers"], "Idempotency-Key": f"bad-{uuid.uuid4().hex[:8]}"},
        files={"image": ("bad.txt", b"not an image", "text/plain")},
        data={"offer_id": offer["id"], "amount_cents": "1000"},
    )
    assert bad_image.status_code == 415


def test_submission_review_roles_transitions_and_self_approval(client, shopper, offer):
    store = _store("Review Store")
    _link_offer_store(offer["id"], store)
    reviewer = _staff(client, "reviewer")
    _assign(reviewer["id"], store)
    other_store_reviewer = _staff(client, "reviewer")
    _assign(other_store_reviewer["id"], _store("Other Review Store"))

    created = _submit(client, shopper["headers"], offer["id"])
    sub_id = created.json()["data"]["id"]
    assert client.post(f"/api/v1/admin/submissions/{sub_id}/approve", headers=reviewer["headers"]).status_code == 409
    assert client.get(f"/api/v1/submissions/{sub_id}", headers=reviewer["headers"]).status_code == 200
    assert client.get(f"/api/v1/submissions/{sub_id}", headers=other_store_reviewer["headers"]).status_code == 403

    started = client.post(f"/api/v1/admin/submissions/{sub_id}/start-review", headers=reviewer["headers"])
    assert started.status_code == 200 and started.json()["data"]["status"] == "in_review"
    approved = client.post(f"/api/v1/admin/submissions/{sub_id}/approve", headers=reviewer["headers"])
    assert approved.status_code == 200 and approved.json()["data"]["status"] == "approved"

    rejected_sub = _submit(client, shopper["headers"], offer["id"]).json()["data"]["id"]
    client.post(f"/api/v1/admin/submissions/{rejected_sub}/start-review", headers=reviewer["headers"])
    bad_reason = client.post(
        f"/api/v1/admin/submissions/{rejected_sub}/reject", headers=reviewer["headers"], json={"reason": "x"}
    )
    assert bad_reason.status_code == 422
    rejected = client.post(
        f"/api/v1/admin/submissions/{rejected_sub}/reject", headers=reviewer["headers"], json={"reason": "Duplicate receipt"}
    )
    assert rejected.status_code == 200 and rejected.json()["data"]["reason"] == "Duplicate receipt"

    # A reviewer who also owns the submission cannot review it.
    self_reviewer = _staff(client, "reviewer")
    _assign(self_reviewer["id"], store)
    own = _submit(client, self_reviewer["headers"], offer["id"])
    own_id = own.json()["data"]["id"]
    assert client.post(f"/api/v1/admin/submissions/{own_id}/start-review", headers=self_reviewer["headers"]).status_code == 403


def test_tickets_assignment_status_messages_and_scope(client, shopper, offer):
    store, other_store = _store("Ticket Store"), _store("Other Ticket Store")
    _link_offer_store(offer["id"], store)
    agent = _staff(client, "admin")
    _assign(agent["id"], store)
    other_agent = _staff(client, "admin")
    _assign(other_agent["id"], other_store)
    super_admin = _staff(client, "super_admin")
    other_customer = _signup_shopper(client)

    submission_id = _submit(client, shopper["headers"], offer["id"]).json()["data"]["id"]
    ticket = client.post(f"/api/v1/submissions/{submission_id}/ticket", headers=shopper["headers"])
    assert ticket.status_code == 201
    ticket_id = ticket.json()["data"]["id"]
    again = client.post(f"/api/v1/submissions/{submission_id}/ticket", headers=shopper["headers"])
    assert again.status_code == 200 and again.json()["data"]["id"] == ticket_id
    assert client.post(f"/api/v1/submissions/{submission_id}/ticket", headers=other_customer["headers"]).status_code == 403

    listed_owner = client.get("/api/v1/tickets", headers=shopper["headers"])
    assert listed_owner.status_code == 200 and any(t["id"] == ticket_id for t in listed_owner.json()["data"]["items"])
    listed_agent = client.get("/api/v1/tickets", headers=agent["headers"])
    assert any(t["id"] == ticket_id for t in listed_agent.json()["data"]["items"])
    listed_other = client.get("/api/v1/tickets", headers=other_agent["headers"])
    assert all(t["id"] != ticket_id for t in listed_other.json()["data"]["items"])
    assert client.get(f"/api/v1/tickets/{ticket_id}", headers=other_customer["headers"]).status_code == 403
    assert client.get(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"]).status_code == 403

    assigned = client.patch(
        f"/api/v1/tickets/{ticket_id}", headers=super_admin["headers"], json={"assigned_to": str(agent["id"])}
    )
    assert assigned.status_code == 200 and assigned.json()["data"]["assigned_to"] == str(agent["id"])
    assert (
        client.patch(
            f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"assigned_to": str(other_agent["id"])}
        ).status_code
        == 403
    )
    started = client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "in_progress"})
    assert started.status_code == 200 and started.json()["data"]["status"] == "in_progress"
    resolved = client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "resolved"})
    assert resolved.status_code == 200 and resolved.json()["data"]["status"] == "resolved"
    assert client.patch(f"/api/v1/tickets/{ticket_id}", headers=agent["headers"], json={"status": "open"}).status_code == 409

    first_msg = client.post(f"/api/v1/tickets/{ticket_id}/messages", headers=shopper["headers"], json={"body": "Hello support"})
    assert first_msg.status_code == 201 and first_msg.json()["data"]["sender_role"] == "user"
    second_msg = client.post(
        f"/api/v1/tickets/{ticket_id}/messages", headers=agent["headers"], json={"body": "We are checking"}
    )
    assert second_msg.status_code == 201 and second_msg.json()["data"]["sender_role"] == "admin"
    messages = client.get(f"/api/v1/tickets/{ticket_id}/messages", headers=shopper["headers"])
    assert messages.status_code == 200 and len(messages.json()["data"]["items"]) == 2
    after = client.get(
        f"/api/v1/tickets/{ticket_id}/messages",
        headers=shopper["headers"],
        params={"after": first_msg.json()["data"]["id"]},
    )
    assert [m["body"] for m in after.json()["data"]["items"]] == ["We are checking"]
    assert client.get(f"/api/v1/tickets/{ticket_id}/messages", headers=other_customer["headers"]).status_code == 403
    assert (
        client.post(
            f"/api/v1/tickets/{ticket_id}/messages", headers=other_customer["headers"], json={"body": "Intrude"}
        ).status_code
        == 403
    )
