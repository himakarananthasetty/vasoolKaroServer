"""Admin-backend-handoff contract tests for the admin API surface."""

from __future__ import annotations

import uuid

from sqlalchemy import update

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.db.models import UserRole as UserRoleAssignment


def _rn(base: str) -> str:
    return f"{base}-{uuid.uuid4().hex[:8]}"


def _mk_admin(client, role="super_admin"):
    email = f"admin-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    with SessionLocal() as db:
        user, _s, _r = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name="Admin",
            account_type="shopper",
            business_name=None,
            date_of_birth=None,
        )
        db.execute(update(UserRoleAssignment).where(UserRoleAssignment.user_id == user.id).values(role=role))
        db.commit()
    r = client.post("/api/v1/auth/login", json={"email": email, "password": "Str0ng!pass9"})
    assert r.status_code == 200
    return {"headers": {"Authorization": f"Bearer {r.json()['access_token']}"}, "email": email}


def test_me_exposes_role_and_admin_level(client):
    admin = _mk_admin(client)
    me = client.get("/api/v1/me", headers=admin["headers"]).json()
    assert me["role"] == "super_admin"
    assert me["admin_level"] == "super_admin"


def test_dashboard_overview_envelope(client, shopper, offer):
    admin = _mk_admin(client)
    r = client.get("/api/v1/admin/dashboard/overview", headers=admin["headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True
    data = body["data"]
    assert {"metrics", "activitySeries", "cashbackGoal", "recentReceipts", "topRetailers", "activities"} <= set(data)
    assert data["cashbackGoal"]["percent"] >= 0
    assert len(data["activitySeries"]) == 7
    assert any(m["label"] == "Active customers" for m in data["metrics"])


def test_admin_can_read_customers_and_super_create(client, shopper):
    admin = _mk_admin(client, role="admin")
    r = client.get("/api/v1/admin/customers", headers=admin["headers"])
    assert r.status_code == 200
    body = r.json()
    assert "items" in body and body["total"] >= 1
    item = next(i for i in body["items"] if i["email"] == shopper["user"]["email"])
    assert item["status"] == "active"
    assert item["receipts"] == 0
    assert item["balanceCents"] == 0
    assert "password_hash" not in item
    # admin (not super_admin) cannot create customers
    denied = client.post("/api/v1/admin/customers", headers=admin["headers"], json={"full_name": "X", "email": "x@y.zz"})
    assert denied.status_code == 403


def test_super_admin_create_customer(client):
    admin = _mk_admin(client)
    email = f"new-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(
        "/api/v1/admin/customers", headers=admin["headers"], json={"full_name": "Ravi Kumar", "email": email.upper()}
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["success"] is True and body["data"]["id"]
    assert "password" not in r.text.lower() or "password_hash" not in r.text
    # duplicate rejected
    dup = client.post("/api/v1/admin/customers", headers=admin["headers"], json={"full_name": "Ravi Kumar", "email": email})
    assert dup.status_code == 409
    # unknown privileged fields rejected
    bad = client.post(
        "/api/v1/admin/customers",
        headers=admin["headers"],
        json={"full_name": "X", "email": f"x{uuid.uuid4().hex[:6]}@e.com", "role": "super_admin"},
    )
    assert bad.status_code == 422


def test_super_admin_create_retailer(client):
    admin = _mk_admin(client)
    email = f"vendor-{uuid.uuid4().hex[:8]}@example.com"
    r = client.post(
        "/api/v1/admin/retailers",
        headers=admin["headers"],
        json={"owner_name": "Vijay Kumar", "email": email, "business_name": "VasoolKaro India"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["data"]["id"]
    listed = client.get("/api/v1/admin/retailers", headers=admin["headers"]).json()
    assert any(x["name"] == "VasoolKaro India" and x["owner"] == "Vijay Kumar" for x in listed["data"]["items"])
    assert listed["success"] is True and listed["meta"]["total"] >= 1


def test_offers_list(client, offer):
    admin = _mk_admin(client)
    r = client.get("/api/v1/admin/offers", headers=admin["headers"], params={"page_size": 100, "search": "Test Cashback"})
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert any(o["title"] == "Test Cashback" and o["status"] == "active" for o in items)
    o = next(o for o in items if o["title"] == "Test Cashback")
    assert o["cashbackCents"] == 5000 and o["budgetCents"] == 100000 and o["spentCents"] >= 0 and o["claims"] >= 0


def test_receipts_list_envelope_and_read_only(client, shopper, offer):
    admin = _mk_admin(client)
    client.post(
        "/api/v1/claims/receipts",
        headers=shopper["headers"],
        json={
            "offer_id": offer["id"],
            "merchant_name": "Test Stores",
            "purchase_date": "2026-11-10",
            "total_cents": 30000,
            "receipt_number": _rn("INV"),
        },
    )
    r = client.get("/api/v1/admin/receipts", headers=admin["headers"])
    assert r.status_code == 200
    items = r.json()["items"]
    assert items and {"amountCents", "cashbackCents", "customer", "merchant", "offer", "submitted", "status"} <= set(items[0])


def test_reports_descriptors(client):
    admin = _mk_admin(client)
    r = client.get("/api/v1/admin/reports", headers=admin["headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["success"] and body["data"]["items"]
    assert body["data"]["items"][0]["id"] == "cashback-summary"


def test_audit_logs_super_only(client, shopper):
    admin = _mk_admin(client, role="admin")
    denied = client.get("/api/v1/admin/audit-logs", headers=admin["headers"])
    assert denied.status_code == 403
    super_admin = _mk_admin(client)
    r = client.get("/api/v1/admin/audit-logs", headers=super_admin["headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True
    assert {"eventsThisMonth", "attributedPercent", "unresolvedAnomalies", "entries"} <= set(body["data"])
    assert body["meta"]["page"] == 1
    # shopper forbidden
    assert client.get("/api/v1/admin/audit-logs", headers=shopper["headers"]).status_code == 403


def test_system_settings_crud_super_only(client):
    super_admin = _mk_admin(client)
    admin = _mk_admin(client, role="admin")
    assert client.get("/api/v1/super-admin/system/settings", headers=admin["headers"]).status_code == 403

    r = client.get("/api/v1/super-admin/system/settings", headers=super_admin["headers"])
    assert r.status_code == 200
    items = r.json()["data"]["items"]
    assert any(s["key"] == "receipts.manual_review" for s in items)
    assert {"key", "label", "description", "enabled"} <= set(items[0])

    patched = client.patch(
        "/api/v1/super-admin/system/settings/receipts.manual_review",
        headers=super_admin["headers"],
        json={"enabled": False},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["data"]["enabled"] is False
    # unknown key 404
    assert (
        client.patch(
            "/api/v1/super-admin/system/settings/nope.nope", headers=super_admin["headers"], json={"enabled": True}
        ).status_code
        == 404
    )
    # unknown key cannot be inserted
    assert (
        client.patch(
            "/api/v1/super-admin/system/settings/evil", headers=super_admin["headers"], json={"enabled": True}
        ).status_code
        == 404
    )


def test_payout_execution_idempotent_and_atomic(client, shopper, offer):
    admin = _mk_admin(client)
    # fund + request payout
    client.post(
        "/api/v1/claims/receipts",
        headers=shopper["headers"],
        json={
            "offer_id": offer["id"],
            "merchant_name": "Test Stores",
            "purchase_date": "2026-11-10",
            "total_cents": 30000,
            "receipt_number": _rn("INV"),
        },
    )
    payout = client.post(
        "/api/v1/wallet/payouts",
        headers={**shopper["headers"], "Idempotency-Key": _rn("key")},
        json={"method": "UPI", "upi_id": "user@upi"},
    ).json()
    ref = _rn("TXN")

    # cancel then cannot complete
    cancelled = client.post(
        f"/api/v1/admin/payouts/{payout['id']}/cancel",
        headers=admin["headers"],
        json={"reason": "Bank account details need correction"},
    )
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == "CANCELLED"
    again_cancel = client.post(
        f"/api/v1/admin/payouts/{payout['id']}/cancel", headers=admin["headers"], json={"reason": "second try"}
    )
    assert again_cancel.status_code == 409
    cant_pay_cancelled = client.post(
        f"/api/v1/admin/payouts/{payout['id']}/complete", headers=admin["headers"], json={"payment_reference": ref}
    )
    assert cant_pay_cancelled.status_code == 409

    # fresh payout -> complete twice
    payout2 = client.post(
        "/api/v1/wallet/payouts",
        headers={**shopper["headers"], "Idempotency-Key": _rn("key")},
        json={"method": "UPI", "upi_id": "user@upi"},
    ).json()
    done = client.post(
        f"/api/v1/admin/payouts/{payout2['id']}/complete", headers=admin["headers"], json={"payment_reference": ref}
    )
    assert done.status_code == 200 and done.json()["status"] == "PAID"
    again = client.post(
        f"/api/v1/admin/payouts/{payout2['id']}/complete", headers=admin["headers"], json={"payment_reference": _rn("TXN")}
    )
    assert again.status_code == 409

    # ledger not duplicated: balance stable
    bal = client.get("/api/v1/wallet/balance", headers=shopper["headers"]).json()
    assert bal["lifetime_earned_cents"] == 5000
    assert bal["available_cents"] == 0
