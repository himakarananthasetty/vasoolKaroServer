"""Atomic, idempotent, audited store cashback grants and reversals."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import case, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.errors import Conflict, InsufficientStoreBalance, NotFound, StoreValidationError, ValidationError
from src.db.models import AuditLog, CashbackTransaction, PayoutEntry, User, WalletLedger


def _audit(db: Session, actor: User, store_id: uuid.UUID, action: str, tx: CashbackTransaction, detail: dict) -> None:
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            store_id=store_id,
            actor_kind="admin",
            action=action,
            entity_type="cashback_transaction",
            entity_id=str(tx.id),
            detail={"store_id": str(store_id), **detail},
        )
    )


def _balance(db: Session, store_id: uuid.UUID, recipient_id: uuid.UUID) -> int:
    """Store-scoped available balance: ledger net minus payout allocations."""
    total = db.scalar(
        select(
            func.coalesce(
                func.sum(case((PayoutEntry.ledger_id.is_(None), WalletLedger.amount_cents), else_=0)),
                0,
            )
        )
        .select_from(WalletLedger)
        .outerjoin(PayoutEntry, PayoutEntry.ledger_id == WalletLedger.id)
        .where(WalletLedger.store_id == store_id, WalletLedger.user_id == recipient_id)
    )
    return int(total or 0)


def tx_item(db: Session, tx: CashbackTransaction) -> dict:
    recipient = db.get(User, tx.recipient_id)
    actor = db.get(User, tx.performed_by) if tx.performed_by else None
    return {
        "id": str(tx.id),
        "type": tx.direction,
        "recipientType": tx.recipient_type,
        "recipientId": str(tx.recipient_id),
        "recipientName": (recipient.full_name or recipient.email) if recipient else "",
        "amountCents": tx.amount_cents,
        "previousBalanceCents": tx.previous_balance_cents,
        "balanceCents": tx.balance_cents,
        "reason": tx.reason,
        "storeId": str(tx.store_id),
        "performedBy": (actor.full_name or actor.email) if actor else "System",
        "performedById": str(tx.performed_by) if tx.performed_by else "",
        "createdAt": tx.created_at.strftime("%d %b %Y, %H:%M"),
        "status": "posted",
    }


def _by_key(db: Session, key: str) -> CashbackTransaction | None:
    return db.scalar(select(CashbackTransaction).where(CashbackTransaction.idempotency_key == key))


def _lock(db: Session, store_id: uuid.UUID, recipient_type: str, recipient_id: uuid.UUID) -> None:
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"cashback:{store_id}:{recipient_type}:{recipient_id}"},
    )


def _replay(
    db: Session,
    tx: CashbackTransaction,
    *,
    store_id: uuid.UUID,
    recipient_type: str,
    recipient_id: uuid.UUID,
    amount_cents: int,
    direction: str,
    reason: str,
    source_transaction_id: uuid.UUID | None = None,
) -> dict:
    """Return the original response for an identical replay; 409 on payload mismatch."""
    same_payload = (
        tx.store_id == store_id
        and tx.recipient_type == recipient_type
        and tx.recipient_id == recipient_id
        and tx.amount_cents == amount_cents
        and tx.direction == direction
        and tx.reason == reason
        and (direction != "revoke" or tx.source_transaction_id == source_transaction_id)
    )
    if not same_payload:
        raise Conflict("Idempotency key was already used with a different payload.")
    return tx_item(db, tx)


def _replay_or_conflict(
    db: Session,
    key: str,
    *,
    store_id: uuid.UUID,
    recipient_type: str,
    recipient_id: uuid.UUID,
    amount_cents: int,
    direction: str,
    reason: str,
    source_transaction_id: uuid.UUID | None = None,
) -> dict:
    """After a unique violation: return the winner of the race, or fail loudly."""
    db.rollback()
    db.begin()
    original = _by_key(db, key)
    if original is None:
        raise Conflict("Idempotency key conflict.")
    return _replay(
        db,
        original,
        store_id=store_id,
        recipient_type=recipient_type,
        recipient_id=recipient_id,
        amount_cents=amount_cents,
        direction=direction,
        reason=reason,
        source_transaction_id=source_transaction_id,
    )


def grant(
    db: Session,
    actor: User,
    store_id: uuid.UUID,
    recipient_type: str,
    recipient_id: uuid.UUID,
    amount_cents: int,
    reason: str,
    idempotency_key: str,
) -> dict:
    if recipient_type not in ("user", "retailer"):
        raise ValidationError("recipient_type must be user or retailer.")
    replay = _by_key(db, idempotency_key)
    if replay is not None:
        return _replay(
            db,
            replay,
            store_id=store_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            amount_cents=amount_cents,
            direction="grant",
            reason=reason,
        )

    recipient = db.get(User, recipient_id)
    if recipient is None or recipient.deleted_at is not None:
        raise NotFound("Recipient not found.")

    _lock(db, store_id, recipient_type, recipient_id)
    replay = _by_key(db, idempotency_key)
    if replay is not None:
        return _replay(
            db,
            replay,
            store_id=store_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            amount_cents=amount_cents,
            direction="grant",
            reason=reason,
        )

    before = _balance(db, store_id, recipient_id)
    ledger = WalletLedger(
        id=uuid.uuid4(),
        user_id=recipient_id,
        store_id=store_id,
        entry_type="STORE_GRANT",
        amount_cents=amount_cents,
        reference_key=f"store-grant:{idempotency_key}",
        description=reason[:200],
        created_at=datetime.now(UTC),
    )
    db.add(ledger)
    db.flush()
    tx = CashbackTransaction(
        id=uuid.uuid4(),
        store_id=store_id,
        recipient_type=recipient_type,
        recipient_id=recipient_id,
        amount_cents=amount_cents,
        direction="grant",
        reason=reason,
        idempotency_key=idempotency_key,
        performed_by=actor.id,
        ledger_id=ledger.id,
        previous_balance_cents=before,
        balance_cents=before + amount_cents,
    )
    db.add(tx)
    _audit(db, actor, store_id, "cashback.grant", tx, {"amount_cents": amount_cents, "reason": reason})
    try:
        db.flush()
    except IntegrityError:
        return _replay_or_conflict(
            db,
            idempotency_key,
            store_id=store_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            amount_cents=amount_cents,
            direction="grant",
            reason=reason,
        )
    return tx_item(db, tx)


def revoke(
    db: Session,
    actor: User,
    store_id: uuid.UUID,
    recipient_type: str,
    recipient_id: uuid.UUID,
    amount_cents: int,
    source_transaction_id: uuid.UUID,
    reason: str,
    idempotency_key: str,
) -> dict:
    replay = _by_key(db, idempotency_key)
    if replay is not None:
        return _replay(
            db,
            replay,
            store_id=store_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            amount_cents=amount_cents,
            direction="revoke",
            reason=reason,
            source_transaction_id=source_transaction_id,
        )

    source = db.get(CashbackTransaction, source_transaction_id)
    if (
        source is None
        or source.store_id != store_id
        or source.recipient_id != recipient_id
        or source.recipient_type != recipient_type
        or source.direction != "grant"
    ):
        raise NotFound("Source transaction is not an eligible grant for this recipient and store.")

    _lock(db, store_id, recipient_type, recipient_id)
    replay = _by_key(db, idempotency_key)
    if replay is not None:
        return _replay(
            db,
            replay,
            store_id=store_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            amount_cents=amount_cents,
            direction="revoke",
            reason=reason,
            source_transaction_id=source_transaction_id,
        )

    already_revoked = int(
        db.scalar(
            select(func.coalesce(func.sum(CashbackTransaction.amount_cents), 0)).where(
                CashbackTransaction.source_transaction_id == source.id,
                CashbackTransaction.direction == "revoke",
            )
        )
        or 0
    )
    if already_revoked + amount_cents > source.amount_cents:
        if already_revoked >= source.amount_cents:
            raise StoreValidationError("The original grant has already been fully revoked.")
        raise StoreValidationError("Revoke amount cannot exceed the remaining original grant.")

    before = _balance(db, store_id, recipient_id)
    if before < amount_cents:
        raise InsufficientStoreBalance()

    ledger = WalletLedger(
        id=uuid.uuid4(),
        user_id=recipient_id,
        store_id=store_id,
        entry_type="STORE_REVOKE",
        amount_cents=-amount_cents,
        source_id=source.ledger_id,
        reference_key=f"store-revoke:{idempotency_key}",
        description=reason[:200],
        reversal_of=source.ledger_id,
        created_at=datetime.now(UTC),
    )
    db.add(ledger)
    db.flush()
    tx = CashbackTransaction(
        id=uuid.uuid4(),
        store_id=store_id,
        recipient_type=recipient_type,
        recipient_id=recipient_id,
        amount_cents=amount_cents,
        direction="revoke",
        reason=reason,
        idempotency_key=idempotency_key,
        source_transaction_id=source.id,
        performed_by=actor.id,
        ledger_id=ledger.id,
        previous_balance_cents=before,
        balance_cents=before - amount_cents,
    )
    db.add(tx)
    _audit(
        db,
        actor,
        store_id,
        "cashback.revoke",
        tx,
        {"amount_cents": amount_cents, "reason": reason, "source": str(source.id)},
    )
    try:
        db.flush()
    except IntegrityError:
        return _replay_or_conflict(
            db,
            idempotency_key,
            store_id=store_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            amount_cents=amount_cents,
            direction="revoke",
            reason=reason,
            source_transaction_id=source_transaction_id,
        )
    return tx_item(db, tx)


def summary(db: Session, store_id: uuid.UUID) -> dict:
    from src.stores.metrics import cashback_totals  # noqa: PLC0415 (avoids import cycle)

    rows = db.scalars(select(CashbackTransaction).where(CashbackTransaction.store_id == store_id)).all()
    totals: dict[tuple[str, uuid.UUID], dict[str, int]] = {}
    for tx in rows:
        key = (tx.recipient_type, tx.recipient_id)
        bucket = totals.setdefault(key, {"granted": 0, "revoked": 0})
        if tx.direction == "grant":
            bucket["granted"] += tx.amount_cents
        else:
            bucket["revoked"] += tx.amount_cents

    def _party_rows(recipient_type: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for (kind, recipient_id), sums in totals.items():
            if kind != recipient_type:
                continue
            user = db.get(User, recipient_id)
            entry: dict[str, Any] = {
                "name": (user.business_name or user.full_name or user.email) if user else "",
                "grantedCents": sums["granted"],
                "balanceCents": sums["granted"] - sums["revoked"],
            }
            if recipient_type == "user":
                entry["userId"] = str(recipient_id)
            else:
                entry["retailerId"] = str(recipient_id)
            items.append(entry)
        return sorted(items, key=lambda item: int(item["grantedCents"]), reverse=True)[:20]

    ledger_totals = cashback_totals(db, store_id)
    return {
        "totalIssuedCents": ledger_totals["grantedCents"],
        "pendingCents": ledger_totals["pendingCents"],
        "availableCents": ledger_totals["availableCents"],
        "redeemedCents": ledger_totals["redeemedCents"],
        "revokedCents": ledger_totals["revokedCents"],
        "byUser": _party_rows("user"),
        "byRetailer": _party_rows("retailer"),
    }
