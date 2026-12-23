"""Real-DB concurrency checks (PGlite/Postgres)."""

from __future__ import annotations

import threading
import uuid

from sqlalchemy import func, select, text

from src.auth.service import register_user
from src.core.db import SessionLocal
from src.core.errors import DeleteBlocked
from src.db.models import User, WalletLedger
from src.users.service import delete_account


def _mk_user() -> uuid.UUID:
    email = f"conc-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    with SessionLocal() as db:
        u, _s, _r = register_user(
            db,
            email=email,
            password="Str0ng!pass9",
            full_name="C",
            account_type="shopper",
            business_name=None,
            date_of_birth=None,
        )
        db.commit()
        return u.id


def test_concurrent_account_deletion_single_winner():
    uid = _mk_user()
    results: list[str] = []

    def worker():
        with SessionLocal() as db:
            try:
                u = db.get(User, uid)
                assert u is not None
                delete_account(db, u)
                db.commit()
                results.append("deleted")
            except DeleteBlocked:
                db.rollback()
                results.append("blocked")
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                results.append(f"err:{type(exc).__name__}")

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("deleted") == 1, results
    assert results.count("blocked") >= 1, results
    with SessionLocal() as db:
        u = db.get(User, uid)
        assert u is not None
        assert u.deleted_at is not None


def test_concurrent_registration_case_insensitive_unique():
    email = f"dup-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    outcomes: list[str] = []

    def worker(label: str):
        with SessionLocal() as db:
            try:
                register_user(
                    db,
                    email=email.upper() if label == "upper" else email.lower(),
                    password="Str0ng!pass9",
                    full_name="X",
                    account_type="shopper",
                    business_name=None,
                    date_of_birth=None,
                )
                db.commit()
                outcomes.append("created")
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                outcomes.append(type(exc).__name__)

    threads = [threading.Thread(target=worker, args=(lbl,)) for lbl in ("lower", "upper", "lower", "upper")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count("created") == 1, outcomes
    with SessionLocal() as db:
        cnt = db.scalar(select(func.count()).select_from(User).where(func.lower(User.email) == email.lower())) or 0
        assert cnt == 1


def test_wallet_ledger_immutable_against_concurrent_writes():
    uid = _mk_user()
    with SessionLocal() as db:
        db.add(
            WalletLedger(
                user_id=uid,
                entry_type="RECEIPT_CASHBACK",
                amount_cents=100,
                source_id=uuid.uuid4(),
                reference_key=f"k-{uuid.uuid4().hex}",
            )
        )
        db.commit()
        lid = db.scalar(select(WalletLedger.id).where(WalletLedger.user_id == uid))
    errs: list[str] = []

    def mutator(sql: str):
        with SessionLocal() as db:
            try:
                db.execute(text(sql), {"i": str(lid)})
                db.commit()
                errs.append("committed")
            except Exception as exc:  # noqa: BLE001
                db.rollback()
                errs.append(type(exc).__name__)

    threads = [
        threading.Thread(
            target=mutator,
            args=("UPDATE vasoolkaro_customer_wallet_ledger SET amount_cents=amount_cents+1 WHERE id=:i",),
        ),
        threading.Thread(target=mutator, args=("DELETE FROM vasoolkaro_customer_wallet_ledger WHERE id=:i",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert "committed" not in errs, errs
    with SessionLocal() as db:
        assert db.scalar(select(WalletLedger.amount_cents).where(WalletLedger.id == lid)) == 100


def test_no_partial_deletion_on_blocker():
    uid = _mk_user()
    with SessionLocal() as db:
        db.add(
            WalletLedger(
                user_id=uid,
                entry_type="RECEIPT_CASHBACK",
                amount_cents=100,
                source_id=uuid.uuid4(),
                reference_key=f"k-{uuid.uuid4().hex}",
            )
        )
        db.commit()
    with SessionLocal() as db:
        before = db.scalar(select(User.full_name).where(User.id == uid))
        try:
            user = db.get(User, uid)
            assert user is not None
            delete_account(db, user)
            db.commit()
            raise AssertionError("expected DeleteBlocked")
        except DeleteBlocked:
            db.rollback()
        after = db.scalar(select(User.full_name).where(User.id == uid))
        assert before == after  # no partial mutation
        assert db.scalar(select(func.count()).select_from(WalletLedger).where(WalletLedger.user_id == uid)) == 1
