# Project memory

## Product intent & audience

- **VasoolKaro**: a cashback backend service (FastAPI + Python + PostgreSQL), not a mobile app — no React Native/Expo, `App.js`, or AsyncStorage exists despite prompt language referencing mobile hardening.
- End users interact through a client app; backend handles auth, sessions, payouts (money movement), receipts, and admin operations.
- Mission-critical subsystems: payout pipeline (cashback disbursement) and auth/session flows, including the client setup flow that depends on clean token-expiry handling.

## Brand personality & voice

- Production-reliability focused; user-facing error messages are meaningful but never expose stack traces or internals.
- Friendly rejection messages for duplicate receipts (e.g. already-credited feedback).
- Failures must never trap users: every dead-end state should have a recovery path (e.g. setup flow must be escapable when tokens expire).

## Visual design & UX direction

- N/A for this backend repo; no UI redesign scope. Client-facing API contracts and error envelopes are the UX surface — keep the unified error envelope consistent, with distinguishable error codes (e.g. `token_expired` vs generic 401) so clients can route users (e.g. expired token → sign-in screen).

## Decisions, constraints & rationale

- **Scope adaptation**: mobile-resilience requirements were mapped onto the actual FastAPI backend subsystems (startup, session lifecycle, API resilience, payout pipeline, persistence, logging).
- **Payouts already robust**: idempotency-key header on every payout, per-user advisory locks, single-open-payout guard, unique payment references, duplicate-receipt fingerprinting with atomic admin complete/cancel + audit records.
- **Token lifecycle**: short-lived access tokens bound to revocable server sessions; refresh rotation; logout kills live access tokens; constant-time internal-token comparison.
- **Expired-token recovery (new)**: protected endpoints reject expired tokens with a dedicated `token_expired` code; logout accepts expired-but-validly-signed tokens (revokes session, clears cookies, 204) and is idempotent — unknown/already-revoked tokens also succeed ("already logged out"). Forged/tampered tokens are still rejected. Rationale: prevents the stuck-setup dead-end where logout itself 401'd on expiry.
- **Storage**: atomic temp-file + fsync + rename writes; storage failures roll back DB state.
- **Other fixes applied**:
  - Rate-limit events for failed logins commit *before* credential verification (brute-force throttle now engages).
  - Stolen-refresh-token containment: replaying a rotated refresh token revokes all of the user's sessions + audit record.
  - Expired sessions fail closed in both auth dependencies (revoked on discovery).
  - Rate-limit responses include `Retry-After`.
  - `/readyz` returns 503 (not 500) when DB is down; `/healthz` stays DB-independent.
  - SMTP sends bounded by configurable socket timeout (default 10s); failure returns 202 + log.
  - Dockerfile adds `--timeout-keep-alive 15` for graceful deploys.
  - New login-failure metric for monitoring.
- **Testing**: `backend/tests/test_resilience.py` covers failure scenarios including the expired-token recovery loop (expire → logout → re-login). Suite grew from 184 baseline to 201 passing; lint and type checks clean. Pinned FastAPI version matters — newer versions break route-flattening in tests.
- **Constraints honored**: no UI redesign, no new dependencies, no duplicated utilities, no invented payment-provider APIs, extend existing logging rather than adding frameworks; never log tokens/passwords/card data.
- **No secrets in memory**: recovery email uses SMTP with credentials via existing config; no credentials stored here.

## Open questions & assumptions

- Rate limiting is DB-backed per process — shared Redis store needed for multi-worker deployments (not yet done).
- Refresh-token reuse currently revokes sessions family-wide; a formal token-family tracker would allow narrower revocation.
- `tests/integration` and `tests/unit` are leftover upstream scaffolding incompatible with pinned FastAPI — recommended for deletion.
- `SECURITY_AUDIT.md` from an earlier session is no longer present in the project; the expired-token logout fix is not documented in an audit doc — regenerate if desired.
- Backend gaps to surface to the user: any missing payment-provider capabilities (e.g. webhook-delayed status handling) still to be confirmed against the actual provider integration.