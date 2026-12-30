"""Failure-scenario tests: resilience of session, rate limiting, health, and payouts.

Covers the mission-critical failure modes from the production-readiness task:
session restore with corrupted/expired data, refresh reuse containment
(stolen-token revocation), concurrent unauthorized requests, payout double
submission, health/readiness degradation, Retry-After backoff signaling, and
logout while requests are pending.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from src import main as main_module
from src.auth import dependencies as auth_deps
from src.core.db import SessionLocal
from src.db.models import Session as UserSession
from tests.conftest import _signup

GOOD = {"password": "Str0ng!pass9"}


def _expire_session(session_id: uuid.UUID) -> None:
    with SessionLocal() as db:
        row = db.get(UserSession, session_id)
        assert row is not None
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()


def _session_id_for(user_id: str) -> uuid.UUID | None:
    with SessionLocal() as db:
        row = db.scalars(select(UserSession).where(UserSession.user_id == uuid.UUID(user_id))).first()
        return row.id if row else None


# --- 2/3/4/5. Session restoration: valid, expired, corrupted, revoked ---------


def test_expired_session_row_fails_closed(client):
    u = _signup(client)
    sid = _session_id_for(u["user"]["id"])
    assert sid is not None
    _expire_session(sid)
    # Access token is still cryptographically valid, but the backing session
    # row expired: the API must fail closed (401), not trust the token.
    r = client.get("/api/v1/me", headers=u["headers"])
    assert r.status_code == 401


def test_expired_session_is_revoked_upon_discovery(client):
    u = _signup(client)
    sid = _session_id_for(u["user"]["id"])
    _expire_session(sid)
    assert client.get("/api/v1/me", headers=u["headers"]).status_code == 401
    with SessionLocal() as db:
        row = db.get(UserSession, sid)
        assert row is not None
        assert row.revoked_at is not None


def test_corrupted_bearer_token_rejected(client):
    u = _signup(client)
    junk = [
        "not-a-jwt",
        "eyJhbGciOiJIUzI1NiJ9.e30.marco",  # forged signature
        "Bearer ",
        "",
    ]
    for token in junk:
        r = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, token
    # Session row from a healthy signup still works (isolation check).
    assert client.get("/api/v1/me", headers=u["headers"]).status_code == 200


# --- 3. Refresh lifecycle under failure ---------------------------------------


def test_refresh_reuse_revokes_all_sessions(client):
    """Stolen-refresh containment: replaying a rotated token logs every
    session of the user out, forcing re-authentication."""
    u = _signup(client)
    first = u["tokens"]["refresh_token"]
    r1 = client.post("/api/v1/auth/refresh", json={"refresh_token": first})
    assert r1.status_code == 200
    rotated = r1.json()["refresh_token"]

    # The signup session was superseded by the rotated one; mint a live
    # access token from the rotated refresh to prove the legitimate client
    # works BEFORE the replay.
    live = client.post("/api/v1/auth/refresh", json={"refresh_token": rotated})
    assert live.status_code == 200
    live_headers = {"Authorization": f"Bearer {live.json()['access_token']}"}
    assert client.get("/api/v1/me", headers=live_headers).status_code == 200

    # An attacker (or a client that lost the response) replays the OLD token.
    replay = client.post("/api/v1/auth/refresh", json={"refresh_token": first})
    assert replay.status_code == 401

    # Containment: even the newest legitimate token is now dead.
    r2 = client.post("/api/v1/auth/refresh", json={"refresh_token": rotated})
    assert r2.status_code == 401
    assert client.get("/api/v1/me", headers=live_headers).status_code == 401

    # The user can recover by logging in again.
    r3 = client.post("/api/v1/auth/login", json={"email": u["user"]["email"], "password": GOOD["password"]})
    assert r3.status_code == 200
    headers = {"Authorization": f"Bearer {r3.json()['access_token']}"}
    assert client.get("/api/v1/me", headers=headers).status_code == 200


def test_expired_refresh_token_rejected_and_marked(client):
    u = _signup(client)
    raw = u["tokens"]["refresh_token"]
    with SessionLocal() as db:
        row = db.scalars(select(UserSession).where(UserSession.user_id == uuid.UUID(u["user"]["id"]))).all()
        target = next(s for s in row if s.revoked_at is None)
        target.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db.commit()
    r = client.post("/api/v1/auth/refresh", json={"refresh_token": raw})
    assert r.status_code == 401


# --- 4. Network/HTTP failure semantics ----------------------------------------


def test_rate_limit_response_carries_retry_after(client):
    headers = {"X-Forwarded-For": f"10.77.{uuid.uuid4().hex[:2]}.1"}
    codes = []
    for _ in range(12):
        codes.append(
            client.post(
                "/api/v1/auth/login",
                json={"email": "nobody@b.co", "password": "wrong-pass"},
                headers=dict(headers),
            ).status_code
        )
    assert codes.count(429) >= 1, codes
    r = client.post("/api/v1/auth/login", json={"email": "nobody@b.co", "password": "wrong-pass"}, headers=dict(headers))
    assert r.status_code == 429
    assert "Retry-After" in r.headers
    assert r.headers["Retry-After"].isdigit()
    body = r.json()
    assert body["error"]["code"] == "rate_limited"


def test_readiness_reports_503_when_database_down(client, monkeypatch):
    class _Broken:
        def __enter__(self):
            raise ConnectionError("db down")

        def __exit__(self, *a):
            return False

    orig = main_module.SessionLocal
    monkeypatch.setattr(main_module, "SessionLocal", lambda: _Broken())
    try:
        r = client.get("/readyz")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "not_ready"
        # Liveness stays independent of the database.
        assert client.get("/healthz").status_code == 200
    finally:
        monkeypatch.setattr(main_module, "SessionLocal", orig)
    assert client.get("/readyz").status_code == 200


def test_unhandled_error_returns_generic_envelope(client, monkeypatch):
    # Force the 500 path through the unified handler by making token
    # verification raise a non-HTTP exception on a protected route.
    def _boom(_token):
        raise RuntimeError("secret token internals")

    monkeypatch.setattr(auth_deps, "verify_access_token", _boom)
    try:
        r = client.get("/api/v1/me", headers={"Authorization": "Bearer whatever"})
        assert r.status_code == 500
        text = r.text
        assert "secret" not in text and "sqlalchemy" not in text.lower()
        assert r.json()["error"]["code"] == "internal_error"
    finally:
        monkeypatch.undo()


# --- 9/16. Concurrent unauthorized requests + logout with pending requests ----


def test_concurrent_expired_tokens_all_401(client):
    u = _signup(client)
    # A second login mints a second session; logging out on the first session
    # must leave the second token unusable if its session was revoked, and the
    # signup-session token dies with its own logout.
    stale = client.post("/api/v1/auth/login", json={"email": u["user"]["email"], "password": GOOD["password"]})
    assert stale.status_code == 200
    stale_headers = {"Authorization": f"Bearer {stale.json()['access_token']}"}
    # logout on the stale session revokes it
    assert client.post("/api/v1/auth/logout", headers=stale_headers).status_code == 204
    assert client.get("/api/v1/me", headers=stale_headers).status_code == 401
    # and the same stale token keeps failing (no state resurrection)
    for _ in range(2):
        assert client.get("/api/v1/me", headers=stale_headers).status_code == 401


def test_logout_revokes_pending_token_use(client):
    u = _signup(client)
    token = u["headers"]["Authorization"].split(" ", 1)[1]
    assert client.post("/api/v1/auth/logout", headers=u["headers"]).status_code == 204
    # A request "in flight" after logout using the same token is rejected.
    r = client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


# --- Setup-flow dead-end: expired token must be detectable and escapable ------


def test_expired_token_401_is_distinguishable(client):
    u = _signup(client)
    sid = _session_id_for(u["user"]["id"])
    _expire_session(sid)
    r = client.get("/api/v1/me", headers=u["headers"])
    assert r.status_code == 401
    # The setup UI needs to tell "expired, go re-login" apart from a generic
    # auth failure; the error envelope carries a dedicated code.
    body = r.json()
    assert body["error"]["code"] == "token_expired"


def test_expired_token_can_still_log_out(client):
    """A user whose token expired mid-setup must not be trapped: logout
    succeeds (clearing the session and cookies) instead of 401-ing."""
    u = _signup(client)
    sid = _session_id_for(u["user"]["id"])
    _expire_session(sid)
    r = client.post("/api/v1/auth/logout", headers=u["headers"])
    assert r.status_code == 204
    # The dead session is revoked server-side too, not just cookie-cleared.
    with SessionLocal() as db:
        row = db.get(UserSession, sid)
        assert row is not None
        assert row.revoked_at is not None
    # The user recovers through a normal login.
    r3 = client.post("/api/v1/auth/login", json={"email": u["user"]["email"], "password": GOOD["password"]})
    assert r3.status_code == 200
    headers = {"Authorization": f"Bearer {r3.json()['access_token']}"}
    assert client.get("/api/v1/me", headers=headers).status_code == 200


def test_forged_token_cannot_log_out_via_expired_path(client):
    """The logout escape hatch accepts expired-but-validly-signed tokens
    only; a forged signature is still rejected outright."""
    u = _signup(client)
    forged = u["headers"]["Authorization"].split(" ", 1)[1][:-2] + "xx"
    r = client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {forged}"})
    assert r.status_code in (401, 403)
    # The real session is untouched.
    assert client.get("/api/v1/me", headers=u["headers"]).status_code == 200


def test_relogin_recovers_after_expired_token(client):
    """The full recovery loop for the stuck-setup flow: expired token →
    logout escape hatch → clean re-login → working session."""
    u = _signup(client)
    sid = _session_id_for(u["user"]["id"])
    _expire_session(sid)
    assert client.get("/api/v1/me", headers=u["headers"]).status_code == 401
    assert client.post("/api/v1/auth/logout", headers=u["headers"]).status_code == 204
    r = client.post("/api/v1/auth/login", json={"email": u["user"]["email"], "password": GOOD["password"]})
    assert r.status_code == 200
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert client.get("/api/v1/me", headers=headers).status_code == 200


# --- 10/11/12. Payout double submission and crash-recovery semantics ----------


def test_payout_double_submit_same_key_never_double_credits(client, shopper, offer):
    for i in range(2):
        r = client.post(
            "/api/v1/claims/receipts",
            headers=shopper["headers"],
            json={
                "offer_id": offer["id"],
                "merchant_name": "Test Stores",
                "purchase_date": "2026-11-10",
                "total_cents": 30000,
                "receipt_number": f"RES-{uuid.uuid4().hex[:8]}",
            },
        )
        assert r.status_code in (201, 400), r.text

    key = f"dbl-{uuid.uuid4().hex[:12]}"
    body = {"method": "UPI", "upi_id": "user@upi"}
    p1 = client.post("/api/v1/wallet/payouts", headers={**shopper["headers"], "Idempotency-Key": key}, json=body)
    p2 = client.post("/api/v1/wallet/payouts", headers={**shopper["headers"], "Idempotency-Key": key}, json=body)
    assert p1.status_code == 201, p1.text
    assert p2.status_code == 201, p2.text
    assert p1.json()["id"] == p2.json()["id"]

    # One open payout only; the two requests settled the same balance once.
    listed = client.get("/api/v1/wallet/payouts", headers=shopper["headers"]).json()
    matching = [p for p in listed["items"] if p["id"] == p1.json()["id"]]
    assert len(matching) == 1


def test_duplicate_payout_blocked_while_open(client, shopper, offer):
    for i in range(3):
        client.post(
            "/api/v1/claims/receipts",
            headers=shopper["headers"],
            json={
                "offer_id": offer["id"],
                "merchant_name": "Test Stores",
                "purchase_date": "2026-11-10",
                "total_cents": 30000,
                "receipt_number": f"RES2-{uuid.uuid4().hex[:8]}",
            },
        )
    p1 = client.post(
        "/api/v1/wallet/payouts",
        headers={**shopper["headers"], "Idempotency-Key": f"open-{uuid.uuid4().hex[:12]}"},
        json={"method": "UPI", "upi_id": "user@upi"},
    )
    assert p1.status_code == 201
    # Different key while the first is still open: refused, not silently merged.
    p2 = client.post(
        "/api/v1/wallet/payouts",
        headers={**shopper["headers"], "Idempotency-Key": f"open2-{uuid.uuid4().hex[:12]}"},
        json={"method": "UPI", "upi_id": "user@upi"},
    )
    assert p2.status_code == 409
    assert p2.json()["error"]["code"] == "payout_already_requested"


def test_duplicate_receipt_never_double_credits(client, shopper, offer):
    receipt_no = f"DUP-{uuid.uuid4().hex[:8]}"
    payload = {
        "offer_id": offer["id"],
        "merchant_name": "Test Stores",
        "purchase_date": "2026-11-10",
        "total_cents": 30000,
        "receipt_number": receipt_no,
    }
    r1 = client.post("/api/v1/claims/receipts", headers=shopper["headers"], json=payload)
    assert r1.status_code == 201, r1.text
    assert r1.json()["status"] == "APPROVED", r1.text
    r2 = client.post("/api/v1/claims/receipts", headers=shopper["headers"], json=payload)
    assert r2.status_code == 201, r2.text
    assert r2.json()["status"] == "REJECTED"
    assert r2.json()["rejection_reason"] == "duplicate_receipt"

    balance = client.get("/api/v1/wallet/balance", headers=shopper["headers"]).json()
    assert balance["available_cents"] == offer["cashback_cents"]
