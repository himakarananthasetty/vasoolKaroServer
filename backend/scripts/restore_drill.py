"""Restore drill WITHOUT pg_dump (not installed here).

Logical backup of critical tables -> restore into a scratch SCHEMA -> verify
row counts, references, and wallet reconciliation. Use scripts/pg_backup.sh
(pg_dump) + pg_restore in an environment that has PostgreSQL client tools for
a physical restore drill. Prints actual results.
"""

from __future__ import annotations

from sqlalchemy import inspect, text

from src.core.db import SessionLocal

CRITICAL = [
    "vasoolkaro_customer_app_user",
    "vasoolkaro_customer_user_roles",
    "vasoolkaro_customer_offers",
    "vasoolkaro_customer_receipts",
    "vasoolkaro_customer_wallet_ledger",
    "vasoolkaro_customer_payouts",
    "vasoolkaro_customer_payout_entries",
    "vasoolkaro_customer_audit_log",
    "vasoolkaro_customer_system_settings",
    "vasoolkaro_customer_sessions",
]


def main() -> int:
    with SessionLocal() as db:
        db.execute(text("DROP SCHEMA IF EXISTS drill CASCADE"))
        db.execute(text("CREATE SCHEMA drill"))
        insp = inspect(db.get_bind())
        results = {}
        for t in CRITICAL:
            cols = [c["name"] for c in insp.get_columns(t)]
            src = db.execute(text(f"SELECT * FROM public.{t}")).fetchall()  # noqa: S608
            db.execute(text(f'CREATE TABLE drill."{t}" AS SELECT * FROM public."{t}" WITH NO DATA'))  # noqa: S608
            # restore rows
            if src:
                collist = ", ".join(f'"{c}"' for c in cols)
                placeholders = ", ".join(f":c{i}" for i in range(len(cols)))
                for row in src:
                    params = {f"c{i}": row[i] for i in range(len(cols))}
                    db.execute(text(f'INSERT INTO drill."{t}" ({collist}) VALUES ({placeholders})'), params)  # noqa: S608
            orig = db.execute(text(f'SELECT count(*) FROM public."{t}"')).scalar()  # noqa: S608
            restored = db.execute(text(f'SELECT count(*) FROM drill."{t}"')).scalar()  # noqa: S608
            original_count, restored_count = int(orig or 0), int(restored or 0)
            results[t] = {
                "original": original_count,
                "restored": restored_count,
                "match": original_count == restored_count,
            }

        # wallet reconciliation: sum per user matches
        wallet_ok = (
            db.execute(
                text(
                    "SELECT count(*) FROM (SELECT user_id, sum(amount_cents) s FROM public.vasoolkaro_customer_wallet_ledger GROUP BY user_id) a "
                    "JOIN (SELECT user_id, sum(amount_cents) s FROM drill.vasoolkaro_customer_wallet_ledger GROUP BY user_id) b "
                    "USING(user_id) WHERE a.s <> b.s"
                )
            ).scalar()
            == 0
        )

        # referential checks on restored copy
        fk_ok = (
            db.execute(
                text("SELECT count(*) FROM drill.vasoolkaro_customer_wallet_ledger l LEFT JOIN drill.vasoolkaro_customer_app_user u ON u.id=l.user_id WHERE u.id IS NULL")
            ).scalar()
            == 0
        )

        print("tables:", results)
        print("wallet_reconciliation:", wallet_ok, "wallet_fk_ok:", fk_ok)
        db.execute(text("DROP SCHEMA IF EXISTS drill CASCADE"))
        db.commit()
        ok = all(r["match"] for r in results.values()) and wallet_ok and fk_ok
        print("RESTORE DRILL:", "OK" if ok else "FAILED")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
