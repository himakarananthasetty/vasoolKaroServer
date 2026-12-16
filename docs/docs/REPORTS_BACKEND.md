# Reports Backend (implemented)

Implementation of the Reports contract in
`angilar_vasoolkaro/docs/REPORTS_API_SPEC.md`.

All endpoints are under `/api/v1/reports` and require an authenticated
`admin` or `super_admin` role (Bearer token or session cookie).

## Authorization and filters

- **Super Admin** — any store via `store_id`, or omit it for a platform-wide
  aggregate.
- **Admin** — only stores in `admin_store_assignments`. Omitting `store_id`
  aggregates across assigned stores (empty result if none). An unassigned or
  unknown store returns `403` with code `store_access_denied`; a nonexistent
  store for a Super Admin returns `404`.
- Shared query parameters: `store_id`, `period` (`today`, `yesterday`,
  `last_7_days`, `last_30_days`, `last_90_days`, `this_month`, `last_month`,
  `custom`), `start_date`/`end_date` (only with `period=custom`), `retailer_id`,
  `status` (receipt/payout endpoints), `search` (1–100 chars), `page`,
  `page_size` (clamped to 100), `sort_by`, `sort_order` (`asc`/`desc`).
- Unknown parameters and invalid values return `422` with envelope code
  `validation_error`. Date windows are interpreted in IST (`Asia/Kolkata`);
  timestamps are emitted as ISO-8601 UTC.
- Read endpoints are read-only and write no audit records. Exports are
  rate-limited per admin (30/hour) and write an immutable `audit_log` record
  (`reports.export`) with report, format, filters and row count.

## Endpoints

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/reports/overview` | KPI counts, cashback issued/redeemed/outstanding, payouts, active offers |
| GET | `/reports/trends` | Zero-filled buckets; granularity `day` ≤31 days, `week` ≤120, `month` beyond, `year` if >400 buckets |
| GET | `/reports/store-performance` | One row per authorized store; sortable numeric columns |
| GET | `/reports/receipts` | Paginated; search id/customer/retailer; sort submitted_at/amount_cents/status/customer_name/retailer_name; status filter maps `pending`→SUBMITTED+REVIEWING, `approved`→APPROVED+PAID |
| GET | `/reports/cashback` | Paginated ledger history (receipt cashback + manual grants/revokes); search recipient/reason; running balance from ledger or `cashback_transactions` |
| GET | `/reports/retailers` | Paginated retailer performance from aggregated receipts, offers and payouts |
| GET | `/reports/offers` | Paginated offer performance/claims/budget utilization |
| GET | `/reports/payouts` | Paginated payouts with customer, store and reference |
| GET | `/reports/export` | `report` ∈ receipts/cashback/retailers/offers/payouts/overview; `format` ∈ csv/xlsx/pdf; 50,000-row cap (`422 export_too_large`) |

Exports are generated without external libraries: CSV via the stdlib,
minimal OOXML XLSX (zip of worksheet XML), and a minimal multi-page PDF 1.4
writer.

## Data semantics

- Store scoping uses `receipts.store_id`, `wallet_ledger.store_id`, and (for
  payouts) payout entries linked to store-scoped ledger rows. Offers/retailers
  are scoped through offers referenced by store receipts.
- `cashback.issued_cents` = positive ledger entries in the window;
  `redeemed_cents` = paid payout amounts in the window;
  `outstanding_cents` = max(0, issued − redeemed); `payouts.total_cents`
  excludes cancelled payouts.
- `cashback` report `type` is `grant`/`revoke`; revoke amounts are positive with
  `type: "revoke"`; `balance_cents` is the recipient's post-entry balance.
- Store and retailer payout totals count distinct payout amounts allocated via
  `payout_entries` so multiple ledger entries for one payout do not double-count.

## Verification

- `tests/test_reports.py` covers overview/trends/store-performance, store
  scoping (admin assigned vs super admin vs no stores), table pagination,
  search, sorting, status filters, validation errors, CSV/XLSX/PDF exports and
  export audit logging.
- Full suite: **137 passed**; `ruff check` and `mypy` clean.
