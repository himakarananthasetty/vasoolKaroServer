"""Table naming and trigger-based audit trail coverage."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from src.common.retention import prune_expired_password_reset_tokens, prune_expired_sessions
from src.core.db import SessionLocal, engine
from src.db.models import Base, PasswordResetToken
from src.db.models import Session as UserSession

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
    "vasoolkaro_customer_submissions",
    "vasoolkaro_customer_support_messages",
    "vasoolkaro_customer_terms",
    "vasoolkaro_customer_terms_acceptances",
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
        assert conn.execute(text("SELECT version_num FROM master_vasoolkaro")).scalar_one() == "0020_contract_alignment"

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


def test_api_changes_are_audited_without_persisting_secrets(client, shopper):
    user_id = shopper["user"]["id"]
    with engine.connect() as conn:
        # Identity rows are captured, but password/session secrets are masked.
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
        assert user_row.new_values["password_hash"] == "[REDACTED]"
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
        assert session_row.new_values["token_hash"] == "[REDACTED]"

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


def test_all_sensitive_columns_are_masked(client, shopper, offer):
    user_id = shopper["user"]["id"]
    email = shopper["user"]["email"]
    assert client.post("/api/v1/auth/password/recovery", json={"email": email}).status_code == 202

    endpoint = f"https://push.example/{uuid.uuid4().hex}"
    push = client.post(
        "/api/v1/push/subscriptions",
        headers=shopper["headers"],
        json={"endpoint": endpoint, "p256dh": "p256dh-secret", "auth_key": "auth-secret"},
    )
    assert push.status_code == 204, push.text

    receipt = client.post(
        "/api/v1/claims/receipts",
        headers=shopper["headers"],
        json={
            "offer_id": offer["id"],
            "merchant_name": "Test Stores",
            "purchase_date": "2026-11-10",
            "total_cents": 30000,
            "receipt_number": f"INV-MASK-{uuid.uuid4().hex[:8]}",
        },
    )
    assert receipt.status_code == 201 and receipt.json()["status"] == "APPROVED", receipt.text
    payout_headers = dict(shopper["headers"])
    payout_headers["Idempotency-Key"] = f"mask-key-{uuid.uuid4().hex[:8]}"
    payout = client.post(
        "/api/v1/wallet/payouts",
        headers=payout_headers,
        json={"method": "UPI", "upi_id": "secret@upi"},
    )
    assert payout.status_code == 201, payout.text

    with engine.connect() as conn:
        reset_rows = conn.execute(
            text(
                "SELECT new_values FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE table_name='vasoolkaro_customer_password_reset_tokens' "
                "AND new_values->>'user_id' = :uid ORDER BY id DESC LIMIT 1"
            ),
            {"uid": user_id},
        ).all()
        assert reset_rows and reset_rows[0].new_values["token_hash"] == "[REDACTED]"

        push_row = conn.execute(
            text(
                "SELECT new_values FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE table_name='vasoolkaro_customer_push_subscriptions' "
                "AND new_values->>'user_id' = :uid ORDER BY id DESC LIMIT 1"
            ),
            {"uid": user_id},
        ).one()
        assert push_row.new_values["endpoint"] == "[REDACTED]"
        assert push_row.new_values["p256dh"] == "[REDACTED]"
        assert push_row.new_values["auth_key"] == "[REDACTED]"
        assert endpoint not in str(push_row.new_values)

        payout_row = conn.execute(
            text(
                "SELECT new_values FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE table_name='vasoolkaro_customer_payouts' "
                "AND new_values->>'user_id' = :uid ORDER BY id DESC LIMIT 1"
            ),
            {"uid": user_id},
        ).one()
        assert payout_row.new_values["upi_id"] == "[REDACTED]"
        assert "secret@upi" not in str(payout_row.new_values)

        assert conn.execute(
            text(
                "SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_log "
                "WHERE (new_values->>'password_hash' IS NOT NULL AND new_values->>'password_hash' <> '[REDACTED]') "
                "OR (new_values->>'token_hash' IS NOT NULL AND new_values->>'token_hash' <> '[REDACTED]') "
                "OR (new_values->>'upi_id' IS NOT NULL AND new_values->>'upi_id' <> '[REDACTED]') "
                "OR (new_values->>'p256dh' IS NOT NULL AND new_values->>'p256dh' <> '[REDACTED]')"
            )
        ).scalar_one() == 0


def test_ignored_columns_only_suppresses_update_diff_not_insert_values():
    table = f"vasoolkaro_customer_zz_ign_{uuid.uuid4().hex[:8]}"
    try:
        with SessionLocal() as db:
            db.execute(
                text(
                    "INSERT INTO audit_central.vasoolkaro_customer_audit_ignored_columns "
                    "(schema_name, table_name, column_name, reason) VALUES ('public', :t, 'val', 'test')"
                ),
                {"t": table},
            )
            db.commit()
            db.execute(text(f'CREATE TABLE public."{table}" (id int PRIMARY KEY, val text, other text)'))
            db.commit()
            db.execute(
                text(f'INSERT INTO public."{table}" (id, val, other) VALUES (1, :v, :o)'),
                {"v": "visible-on-insert", "o": "a"},
            )
            db.commit()
            db.execute(text(f'UPDATE public."{table}" SET val = :v WHERE id = 1'), {"v": "ignored-update"})
            db.commit()
            db.execute(
                text(f'UPDATE public."{table}" SET val = :v, other = :o WHERE id = 1'),
                {"v": "ignored-update-2", "o": "b"},
            )
            db.commit()
            rows = db.execute(
                text(
                    "SELECT action, changed_columns, old_values, new_values "
                    "FROM audit_central.vasoolkaro_customer_audit_log "
                    "WHERE table_name = :t ORDER BY id"
                ),
                {"t": table},
            ).all()
            assert [row.action for row in rows] == ["insert", "update"]
            assert rows[0].new_values["val"] == "visible-on-insert"
            assert rows[1].changed_columns == ["other"]
            assert rows[1].old_values == {"other": "a"}
            assert rows[1].new_values == {"other": "b"}
    finally:
        with SessionLocal() as db:
            db.execute(
                text(
                    "DELETE FROM audit_central.vasoolkaro_customer_audit_ignored_columns "
                    "WHERE schema_name='public' AND table_name=:t AND column_name='val'"
                ),
                {"t": table},
            )
            db.execute(text(f'DROP TABLE IF EXISTS public."{table}"'))
            db.commit()


def test_default_partition_alert_and_audit_retention():
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(
                text(
                    "INSERT INTO audit_central.vasoolkaro_customer_audit_log "
                    "(modified_on, module, schema_name, table_name, action, new_values) "
                    "VALUES ('2030-01-01', 'test', 'public', 'zz_alert_probe', 'insert', '{}'::jsonb)"
                )
            )
            alert = conn.execute(
                text(
                    "SELECT alert_type, source_schema, source_table, detail "
                    "FROM audit_central.vasoolkaro_customer_audit_alerts "
                    "WHERE source_table = 'zz_alert_probe' ORDER BY id DESC LIMIT 1"
                )
            ).one()
            assert alert.alert_type == "default_partition_row"
            assert alert.source_schema == "public"
            assert alert.detail["partition"] == "vasoolkaro_customer_audit_log_default"
        finally:
            trans.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(
                text(
                    "INSERT INTO audit_central.vasoolkaro_customer_audit_log "
                    "(modified_on, module, schema_name, table_name, action, new_values) "
                    "VALUES ('2000-01-01', 'test', 'public', 'zz_retention_probe', 'insert', '{}'::jsonb)"
                )
            )
            result = conn.execute(text("SELECT * FROM audit_central.prune_audit(1, 1, 1)")).one()
            assert result[0] >= 1
            assert conn.execute(
                text(
                    "SELECT count(*) FROM audit_central.vasoolkaro_customer_audit_log "
                    "WHERE table_name = 'zz_retention_probe'"
                )
            ).scalar_one() == 0
        finally:
            trans.rollback()


def test_python_retention_helpers_remove_expired_operational_rows(client, shopper):
    now = datetime.now(UTC)
    with SessionLocal() as db:
        db.add(
            UserSession(
                user_id=uuid.UUID(shopper["user"]["id"]),
                token_hash=f"retention-session-{uuid.uuid4().hex}",
                expires_at=now - timedelta(days=40),
            )
        )
        db.add(
            PasswordResetToken(
                user_id=uuid.UUID(shopper["user"]["id"]),
                token_hash=f"retention-token-{uuid.uuid4().hex}",
                expires_at=now - timedelta(days=10),
            )
        )
        db.flush()
        assert prune_expired_sessions(db, retention_days=30) >= 1
        assert prune_expired_password_reset_tokens(db, retention_days=7) >= 1
        db.rollback()
