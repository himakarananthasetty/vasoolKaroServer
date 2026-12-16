# Store-Level Backend (implemented)

Backend implementation of the store-level admin console contract in
`angilar_vasoolkaro/docs/BACKEND_API_SPEC.md` and
`angilar_vasoolkaro/docs/API_PERMISSION_MATRIX.md`.

Authorization model:

- **Super Admin** — all stores (global).
- **Admin** — only stores in `admin_store_assignments`.
- An existing store outside the caller's scope returns **403**; a nonexistent
  store returns **404**. Store existence is never leaked.
- `GET /me/stores` returns an empty list (200), not 403, when an admin has no
  assignments.
- Frontend menu visibility is UX only; every route enforces scope on the server.

## Endpoints

All paths are under `/api/v1`. Mutations require the same auth/CSRF rules as
other admin writes (Bearer token or session cookie + `X-CSRF-Token`).

### Store selection and overview

| Method | Path | Scope |
| --- | --- | --- |
| GET | `/me/stores` | Any store admin; lists accessible stores |
| GET | `/stores` | Accessible stores, paginated + `search` |
| GET | `/stores/{store_id}` | Scoped store; records `store_access_history` |
| GET | `/stores/{store_id}/dashboard` | Scoped metrics/breakdowns for the store |
| GET | `/stores/{store_id}/activity` | Scoped audit activity, paginated |

### Store users

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/stores/{store_id}/users` | Users with store receipts, `search`, `status` |
| GET | `/stores/{store_id}/users/{user_id}` | Store-scoped user detail |
| GET | `/stores/{store_id}/users/{user_id}/receipts` | Receipts for that user in the store |
| GET | `/stores/{store_id}/users/{user_id}/cashback` | Store-scoped cashback balance/history |

`relation` is `registered` when the user has a store-scoped wallet ledger row,
otherwise `accessed`.

### Store receipts

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/stores/{store_id}/receipts` | Filters: `search`, `status`, `start_date`, `end_date` |
| GET | `/stores/{store_id}/receipts/{receipt_id}` | Detail incl. `rejection_reason` |
| GET | `/stores/{store_id}/receipts/{receipt_id}/image` | Returns 404 until receipt image storage exists |
| GET | `/stores/{store_id}/receipts/{receipt_id}/history` | Review status transitions |
| POST | `/stores/{store_id}/receipts/{receipt_id}/review` | Approve/reject `REVIEWING` receipt; writes history, credits wallet on approve, notifies user |

Review decisions create the customer's in-app notification and attempt inline
push dispatch (same path as the shopper-facing claim flow).

### Cashback (critical)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/stores/{store_id}/cashback/summary` | Issued/revoked/available totals |
| GET | `/stores/{store_id}/cashback/transactions` | Ledger of grant/revoke records; filters `user_id`, `retailer_id`, `type` |
| GET | `/stores/{store_id}/users/{user_id}/cashback/balance` | Store-scoped available balance |
| GET | `/stores/{store_id}/retailers/{retailer_id}/cashback/balance` | Store-scoped available balance |
| POST | `/stores/{store_id}/users/{user_id}/cashback/grant` | Atomic, idempotent grant |
| POST | `/stores/{store_id}/users/{user_id}/cashback/revoke` | Atomic, idempotent reversal |
| POST | `/stores/{store_id}/retailers/{retailer_id}/cashback/grant` | Atomic, idempotent grant |
| POST | `/stores/{store_id}/retailers/{retailer_id}/cashback/revoke` | Atomic, idempotent reversal |

Request bodies (`extra="forbid"`):

- Grant: `{amountCents, reason, idempotency_key}` — `amountCents` 1..100,000,000,
  `reason` 3..200 chars, `idempotency_key` 8..64 chars.
- Revoke: `{amountCents, source_transaction_id, reason, idempotency_key}`.

Guarantees:

- Replaying the same `idempotency_key` with the same payload returns the original
  transaction without writing another ledger row or audit entry; reusing a key
  with a different payload returns `409`.
- Per recipient + store advisory transaction lock serializes concurrent writes;
  the unique `idempotency_key` constraint is the final concurrency guard.
- A revoke must reference a grant for the same store and recipient, cannot
  exceed the original grant, and cannot take the balance below zero (409).
- Each grant/revoke appends to `wallet_ledger` (`STORE_GRANT` / `STORE_REVOKE`),
  inserts a `cashback_transactions` row with before/after balance, and writes an
  `audit_log` row carrying `store_id`.
- `idempotency_key` uniqueness is currently global across stores, not per-store.

### Store catalog (offers, retailers, payouts)

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/stores/{store_id}/offers` | Offers linked to the store through its receipts |
| GET | `/stores/{store_id}/offers/{offer_id}` | Store-scoped offer detail |
| PATCH | `/stores/{store_id}/offers/{offer_id}/status` | `{active: bool}`; audited |
| GET | `/stores/{store_id}/retailers` | Retailers owning offers redeemed at the store |
| GET | `/stores/{store_id}/retailers/{retailer_id}` | Store-scoped retailer detail |
| GET | `/stores/{store_id}/payouts` | Payouts funded by store-scoped ledger entries |

### Platform additions

- `PUT /super-admin/admin-team/{member_id}/stores` — super-admin only; body
  `{store_ids: [...]}`; replaces assignments, validates store ids, audits changes.
- `GET /super-admin/admin-team` — each item now includes `stores: [{id, name}]`.
- `GET /admin/audit-logs` — added `search` and `store_id` filters; entries
  include `id` and `store_id`.
- `GET /admin/reports` — accepts optional `store_id`.
- `POST /auth/password/forgot` and `POST /auth/password/reset` — aliases for the
  existing `/password/recovery` routes.

## Migrations

- `0008_store_foundation` — stores, assignments, access history, review history,
  cashback transactions; nullable `store_id` on receipts, wallet ledger, audit log.
- `0009_store_cashback_types` — `STORE_GRANT`/`STORE_REVOKE` ledger enum values,
  `cashback_transactions.ledger_id`, recipient index.
- `0010_ledger_revoke_signs` — allows negative `STORE_REVOKE` ledger rows with a
  non-null `reversal_of`.
- `alembic/env.py` now runs `transaction_per_migration=True` so enum values added
  in `0009` are committed before `0010` uses them; a fresh `alembic upgrade head`
  previously failed in one transaction.

## Known limitations / follow-ups

- Receipt image storage does not exist; the image endpoint returns a clear 404.
- Store counts, offer status splits, activity series and recent audit activity
  are computed from `receipts.store_id` and the store's offers/retailers; there
  is still no explicit `stores ↔ offers/retailers` table, so offers/retailers
  only appear once a store-scoped receipt references them. Shopper claims do not
  yet set `store_id` on receipts automatically (no mapping exists from an offer
  to a store), so store data must currently be seeded/attributed explicitly.
- `summary.byUser`/`byRetailer` return the top 20 recipients derived from
  `cashback_transactions`; `eligibleUsers`, offer `approvalRate`, and receipt
  images remain placeholders/unsupported.
- Store creation/editing UI/API is not included; stores are provisioned directly
  in the database (or by a future super-admin route).

## Verification

- 133 passed (`python -m pytest tests -q`), including 15 store-level tests
  (payload contract, idempotency conflict, cookie+CSRF mutation, dashboard shapes).
- `ruff check`, `ruff format --check`, and `mypy src scripts migrations tests` clean.
- Fresh `alembic upgrade head`, `alembic downgrade 0007`, and re-upgrade verified
  against a disposable PostgreSQL 14 database.
