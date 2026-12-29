# Project memory

## Product intent & audience

- **VasoolKaro**: a cashback backend service (FastAPI + Python + PostgreSQL), not a mobile app — no React Native/Expo, `App.js`, or AsyncStorage exists despite prompt language referencing mobile hardening.
- End users interact through a client app; backend handles auth, sessions, payouts (money movement), receipts, and admin operations.
- Mission-critical subsystem: payout pipeline (cashback disbursement).

## Brand personality & voice

- Production-reliability focused; user-facing error messages are meaningful but never expose stack traces or internals.
- Friendly rejection messages for duplicate receipts (e.g. already-credited feedback).

## Visual design & UX direction

- N/A for this backend repo; no UI redesign scope. Client-facing API contracts and error envelopes are the UX surface — keep the unified error envelope consistent with no internal leakage.

## Decisions, constraints & rationale

- **Scope adaptation**: mobile-resilience requirements were mapped onto the actual FastAPI backend subsystems (startup, session lifecycle, API resilience, payout pipeline, persistence, logging).
- **Payouts already robust**: idempotency-key header on every payout, per-user advisory locks, single-open-payout guard, unique payment references, duplicate-receipt fingerprinting with atomic admin complete/cancel + audit records.
- **Token lifecycle**: short-lived access tokens bound to revocable server sessions; refresh rotation; logout kills live access tokens; constant-time internal-token comparison.
- **Storage**: atomic temp-file + fsync + rename writes; storage failures roll back DB state.
- **Fixes applied**:
  - Rate-limit events for failed logins now commit *before* credential verification (previously rolled back with the transaction — brute-force throttle never engaged).
  - Stolen-refresh-token containment: replaying a rotated refresh token revokes all of the user's sessions + audit record; stale test updated to stronger contract.
  - Expired sessions fail closed in both auth dependencies (revoked on discovery).
  - Rate-limit responses include `Retry-After`.
  - `/readyz` returns 503 (not 500) when DB is down; `/healthz` stays DB-independent.
  - SMTP sends bounded by configurable socket timeout (new config key, default 10s); failure returns 202 + log, not a hang/500.
  - Dockerfile adds `--timeout-keep-alive 15` for graceful deploys.
  - New login-failure metric for monitoring.
- **Testing**: `backend/tests/test_resilience.py` (13 tests) covers the applicable failure scenarios; baseline suite was 184 tests, grew to ~196. Pinned FastAPI version matters — fresh installs pulled a newer FastAPI breaking route-flattening in tests.
- **Constraints honored**: no UI redesign, no new dependencies, no duplicated utilities, no invented payment-provider APIs, extend existing logging rather than adding competing frameworks; never log tokens/passwords/card data.
- **No secrets in memory**: recovery email uses SMTP with credentials via existing config; no credentials stored here.

## Open questions & assumptions

- Rate limiting is DB-backed per process — shared Redis store needed for multi-worker deployments (not yet done).
- Refresh-token reuse currently revokes sessions family-wide; a formal token-family tracker would allow narrower revocation.
- `tests/integration` and `tests/unit` are leftover upstream scaffolding incompatible with pinned FastAPI — recommended for deletion.
- Final full-suite re-run after the last test-only fix is pending (session hit terminal-command limit); the fix was verified in a 28/28 auth+resilience run.
- Backend gaps to surface to the user: any missing payment-provider capabilities (e.g. webhook-delayed status handling) still to be confirmed against the actual provider integration.