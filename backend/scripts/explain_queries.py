"""EXPLAIN representative hot queries against DATABASE_URL. Read-only."""

from __future__ import annotations

from src.core.db import engine

QUERIES = {
    "wallet_balance": (
        "SELECT COALESCE(SUM(CASE WHEN pe.ledger_id IS NULL THEN l.amount_cents ELSE 0 END),0) "
        "FROM vasoolkaro_customer_wallet_ledger l LEFT JOIN vasoolkaro_customer_payout_entries pe ON pe.ledger_id=l.id "
        "LEFT JOIN vasoolkaro_customer_payouts p ON p.id=pe.payout_id WHERE l.user_id=(SELECT id FROM vasoolkaro_customer_app_user LIMIT 1)"
    ),
    "payouts_open": "SELECT id FROM vasoolkaro_customer_payouts WHERE status='REQUESTED' ORDER BY requested_at DESC LIMIT 20",
    "receipts_user": "SELECT id FROM vasoolkaro_customer_receipts WHERE user_id=(SELECT id FROM vasoolkaro_customer_app_user LIMIT 1) ORDER BY submitted_at DESC LIMIT 20",
    "receipts_status": "SELECT id FROM vasoolkaro_customer_receipts WHERE status='REVIEWING' ORDER BY submitted_at ASC LIMIT 200",
    "customers": ("SELECT id FROM vasoolkaro_customer_app_user WHERE account_type='shopper' AND deleted_at IS NULL ORDER BY created_at DESC LIMIT 20"),
    "admin_audit": "SELECT id FROM vasoolkaro_customer_audit_log ORDER BY created_at DESC LIMIT 20",
    "offers_browse": "SELECT id FROM vasoolkaro_customer_offers WHERE active=true AND ends_at > now() ORDER BY ends_at ASC LIMIT 20",
    "payout_one_open": "SELECT id FROM vasoolkaro_customer_payouts WHERE user_id=(SELECT id FROM vasoolkaro_customer_app_user LIMIT 1) AND status='REQUESTED' LIMIT 1",
    "rate_limit_prune": (
        "SELECT id FROM vasoolkaro_customer_rate_limit_events WHERE occurred_at < now()-interval '1 day' ORDER BY occurred_at LIMIT 5000"
    ),
}


def main() -> int:
    with engine.connect() as conn:
        for name, q in QUERIES.items():
            print(f"=== {name}")
            try:
                for row in conn.exec_driver_sql("EXPLAIN ANALYZE " + q):  # read-only SELECTs only
                    print("   ", row[0])
            except Exception as exc:  # noqa: BLE001
                print("   error:", type(exc).__name__)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
