"""Reports API: overview, trends, tables, scoping, validation and exports."""

from __future__ import annotations

import io
import uuid as _uuid
import zipfile
from datetime import UTC, datetime

from sqlalchemy import select

from src.core.db import SessionLocal
from src.db.models import AuditLog, Payout, PayoutEntry, Receipt, WalletLedger
from tests.test_stores_foundation import _assign, _staff, _store


def _seed_receipt(
    store_id: _uuid.UUID,
    user_id: _uuid.UUID,
    offer_id: _uuid.UUID,
    *,
    status: str = "APPROVED",
    amount_cents: int = 30000,
    cashback_cents: int = 5000,
    credit_ledger: bool = True,
) -> tuple[_uuid.UUID, _uuid.UUID | None]:
    now = datetime.now(UTC)
    receipt_id = _uuid.uuid4()
    ledger_id = _uuid.uuid4() if credit_ledger and status in ("APPROVED", "PAID") else None
    with SessionLocal() as db:
        db.add(
            Receipt(
                id=receipt_id,
                user_id=user_id,
                offer_id=offer_id,
                store_id=store_id,
                merchant_name="Test Stores",
                purchase_date=now.date(),
                total_cents=amount_cents,
                receipt_number=f"RPT-{_uuid.uuid4().hex[:8]}",
                fingerprint=_uuid.uuid4().hex,
                status=status,
                cashback_cents=cashback_cents,
                submitted_at=now,
                decided_at=now if status in ("APPROVED", "PAID", "REJECTED") else None,
            )
        )
        if ledger_id is not None:
            db.add(
                WalletLedger(
                    id=ledger_id,
                    user_id=user_id,
                    store_id=store_id,
                    entry_type="RECEIPT_CASHBACK",
                    amount_cents=cashback_cents,
                    source_id=receipt_id,
                    reference_key=f"receipt:{receipt_id}",
                    description="Reports test cashback",
                    created_at=now,
                )
            )
        db.commit()
    return receipt_id, ledger_id


def _seed_payout(
    store_id: _uuid.UUID,
    user_id: _uuid.UUID,
    *,
    ledger_id: _uuid.UUID,
    amount_cents: int = 2000,
    status: str = "REQUESTED",
) -> _uuid.UUID:
    now = datetime.now(UTC)
    payout_id = _uuid.uuid4()
    with SessionLocal() as db:
        payout = Payout(
            id=payout_id,
            user_id=user_id,
            method="UPI",
            upi_id="user@upi",
            amount_cents=amount_cents,
            status=status,
            payment_reference=f"UPI-{_uuid.uuid4().hex[:8]}" if status == "PAID" else None,
            settled_at=now if status in ("PAID", "CANCELLED") else None,
            note="cancelled" if status == "CANCELLED" else None,
            requested_at=now,
        )
        db.add(payout)
        db.flush()
        db.add(PayoutEntry(ledger_id=ledger_id, payout_id=payout_id))
        db.commit()
    return payout_id


def _shopper(client) -> dict:
    email = f"reports-shopper-{_uuid.uuid4().hex[:10]}@test.vasoolkaro"
    r = client.post(
        "/api/v1/auth/signup",
        json={
            "email": email,
            "password": "Str0ng!pass9",
            "full_name": "Report Shopper",
            "account_type": "shopper",
            "date_of_birth": "1995-06-15",
        },
    )
    assert r.status_code == 201, r.text
    data = r.json()
    return {"headers": {"Authorization": f"Bearer {data['access_token']}"}, "user": data["user"]}


def test_reports_overview_trends_store_performance_and_scope(client, shopper, retailer, offer):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")
    unassigned = _staff(client, "admin")
    store_a = _store("Reports Store A", "Delhi")
    store_b = _store("Reports Store B", "Mumbai")
    _assign(admin["id"], store_a)

    uid = _uuid.UUID(shopper["user"]["id"])
    offer_id = _uuid.UUID(offer["id"])
    _, ledger_id = _seed_receipt(store_a, uid, offer_id, status="APPROVED", cashback_cents=5000)
    _seed_receipt(store_a, uid, offer_id, status="REJECTED", cashback_cents=0, credit_ledger=False)
    assert ledger_id is not None
    _seed_payout(store_a, uid, ledger_id=ledger_id, amount_cents=2000, status="PAID")

    overview = client.get(f"/api/v1/reports/overview?store_id={store_a}&period=last_30_days", headers=admin["headers"])
    assert overview.status_code == 200, overview.text
    data = overview.json()["data"]
    assert data["receipts"] == {"submitted": 2, "approved": 1, "rejected": 1, "pending": 0}
    assert data["cashback"] == {
        "issued_cents": 5000,
        "redeemed_cents": 2000,
        "outstanding_cents": 3000,
    }
    assert data["payouts"] == {"total_cents": 2000, "pending_count": 0}
    assert data["users"] == 1
    assert data["retailers"] == 1
    assert data["active_offers"] >= 1

    # Admin omitting store_id aggregates only their assigned stores (store_a).
    aggregate = client.get("/api/v1/reports/overview?period=last_30_days", headers=admin["headers"])
    assert aggregate.status_code == 200
    assert aggregate.json()["data"]["receipts"] == data["receipts"]
    assert aggregate.json()["data"]["cashback"] == data["cashback"]

    denied = client.get(f"/api/v1/reports/overview?store_id={store_b}", headers=admin["headers"])
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "store_access_denied"

    empty = client.get(f"/api/v1/reports/overview?store_id={store_b}", headers=super_admin["headers"])
    assert empty.status_code == 200
    assert empty.json()["data"]["receipts"]["submitted"] == 0

    missing = client.get(f"/api/v1/reports/overview?store_id={_uuid.uuid4()}", headers=super_admin["headers"])
    assert missing.status_code == 404

    no_stores = client.get("/api/v1/reports/overview", headers=unassigned["headers"])
    assert no_stores.status_code == 200
    assert no_stores.json()["data"]["receipts"]["submitted"] == 0
    perf_empty = client.get("/api/v1/reports/store-performance", headers=unassigned["headers"])
    assert perf_empty.json()["data"] == {"items": [], "total": 0}

    trends = client.get(f"/api/v1/reports/trends?store_id={store_a}&period=last_7_days", headers=admin["headers"])
    assert trends.status_code == 200, trends.text
    trend_data = trends.json()["data"]
    assert trend_data["granularity"] == "day"
    assert len(trend_data["points"]) == 7
    assert sum(point["receipts_submitted"] for point in trend_data["points"]) == 2
    assert sum(point["receipts_approved"] for point in trend_data["points"]) == 1
    assert sum(point["receipts_rejected"] for point in trend_data["points"]) == 1
    assert sum(point["cashback_issued_cents"] for point in trend_data["points"]) == 5000
    assert sum(point["cashback_redeemed_cents"] for point in trend_data["points"]) == 2000
    assert set(trend_data["points"][0]) == {
        "date",
        "receipts_submitted",
        "receipts_approved",
        "receipts_rejected",
        "cashback_issued_cents",
        "cashback_redeemed_cents",
        "payouts_total_cents",
        "payouts_count",
    }

    perf = client.get(f"/api/v1/reports/store-performance?store_id={store_a}", headers=admin["headers"])
    assert perf.status_code == 200, perf.text
    rows = perf.json()["data"]["items"]
    assert len(rows) == 1
    row = rows[0]
    assert row["store_id"] == str(store_a)
    assert row["store_name"] == "Reports Store A"
    assert row["receipts_submitted"] == 2
    assert row["receipts_approved"] == 1
    assert row["approval_rate"] == 0.5
    assert row["cashback_issued_cents"] == 5000
    assert row["payouts_total_cents"] == 2000
    assert row["active_users"] == 1

    # Store-performance for Admin only includes assigned stores (never store_b).
    perf_admin = client.get("/api/v1/reports/store-performance", headers=admin["headers"])
    assert perf_admin.status_code == 200
    assert [item["store_id"] for item in perf_admin.json()["data"]["items"]] == [str(store_a)]

    perf_super = client.get("/api/v1/reports/store-performance", headers=super_admin["headers"])
    assert perf_super.status_code == 200
    assert any(item["store_id"] == str(store_b) for item in perf_super.json()["data"]["items"])


def test_reports_tables_pagination_search_sort_status_and_shapes(client, shopper, retailer, offer):
    super_admin = _staff(client, "super_admin")
    store_id = _store("Reports Table Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    offer_id = _uuid.UUID(offer["id"])
    receipt_approved, ledger_id = _seed_receipt(
        store_id, uid, offer_id, status="APPROVED", amount_cents=30000, cashback_cents=5000
    )
    receipt_pending, _ = _seed_receipt(
        store_id, uid, offer_id, status="REVIEWING", amount_cents=50000, cashback_cents=0, credit_ledger=False
    )
    assert ledger_id is not None

    receipts = client.get(f"/api/v1/reports/receipts?store_id={store_id}&period=last_30_days", headers=super_admin["headers"])
    assert receipts.status_code == 200, receipts.text
    payload = receipts.json()
    assert payload["data"]["total"] == 2
    assert payload["meta"]["total"] == 2
    assert {item["id"] for item in payload["data"]["items"]} == {str(receipt_approved), str(receipt_pending)}
    first = next(item for item in payload["data"]["items"] if item["id"] == str(receipt_approved))
    assert first["customer_name"] == "Test User"
    assert first["retailer_name"] == "Test Stores"
    assert first["offer_title"] == "Test Cashback"
    assert first["amount_cents"] == 30000
    assert first["cashback_cents"] == 5000
    assert first["status"] == "approved"
    assert first["store_name"] == "Reports Table Store"
    assert first["submitted_at"].endswith("Z")
    assert first["reviewed_at"].endswith("Z")

    filtered = client.get(f"/api/v1/reports/receipts?store_id={store_id}&status=approved", headers=super_admin["headers"])
    assert filtered.json()["data"]["total"] == 1
    assert filtered.json()["data"]["items"][0]["id"] == str(receipt_approved)

    pending = client.get(f"/api/v1/reports/receipts?store_id={store_id}&status=pending", headers=super_admin["headers"])
    assert pending.json()["data"]["total"] == 1
    assert pending.json()["data"]["items"][0]["id"] == str(receipt_pending)

    sorted_page = client.get(
        f"/api/v1/reports/receipts?store_id={store_id}&sort_by=amount_cents&sort_order=asc&page=1&page_size=1",
        headers=super_admin["headers"],
    )
    assert sorted_page.status_code == 200
    assert len(sorted_page.json()["data"]["items"]) == 1
    assert sorted_page.json()["data"]["items"][0]["amount_cents"] == 30000
    assert sorted_page.json()["meta"]["page_size"] == 1

    searched = client.get(
        f"/api/v1/reports/receipts?store_id={store_id}&search={receipt_pending}", headers=super_admin["headers"]
    )
    assert searched.json()["data"]["total"] == 1
    assert searched.json()["data"]["items"][0]["id"] == str(receipt_pending)

    # Manual cashback grant adds a cashback transaction + ledger row.
    grant = client.post(
        f"/api/v1/stores/{store_id}/users/{uid}/cashback/grant",
        headers=super_admin["headers"],
        json={"amountCents": 1500, "reason": "Goodwill report grant", "idempotency_key": f"report-{_uuid.uuid4().hex[:12]}"},
    )
    assert grant.status_code == 200, grant.text

    cashback = client.get(f"/api/v1/reports/cashback?store_id={store_id}&period=last_30_days", headers=super_admin["headers"])
    assert cashback.status_code == 200, cashback.text
    cashback_rows = cashback.json()["data"]["items"]
    assert cashback.json()["data"]["total"] >= 2
    manual = next(row for row in cashback_rows if row["reason"] == "Goodwill report grant")
    assert manual["type"] == "grant"
    assert manual["recipient_type"] == "user"
    assert manual["recipient_name"] == "Test User"
    assert manual["amount_cents"] == 1500
    assert manual["performed_by"] is not None
    assert manual["store_name"] == "Reports Table Store"
    assert manual["created_at"].endswith("Z")
    receipt_credit = next(row for row in cashback_rows if row["amount_cents"] == 5000)
    assert receipt_credit["type"] == "grant"
    assert receipt_credit["balance_cents"] >= 5000
    searched_cashback = client.get(
        f"/api/v1/reports/cashback?store_id={store_id}&search=Goodwill", headers=super_admin["headers"]
    )
    assert searched_cashback.json()["data"]["total"] == 1

    retailers = client.get(f"/api/v1/reports/retailers?store_id={store_id}&period=last_30_days", headers=super_admin["headers"])
    assert retailers.status_code == 200, retailers.text
    retailer_row = next(row for row in retailers.json()["data"]["items"] if row["retailer_id"] == retailer["user"]["id"])
    assert retailer_row["retailer_name"] == "Test Stores"
    assert retailer_row["receipts_count"] == 2
    assert retailer_row["approval_rate"] == 0.5
    assert retailer_row["cashback_issued_cents"] == 5000
    assert retailer_row["active_offers"] >= 1
    retailer_search = client.get(
        f"/api/v1/reports/retailers?store_id={store_id}&search=Test%20Stores", headers=super_admin["headers"]
    )
    assert retailer_search.json()["data"]["total"] >= 1

    offers = client.get(f"/api/v1/reports/offers?store_id={store_id}&period=last_30_days", headers=super_admin["headers"])
    assert offers.status_code == 200, offers.text
    offer_row = next(row for row in offers.json()["data"]["items"] if row["offer_id"] == offer["id"])
    assert offer_row["offer_title"] == "Test Cashback"
    assert offer_row["retailer_name"] == "Test Stores"
    assert offer_row["status"] == "active"
    assert offer_row["claims"] == 2
    assert offer_row["claims_approved"] == 1
    assert offer_row["cashback_issued_cents"] == 5000
    assert offer_row["budget_cents"] == 100000
    assert offer_row["budget_utilization"] == 0.05
    assert offer_row["starts_at"].endswith("Z")
    assert offer_row["ends_at"].endswith("Z")
    offer_search = client.get(f"/api/v1/reports/offers?store_id={store_id}&search=Cashback", headers=super_admin["headers"])
    assert offer_search.json()["data"]["total"] == 1

    payout_id = _seed_payout(store_id, uid, ledger_id=ledger_id, amount_cents=2000, status="REQUESTED")
    payouts = client.get(f"/api/v1/reports/payouts?store_id={store_id}&period=last_30_days", headers=super_admin["headers"])
    assert payouts.status_code == 200, payouts.text
    payout_row = next(row for row in payouts.json()["data"]["items"] if row["id"] == str(payout_id))
    assert payout_row["customer_name"] == "Test User"
    assert payout_row["method"] == "upi"
    assert payout_row["status"] == "requested"
    assert payout_row["amount_cents"] == 2000
    assert payout_row["reference"] is None
    assert payout_row["completed_at"] is None
    assert payout_row["store_name"] == "Reports Table Store"
    assert payout_row["requested_at"].endswith("Z")
    payout_filtered = client.get(
        f"/api/v1/reports/payouts?store_id={store_id}&status=requested", headers=super_admin["headers"]
    )
    assert payout_filtered.json()["data"]["total"] == 1
    payout_search = client.get(
        f"/api/v1/reports/payouts?store_id={store_id}&search={payout_id}", headers=super_admin["headers"]
    )
    assert payout_search.json()["data"]["total"] == 1


def test_reports_validation_and_row_scope(client, shopper, offer):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")
    store_id = _store("Reports Validation Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    _seed_receipt(store_id, uid, _uuid.UUID(offer["id"]))

    unknown = client.get(f"/api/v1/reports/overview?store_id={store_id}&bogus=1", headers=super_admin["headers"])
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "validation_error"

    bad_period = client.get("/api/v1/reports/overview?period=fortnight", headers=super_admin["headers"])
    assert bad_period.status_code == 422
    assert bad_period.json()["error"]["code"] == "validation_error"
    assert "period must be one of" in bad_period.json()["message"]

    bad_sort = client.get(f"/api/v1/reports/receipts?store_id={store_id}&sort_by=secret_column", headers=super_admin["headers"])
    assert bad_sort.status_code == 422
    assert bad_sort.json()["error"]["code"] == "validation_error"

    bad_status = client.get(f"/api/v1/reports/overview?store_id={store_id}&status=approved", headers=super_admin["headers"])
    assert bad_status.status_code == 422
    assert bad_status.json()["error"]["code"] == "validation_error"

    bad_order = client.get(f"/api/v1/reports/receipts?store_id={store_id}&sort_order=sideways", headers=super_admin["headers"])
    assert bad_order.status_code == 422

    clamped = client.get(f"/api/v1/reports/receipts?store_id={store_id}&page_size=500", headers=super_admin["headers"])
    assert clamped.status_code == 200
    assert clamped.json()["meta"]["page_size"] == 100

    denied = client.get(f"/api/v1/reports/receipts?store_id={store_id}", headers=admin["headers"])
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "store_access_denied"

    custom = client.get(
        f"/api/v1/reports/overview?store_id={store_id}&period=custom&start_date=2020-01-01&end_date=2020-01-02",
        headers=super_admin["headers"],
    )
    assert custom.status_code == 200
    assert custom.json()["data"]["receipts"]["submitted"] == 0

    bad_range = client.get(
        f"/api/v1/reports/overview?store_id={store_id}&period=custom&start_date=2020-01-05&end_date=2020-01-02",
        headers=super_admin["headers"],
    )
    assert bad_range.status_code == 422
    assert bad_range.json()["error"]["code"] == "validation_error"


def test_reports_export_formats_scope_and_audit(client, shopper, offer):
    super_admin = _staff(client, "super_admin")
    admin = _staff(client, "admin")
    store_id = _store("Reports Export Store")
    uid = _uuid.UUID(shopper["user"]["id"])
    _seed_receipt(store_id, uid, _uuid.UUID(offer["id"]))

    csv_response = client.get(
        f"/api/v1/reports/export?report=receipts&format=csv&store_id={store_id}&period=last_30_days",
        headers=super_admin["headers"],
    )
    assert csv_response.status_code == 200, csv_response.text
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert 'filename="receipt-report-' in csv_response.headers["content-disposition"]
    assert ".csv" in csv_response.headers["content-disposition"]
    csv_body = csv_response.text
    assert "customer_name" in csv_body
    assert "Test User" in csv_body

    xlsx_response = client.get(
        f"/api/v1/reports/export?report=receipts&format=xlsx&store_id={store_id}", headers=super_admin["headers"]
    )
    assert xlsx_response.status_code == 200
    assert "spreadsheetml" in xlsx_response.headers["content-type"]
    assert xlsx_response.content.startswith(b"PK")
    with zipfile.ZipFile(io.BytesIO(xlsx_response.content)) as archive:
        assert "xl/worksheets/sheet1.xml" in archive.namelist()

    pdf_response = client.get(
        f"/api/v1/reports/export?report=receipts&format=pdf&store_id={store_id}", headers=super_admin["headers"]
    )
    assert pdf_response.status_code == 200
    assert pdf_response.headers["content-type"] == "application/pdf"
    assert pdf_response.content.startswith(b"%PDF-1.4")
    assert b"%%EOF" in pdf_response.content[-32:]

    overview_csv = client.get(
        f"/api/v1/reports/export?report=overview&format=csv&store_id={store_id}", headers=super_admin["headers"]
    )
    assert overview_csv.status_code == 200
    assert "receipts.submitted" in overview_csv.text

    filtered_export = client.get(
        f"/api/v1/reports/export?report=receipts&format=csv&store_id={store_id}&search=no-such-customer",
        headers=super_admin["headers"],
    )
    assert filtered_export.status_code == 200
    assert "no-such-customer" not in filtered_export.text

    with SessionLocal() as db:
        audits = db.scalars(select(AuditLog).where(AuditLog.action == "reports.export")).all()
        assert audits
        matching = [
            row
            for row in audits
            if row.detail.get("report") == "receipts"
            and row.detail.get("store_id") == str(store_id)
            and row.detail.get("row_count", 0) >= 1
        ]
        assert matching
        assert matching[-1].actor_user_id is not None

    bad_format = client.get(
        f"/api/v1/reports/export?report=receipts&format=docx&store_id={store_id}",
        headers=super_admin["headers"],
    )
    assert bad_format.status_code == 422
    assert bad_format.json()["error"]["code"] == "validation_error"

    bad_report = client.get("/api/v1/reports/export?report=store-performance&format=csv", headers=super_admin["headers"])
    assert bad_report.status_code == 422

    denied = client.get(f"/api/v1/reports/export?report=receipts&format=csv&store_id={store_id}", headers=admin["headers"])
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "store_access_denied"
