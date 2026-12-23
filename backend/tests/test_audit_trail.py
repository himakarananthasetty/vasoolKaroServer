"""Table naming and trigger-based audit trail coverage."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.core.db import SessionLocal, engine
from src.db.models import Base

PUBLIC_APP_TABLES = {
    "vasoolkaro_customer_app_user",
    "vasoolkaro_customer_user_roles",
    "vasoolkaro_customer_sessions",
    "vasoolkaro_customer_password_reset_tokens",
    "vasoolkaro_customer_offers",
    "vasoolkaro_customer_receipts",
    "vasoolkaro_customer_receipt_images",
    "vasoolkaro_customer_wallet_ledger",
    "vasoolkaro_customer_payouts",
    "vasoolkaro_customer_payout_entries",
    "vasoolkaro_customer_referral_bonuses",
    "vasoolkaro_customer_saved_offers",
    "vasoolkaro_customer_notifications",
    "vasoolkaro_customer_push_subscriptions",
    "vasoolkaro_customer_support_requests",
    "vasoolkaro_customer_todos",
    "vasoolkaro_customer_rate_limit_events",
    "vasoolkaro_customer_audit_log",
    "vasoolkaro_customer_system_settings",
    "vasoolkaro_customer_offer_activations",
    "vasoolkaro_customer_user_locations",
    "vasoolkaro_customer_tenant",
    "vasoolkaro_customer_admin_store_assignments",
    "vasoolkaro_customer_store_access_history",
    "vasoolkaro_customer_receipt_review_history",
    "vasoolkaro_customer_cashback_transactions",
    "vasoolkaro_customer_admin_cashback_transactions",
}


def test_all_application_tables_are_prefixed_and_models_match():
    with engine.connect() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename")
            )
        }
        assert tables == PUBLIC_APP_TABLES | {"master_vasoolkaro"}
        assert "alembic_version" not in tables
        for table in tables - {"master_vasoolkaro"}:
            assert table.startswith("vasoolkaro_customer_")
        assert conn.execute(text("SELECT count(*) FROM master_vasoolkaro")).scalar_one() == 1
        assert conn.execute(text("SELECT version_num FROM master_vasoolkaro")).scalar_one() == "0016_audit_trail"

    assert set(Base.metadata.tables) == PUBLIC_APP_TABLES


def test_audit_tables_are_prefixed_and_cover_every_application_table():
    with engine.connect() as conn:
        audit_tables = {
            row[0]
            for row in conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'audit_central'")
            )
        }
        assert audit_tables
        for table in audit_tables:
            assert table.startswith("vasoolkaro_customer_audit_")

        coverage = conn.execute(
            text(
                "SELECT schema_name, table_name, status "
                "FROM audit_central.vasoolkaro_customer_audit_coverage"
            )
        ).all()
        assert len(coverage) == len(PUBLIC_APP_TABLES) + 1
        assert all(row.status == "AUDITED" for row in coverage)
        assert {row.table_name for row in coverage} == PUBLIC_APP_TABLES | {"master_vasoolkaro"}
        assert conn.execute(
            text("SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_excluded_tables")
        ).scalar_one() == 0
        assert conn.execute(
            text("SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_ignored_columns")
        ).scalar_one() == 0


def test_api_changes_log_everything_including_secrets_and_audit_of_audit(client, shopper):
    user_id = shopper["user"]["id"]
    with engine.connect() as conn:
        # Identity rows (including password and session token hashes) are captured.
        user_row = conn.execute(
            text(
                "SELECT module, action, record_key, changed_by, new_values, current_setting('app.user_id', true) "
                "FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE table_name='vasoolkaro_customer_app_user' AND action='insert' "
                "AND record_key->>'id' = :uid ORDER BY id DESC LIMIT 1"
            ),
            {"uid": user_id},
        ).one()
        assert user_row.module == "identity"
        assert user_row.record_key == {"id": user_id}
        assert user_row.new_values["password_hash"]
        assert user_row.new_values["email"] == shopper["user"]["email"]
        assert user_row.changed_by is not None

        session_row = conn.execute(
            text(
                "SELECT module, new_values FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE table_name='vasoolkaro_customer_sessions' AND action='insert' AND new_values->>'user_id' = :uid "
                "ORDER BY id DESC LIMIT 1"
            ),
            {"uid": user_id},
        ).one()
        assert session_row.module == "identity"
        assert session_row.new_values["token_hash"]

        # The audit trail itself is audited into the append-only meta trail.
        meta_row = conn.execute(
            text(
                "SELECT audit_schema, audit_table, action, row_key FROM audit_central.vasoolkaro_customer_audit_meta_log "
                "WHERE audit_table = 'vasoolkaro_customer_audit_log' AND action = 'insert' ORDER BY id DESC LIMIT 1"
            )
        ).one()
        assert meta_row.audit_schema == "audit_central"
        assert meta_row.action == "insert"
        assert "id" in meta_row.row_key


def test_insert_update_delete_and_actor_capture(client, shopper):
    headers = shopper["headers"]
    created = client.post("/api/v1/todos", headers=headers, json={"title": "Audit me", "due_on": "2030-01-31"})
    assert created.status_code == 201, created.text
    todo_id = created.json()["id"]

    patched = client.patch(f"/api/v1/todos/{todo_id}", headers=headers, json={"completed": True})
    assert patched.status_code == 200, patched.text

    deleted = client.delete(f"/api/v1/todos/{todo_id}", headers=headers)
    assert deleted.status_code == 204, deleted.text

    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT action, changed_columns, old_values, new_values, changed_by, module "
                "FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE table_name='vasoolkaro_customer_todos' AND record_key->>'id' = :tid ORDER BY id"
            ),
            {"tid": todo_id},
        ).all()
        assert [row.action for row in rows] == ["insert", "update", "delete"]
        assert rows[0].module == "engagement"
        assert rows[0].new_values["title"] == "Audit me"
        assert rows[1].changed_columns == ["completed"]
        assert rows[1].old_values == {"completed": False}
        assert rows[1].new_values == {"completed": True}
        assert rows[2].old_values["title"] == "Audit me"
        assert all(row.changed_by is not None for row in rows)


def test_audit_log_is_append_only_and_config_changes_are_audited():
    with SessionLocal() as db:
        audit_id = db.execute(
            text("SELECT id FROM audit_central.vasoolkaro_customer_audit_log ORDER BY id DESC LIMIT 1")
        ).scalar_one()
        db.rollback()

    for statement in (
        "UPDATE audit_central.vasoolkaro_customer_audit_log SET action='tampered' WHERE id = :id",
        "DELETE FROM audit_central.vasoolkaro_customer_audit_log WHERE id = :id",
    ):
        with SessionLocal() as db:
            with pytest.raises(DBAPIError, match="append-only"):
                db.execute(text(statement), {"id": audit_id})
                db.commit()
            db.rollback()

    pattern = f"zz_test_{uuid.uuid4().hex[:8]}"
    try:
        with SessionLocal() as db:
            db.execute(
                text(
                    "INSERT INTO audit_central.vasoolkaro_customer_audit_table_module "
                    "(schema_pattern, table_pattern, module) VALUES ('public', :pattern, 'test')"
                ),
                {"pattern": pattern},
            )
            db.commit()
            assert db.execute(
                text(
                    "SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_meta_log "
                    "WHERE audit_table='vasoolkaro_customer_audit_table_module' AND action='insert' "
                    "AND new_values->>'table_pattern'=:pattern"
                ),
                {"pattern": pattern},
            ).scalar_one() == 1
            db.execute(
                text(
                    "DELETE FROM audit_central.vasoolkaro_customer_audit_table_module "
                    "WHERE schema_pattern='public' AND table_pattern=:pattern"
                ),
                {"pattern": pattern},
            )
            db.commit()
            assert db.execute(
                text(
                    "SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_meta_log "
                    "WHERE audit_table='vasoolkaro_customer_audit_table_module' AND action='delete' "
                    "AND old_values->>'table_pattern'=:pattern"
                ),
                {"pattern": pattern},
            ).scalar_one() == 1
    finally:
        with SessionLocal() as db:
            db.execute(
                text(
                    "DELETE FROM audit_central.vasoolkaro_customer_audit_table_module "
                    "WHERE schema_pattern='public' AND table_pattern=:pattern"
                ),
                {"pattern": pattern},
            )
            db.commit()


def test_ddl_event_trigger_and_truncate_are_captured():
    table = f"vasoolkaro_customer_zz_tmp_{uuid.uuid4().hex[:8]}"
    try:
        with SessionLocal() as db:
            db.execute(text(f'CREATE TABLE public."{table}" (id uuid PRIMARY KEY, val text)'))
            db.commit()
            # The DDL event trigger attaches the audit triggers automatically.
            db.execute(
                text(f'INSERT INTO public."{table}" (id, val) VALUES (:id, :val)'),
                {"id": str(uuid.uuid4()), "val": "x"},
            )
            db.commit()
            db.execute(text(f'TRUNCATE public."{table}"'))
            db.commit()
            rows = db.execute(
                text(
                    "SELECT action, old_values FROM audit_central.vasoolkaro_customer_audit_log "
                    "WHERE table_name = :table ORDER BY id"
                ),
                {"table": table},
            ).all()
            assert [row.action for row in rows] == ["insert", "truncate"]
            assert rows[1].old_values["rows_removed"] == 1
    finally:
        with SessionLocal() as db:
            db.execute(text(f'DROP TABLE IF EXISTS public."{table}"'))
            db.commit()
