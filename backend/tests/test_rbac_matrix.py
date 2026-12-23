"""Complete role-based access matrix verification for every API endpoint.

Every method/path must be classified and probed against each role:
- public: no credential required
- internal: internal service token only (all user/admin JWTs rejected 401)
- user: any authenticated role, owner-scoped data
- retailer: retailer/admin/super_admin (shopper forbidden 403)
- admin: admin/super_admin only (regular users + shopper/retailer forbidden 403)
- super: super_admin only (admin + regular users forbidden 403)
- app: shopper/retailer app users only (admin/super_admin forbidden 403)
"""

from __future__ import annotations

import re
import uuid

from src.core.config import get_settings
from src.core.db import SessionLocal
from src.core.security import create_access_token_with_session, new_refresh_token
from src.db.models import Session as UserSession
from src.db.models import User, UserRole
from src.main import app

PUBLIC = "public"
INTERNAL = "internal"
USER = "user"
RETAILER = "retailer"
ADMIN = "admin"
SUPER = "super"
APP = "app"

# Explicit complete matrix. Keeping this literal makes any new endpoint fail the
# coverage assertion until its access category is audited and added here.
EXPECTED_ACCESS: dict[tuple[str, str], str] = {
    # Public authentication/password endpoints
    ("POST", "/auth/signup"): PUBLIC,
    ("POST", "/auth/login"): PUBLIC,
    ("POST", "/auth/refresh"): PUBLIC,
    ("POST", "/auth/password/forgot"): PUBLIC,
    ("POST", "/auth/password/recovery"): PUBLIC,
    ("POST", "/auth/password/reset"): PUBLIC,
    ("POST", "/auth/password/recovery/confirm"): PUBLIC,
    # Internal service endpoint
    ("POST", "/internal/push/dispatch"): INTERNAL,
    # Authenticated user-level / own-resource APIs
    ("POST", "/auth/logout"): USER,
    ("POST", "/auth/logout-other-sessions"): USER,
    ("POST", "/auth/password/change"): USER,
    ("GET", "/me"): USER,
    ("PATCH", "/me"): USER,
    ("GET", "/me/avatar"): USER,
    ("PUT", "/me/avatar"): USER,
    ("DELETE", "/me/avatar"): USER,
    ("POST", "/me/location"): USER,
    ("POST", "/me/deactivate"): USER,
    ("POST", "/me/reactivate"): USER,
    ("POST", "/me/delete"): USER,
    ("GET", "/offers"): USER,
    ("GET", "/offers/activations"): USER,
    ("GET", "/offers/{offer_id}"): USER,
    ("POST", "/offers"): RETAILER,
    ("PATCH", "/offers/{offer_id}"): RETAILER,
    ("DELETE", "/offers/{offer_id}"): RETAILER,
    ("POST", "/offers/{offer_id}/activate"): USER,
    ("GET", "/saved-offers"): USER,
    ("POST", "/saved-offers"): USER,
    ("DELETE", "/saved-offers/{offer_id}"): USER,
    ("POST", "/claims/receipts"): USER,
    ("GET", "/claims/receipts"): USER,
    ("GET", "/claims/receipts/{receipt_id}"): USER,
    ("POST", "/claims/receipts/{receipt_id}/image"): USER,
    ("GET", "/claims/receipts/{receipt_id}/image"): USER,
    ("GET", "/wallet/balance"): USER,
    ("GET", "/wallet/ledger"): USER,
    ("POST", "/wallet/payouts"): USER,
    ("GET", "/wallet/payouts"): USER,
    ("GET", "/wallet/payouts/{payout_id}/entries"): USER,
    ("POST", "/referrals/redeem"): USER,
    ("GET", "/referrals/bonuses"): USER,
    ("GET", "/notifications"): USER,
    ("PATCH", "/notifications/read"): USER,
    ("POST", "/push/subscriptions"): USER,
    ("DELETE", "/push/subscriptions"): USER,
    ("DELETE", "/push/subscriptions/{endpoint:path}"): USER,
    ("GET", "/support-requests"): USER,
    ("POST", "/support-requests"): USER,
    ("GET", "/todos"): USER,
    ("POST", "/todos"): USER,
    ("PATCH", "/todos/{todo_id}"): USER,
    ("DELETE", "/todos/{todo_id}"): USER,
    # Service/application submissions and tickets (also see admin review routes)
    ("POST", "/submissions"): APP,
    ("GET", "/submissions/{submission_id}"): USER,
    ("GET", "/submissions/{submission_id}/image"): USER,
    ("POST", "/submissions/{submission_id}/cancel"): USER,
    ("POST", "/submissions/{submission_id}/approve"): ADMIN,
    ("POST", "/submissions/{submission_id}/reject"): ADMIN,
    ("GET", "/admin/submissions"): ADMIN,
    ("POST", "/admin/submissions/{submission_id}/start-review"): ADMIN,
    ("POST", "/admin/submissions/{submission_id}/approve"): ADMIN,
    ("POST", "/admin/submissions/{submission_id}/reject"): ADMIN,
    ("POST", "/submissions/{submission_id}/ticket"): USER,
    ("GET", "/tickets"): USER,
    ("GET", "/tickets/{ticket_id}"): USER,
    ("PATCH", "/tickets/{ticket_id}"): USER,
    ("GET", "/tickets/{ticket_id}/messages"): USER,
    ("POST", "/tickets/{ticket_id}/messages"): USER,
    # Retailer business-management APIs (also admin/super_admin in current contract)
    ("GET", "/retailer/offers"): RETAILER,
    ("POST", "/retailer/offers"): RETAILER,
    ("PATCH", "/retailer/offers/{offer_id}"): RETAILER,
    ("GET", "/retailer/offers/stats"): RETAILER,
    # Admin APIs (admin + super_admin; regular users forbidden)
    ("GET", "/admin/dashboard/overview"): ADMIN,
    ("GET", "/admin/reports"): ADMIN,
    ("GET", "/admin/analytics/overview"): ADMIN,
    ("GET", "/admin/customers"): ADMIN,
    ("GET", "/admin/offers"): ADMIN,
    ("GET", "/admin/offers/{offer_id}"): ADMIN,
    ("POST", "/admin/offers"): ADMIN,
    ("PATCH", "/admin/offers/{offer_id}"): ADMIN,
    ("DELETE", "/admin/offers/{offer_id}"): ADMIN,
    ("GET", "/admin/retailers"): ADMIN,
    ("GET", "/admin/retailers/{retailer_id}"): ADMIN,
    ("GET", "/admin/payouts"): ADMIN,
    ("GET", "/admin/payouts/{payout_id}/transactions"): ADMIN,
    ("POST", "/admin/payouts/{payout_id}/complete"): ADMIN,
    ("POST", "/admin/payouts/{payout_id}/cancel"): ADMIN,
    ("GET", "/admin/receipts"): ADMIN,
    ("POST", "/admin/receipts/{receipt_id}/review"): ADMIN,
    ("POST", "/admin/receipts/{receipt_id}/reverse"): ADMIN,
    ("GET", "/admin/receipts/{receipt_id}/image"): ADMIN,
    ("PATCH", "/admin/support-requests/{request_id}"): ADMIN,
    ("GET", "/admin/users"): ADMIN,
    ("POST", "/admin/users"): ADMIN,
    ("GET", "/admin/users/{user_id}"): ADMIN,
    ("PATCH", "/admin/users/{user_id}"): ADMIN,
    ("GET", "/admin/users/{user_id}/cashback/transactions"): ADMIN,
    ("POST", "/admin/users/{user_id}/cashback/grant"): ADMIN,
    ("POST", "/admin/users/{user_id}/cashback/revoke"): ADMIN,
    ("POST", "/admin/users/{user_id}/password/reset"): ADMIN,
    ("PATCH", "/admin/users/{user_id}/access"): ADMIN,
    # Store-scoped admin APIs (admin restricted by store assignments; regular users 403)
    ("GET", "/me/stores"): ADMIN,
    ("GET", "/stores"): ADMIN,
    ("GET", "/stores/{store_id}"): ADMIN,
    ("GET", "/stores/{store_id}/dashboard"): ADMIN,
    ("GET", "/stores/{store_id}/activity"): ADMIN,
    ("GET", "/stores/{store_id}/users"): ADMIN,
    ("GET", "/stores/{store_id}/users/{user_id}"): ADMIN,
    ("GET", "/stores/{store_id}/users/{user_id}/receipts"): ADMIN,
    ("GET", "/stores/{store_id}/users/{user_id}/cashback"): ADMIN,
    ("GET", "/stores/{store_id}/users/{user_id}/cashback/balance"): ADMIN,
    ("GET", "/stores/{store_id}/users/{user_id}/cashback/grants"): ADMIN,
    ("POST", "/stores/{store_id}/users/{user_id}/cashback/grant"): ADMIN,
    ("POST", "/stores/{store_id}/users/{user_id}/cashback/revoke"): ADMIN,
    ("GET", "/stores/{store_id}/retailers"): ADMIN,
    ("GET", "/stores/{store_id}/retailers/{retailer_id}"): ADMIN,
    ("GET", "/stores/{store_id}/retailers/{retailer_id}/cashback/balance"): ADMIN,
    ("GET", "/stores/{store_id}/retailers/{retailer_id}/cashback/grants"): ADMIN,
    ("POST", "/stores/{store_id}/retailers/{retailer_id}/cashback/grant"): ADMIN,
    ("POST", "/stores/{store_id}/retailers/{retailer_id}/cashback/revoke"): ADMIN,
    ("GET", "/stores/{store_id}/cashback/summary"): ADMIN,
    ("GET", "/stores/{store_id}/cashback/transactions"): ADMIN,
    ("GET", "/stores/{store_id}/offers"): ADMIN,
    ("GET", "/stores/{store_id}/offers/{offer_id}"): ADMIN,
    ("PATCH", "/stores/{store_id}/offers/{offer_id}/status"): ADMIN,
    ("GET", "/stores/{store_id}/payouts"): ADMIN,
    ("GET", "/stores/{store_id}/receipts"): ADMIN,
    ("GET", "/stores/{store_id}/receipts/{receipt_id}"): ADMIN,
    ("GET", "/stores/{store_id}/receipts/{receipt_id}/image"): ADMIN,
    ("GET", "/stores/{store_id}/receipts/{receipt_id}/history"): ADMIN,
    ("POST", "/stores/{store_id}/receipts/{receipt_id}/review"): ADMIN,
    # Reports (admin restricted to assigned stores; super global)
    ("GET", "/reports/overview"): ADMIN,
    ("GET", "/reports/trends"): ADMIN,
    ("GET", "/reports/store-performance"): ADMIN,
    ("GET", "/reports/receipts"): ADMIN,
    ("GET", "/reports/cashback"): ADMIN,
    ("GET", "/reports/retailers"): ADMIN,
    ("GET", "/reports/offers"): ADMIN,
    ("GET", "/reports/payouts"): ADMIN,
    ("GET", "/reports/export"): ADMIN,
    # Terms & Conditions
    ("GET", "/terms/current"): PUBLIC,
    ("GET", "/terms/status"): USER,
    ("GET", "/terms"): SUPER,
    ("POST", "/terms"): SUPER,
    ("PATCH", "/terms/{terms_id}"): SUPER,
    ("POST", "/terms/{terms_id}/publish"): SUPER,
    ("POST", "/terms/{terms_id}/accept"): USER,
    # Super Admin only APIs
    ("POST", "/auth/register"): SUPER,
    ("GET", "/admin/audit-logs"): SUPER,
    ("POST", "/admin/customers"): SUPER,
    ("GET", "/admin/customers/{user_id}"): SUPER,
    ("GET", "/admin/customers/{user_id}/merchant-breakdown"): SUPER,
    ("GET", "/admin/customers/{user_id}/transactions"): SUPER,
    ("POST", "/admin/retailers"): SUPER,
    ("POST", "/admin/admins"): SUPER,
    ("GET", "/super-admin/system/settings"): SUPER,
    ("PATCH", "/super-admin/system/settings/{key}"): SUPER,
    ("GET", "/super-admin/admin-team"): SUPER,
    ("POST", "/super-admin/admin-team/invite"): SUPER,
    ("POST", "/super-admin/admin-team/{member_id}/resend-invite"): SUPER,
    ("POST", "/super-admin/admin-team/{member_id}/deactivate"): SUPER,
    ("POST", "/super-admin/admin-team/{member_id}/reactivate"): SUPER,
    ("PUT", "/super-admin/admin-team/{member_id}/stores"): SUPER,
}

PROBE_UUID = "00000000-0000-0000-0000-000000000001"


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", PROBE_UUID, path)


def _run_role(role: str, account_type: str, email_prefix: str) -> uuid.UUID:
    with SessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"{email_prefix}-{uuid.uuid4().hex[:10]}@rbac.test",
            password_hash="!",
            full_name=f"RBAC {role}",
            account_type=account_type,
            business_name="RBAC Retailer" if account_type == "retailer" else None,
            referral_code=uuid.uuid4().hex[:8].upper(),
        )
        db.add(user)
        db.flush()
        db.add(UserRole(user_id=user.id, role=role))
        db.commit()
        return user.id


def _fresh_headers(user_id: uuid.UUID) -> dict[str, str]:
    with SessionLocal() as db:
        user = db.get(User, user_id)
        assert user is not None
        _raw, token_hash, expires_at = new_refresh_token()
        session = UserSession(user_id=user.id, token_hash=token_hash, expires_at=expires_at)
        db.add(session)
        db.flush()
        token, _ttl = create_access_token_with_session(str(user.id), user.account_type, session.id)
        db.commit()
    return {"Authorization": f"Bearer {token}"}


def _new_disposable_user(role: str = "shopper") -> uuid.UUID:
    return _run_role(role, "shopper", "rbac-disposable")


def test_every_openapi_route_is_classified_and_matrix_matches(client):
    actual: set[tuple[str, str]] = set()
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        path = getattr(route, "path", "")
        if not path.startswith("/api/v1"):
            continue
        for method in methods:
            if method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                actual.add((method, path.removeprefix("/api/v1")))
    expected = set(EXPECTED_ACCESS)
    assert actual - expected == set(), f"Unclassified routes: {sorted(actual - expected)}"
    assert expected - actual == set(), f"Stale matrix entries: {sorted(expected - actual)}"
    assert len(actual) == 164


def test_role_access_matrix_for_all_endpoints(client):
    shopper_id = _run_role("shopper", "shopper", "rbac-shopper")
    retailer_id = _run_role("retailer", "retailer", "rbac-retailer")
    admin_id = _run_role("admin", "shopper", "rbac-admin")
    super_id = _run_role("super_admin", "shopper", "rbac-super")
    role_users = {
        USER: shopper_id,
        RETAILER: retailer_id,
        ADMIN: admin_id,
        SUPER: super_id,
    }
    all_roles = {USER, RETAILER, ADMIN, SUPER}
    internal_headers = {"Authorization": f"Bearer {get_settings().internal_service_token}"}

    for (method, path), access in sorted(EXPECTED_ACCESS.items()):
        concrete = _concrete(path)
        # Unauthenticated behavior.
        unauth = client.request(method, f"/api/v1{concrete}")
        if access == PUBLIC:
            assert unauth.status_code not in (401, 403), (method, path, unauth.status_code)
        else:
            assert unauth.status_code == 401, (method, path, unauth.status_code)

        if access == INTERNAL:
            # No user/admin credential can substitute for the internal service token.
            for role_name, uid in role_users.items():
                r = client.request(method, f"/api/v1{concrete}", headers=_fresh_headers(uid))
                assert r.status_code == 401, (method, path, role_name, r.status_code)
            allowed = client.request(
                method,
                f"/api/v1{concrete}",
                headers=internal_headers,
                json={"notification_id": PROBE_UUID},
            )
            assert allowed.status_code not in (401, 403), (method, path, allowed.status_code)
            continue

        if access == PUBLIC:
            continue

        allowed_roles: set[str]
        denied_roles: set[str]
        if access == USER:
            allowed_roles = all_roles
            denied_roles = set()
        elif access == APP:
            allowed_roles = {USER, RETAILER}
            denied_roles = {ADMIN, SUPER}
        elif access == RETAILER:
            allowed_roles = {RETAILER, ADMIN, SUPER}
            denied_roles = {USER}
        elif access == ADMIN:
            allowed_roles = {ADMIN, SUPER}
            denied_roles = {USER, RETAILER}
        elif access == SUPER:
            allowed_roles = {SUPER}
            denied_roles = {USER, RETAILER, ADMIN}
        else:  # pragma: no cover
            raise AssertionError(access)

        for role_name in denied_roles:
            r = client.request(method, f"/api/v1{concrete}", headers=_fresh_headers(role_users[role_name]))
            assert r.status_code == 403, (method, path, role_name, r.status_code, r.text)

        for role_name in allowed_roles:
            probe_uid = role_users[role_name]
            # Account-destructive own-user endpoints get disposable accounts.
            if (method, path) in {
                ("POST", "/me/deactivate"),
                ("POST", "/me/delete"),
            }:
                probe_uid = _new_disposable_user("shopper")
            r = client.request(method, f"/api/v1{concrete}", headers=_fresh_headers(probe_uid))
            assert r.status_code not in (401, 403), (
                method,
                path,
                role_name,
                r.status_code,
                r.text,
            )
