"""Terms & Conditions management, acceptance gate, and mobile signup contract."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from src.core.db import SessionLocal
from src.db.models import Terms, TermsAcceptance, User
from tests.test_stores_foundation import _staff


def _draft_payload(**overrides):
    payload = {
        "doc_type": "terms_of_service",
        "audience": "admin",
        "language_code": "en",
        "title": "Console Terms of Service",
        "summary": "Terms governing use of the VasoolKaro operations console.",
        "content": "<p>Use the console responsibly and follow the platform rules.</p>",
        "change_note": "Initial published terms",
        "requires_accept": True,
    }
    payload.update(overrides)
    return payload


def _cleanup_terms(terms_ids: list[str]) -> None:
    with SessionLocal() as db:
        for raw in terms_ids:
            tid = uuid.UUID(raw) if isinstance(raw, str) else raw
            db.query(TermsAcceptance).filter(TermsAcceptance.terms_id == tid).delete()
            row = db.get(Terms, tid)
            if row is not None:
                db.delete(row)
        db.commit()


def _signup(client, email: str, terms_id: str | None = None, account_type: str = "shopper"):
    body = {
        "email": email,
        "password": "Str0ng!pass9",
        "full_name": "Terms User",
        "account_type": account_type,
        "date_of_birth": "1995-06-15",
    }
    if terms_id is not None:
        body["terms_id"] = terms_id
    return client.post("/api/v1/auth/signup", json=body)


def test_terms_draft_versioning_publish_current_and_sa_only(client):
    sa = _staff(client, "super_admin")
    created_ids: list[str] = []
    try:
        first = client.post("/api/v1/terms", headers=sa["headers"], json=_draft_payload())
        assert first.status_code == 201, first.text
        v1 = first.json()["data"]
        created_ids.append(v1["id"])
        assert v1["version_no"] == 1 and v1["status"] == "draft"

        second = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(title="Console Terms v2 title", summary="Second draft summary text."),
        )
        assert second.status_code == 201, second.text
        v2 = second.json()["data"]
        created_ids.append(v2["id"])
        assert v2["version_no"] == 2

        patched = client.patch(
            f"/api/v1/terms/{v1['id']}",
            headers=sa["headers"],
            json=_draft_payload(title="Console Terms revised"),
        )
        assert patched.status_code == 200 and patched.json()["data"]["title"] == "Console Terms revised"
        malicious = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(content="<p>Hello</p><script>alert(1)</script>"),
        )
        assert malicious.status_code == 422

        admin = _staff(client, "admin")
        assert client.get("/api/v1/terms", headers=admin["headers"]).status_code == 403

        current_before = client.get("/api/v1/terms/current", params={"doc_type": "terms_of_service", "language": "en"})
        assert current_before.status_code == 200 and current_before.json()["data"] is None

        published = client.post(f"/api/v1/terms/{v1['id']}/publish", headers=sa["headers"])
        assert published.status_code == 200, published.text
        body = published.json()["data"]
        assert body["status"] == "published" and body["published_at"] and body["effective_at"]
        assert client.post(f"/api/v1/terms/{v1['id']}/accept", headers=sa["headers"]).status_code == 200
        assert client.patch(
            f"/api/v1/terms/{v1['id']}", headers=sa["headers"], json=_draft_payload(title="No edit")
        ).status_code == 409
        assert client.post(f"/api/v1/terms/{v1['id']}/publish", headers=sa["headers"]).status_code == 409

        current = client.get("/api/v1/terms/current", params={"doc_type": "terms_of_service", "language": "en"})
        assert current.json()["data"]["id"] == v1["id"]

        published2 = client.post(f"/api/v1/terms/{v2['id']}/publish", headers=sa["headers"])
        assert published2.status_code == 200
        current2 = client.get("/api/v1/terms/current", params={"doc_type": "terms_of_service", "language": "en"})
        assert current2.json()["data"]["id"] == v2["id"]
        with SessionLocal() as db:
            assert db.get(Terms, uuid.UUID(v1["id"])).status == "archived"
        assert client.post(f"/api/v1/terms/{v2['id']}/accept", headers=sa["headers"]).status_code == 200
        assert client.post(f"/api/v1/terms/{v2['id']}/publish", headers=sa["headers"]).status_code == 409
        assert client.get("/api/v1/terms/current", params={"doc_type": "bad", "language": "en"}).status_code == 422
    finally:
        _cleanup_terms(created_ids)


def test_terms_gate_blocks_protected_routes_and_accept_unblocks(client):
    sa = _staff(client, "super_admin")
    created_ids: list[str] = []
    try:
        created = client.post("/api/v1/terms", headers=sa["headers"], json=_draft_payload())
        term = created.json()["data"]
        created_ids.append(term["id"])
        published = client.post(f"/api/v1/terms/{term['id']}/publish", headers=sa["headers"])
        assert published.status_code == 200, published.text

        status = client.get("/api/v1/terms/status", headers=sa["headers"])
        assert status.status_code == 200 and status.json()["data"]["must_accept"] is True
        assert status.json()["data"]["terms"]["id"] == term["id"]

        blocked = client.get("/api/v1/admin/dashboard/overview", headers=sa["headers"])
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "TERMS_NOT_ACCEPTED"
        # /me and the terms gate endpoints stay available.
        assert client.get("/api/v1/me", headers=sa["headers"]).status_code == 200
        assert client.get("/api/v1/terms/status", headers=sa["headers"]).status_code == 200

        accepted = client.post(f"/api/v1/terms/{term['id']}/accept", headers=sa["headers"])
        assert accepted.status_code == 200 and accepted.json()["data"] == {"accepted": True}
        duplicate = client.post(f"/api/v1/terms/{term['id']}/accept", headers=sa["headers"])
        assert duplicate.status_code == 200
        assert client.get("/api/v1/terms/status", headers=sa["headers"]).json()["data"]["must_accept"] is False
        allowed = client.get("/api/v1/admin/dashboard/overview", headers=sa["headers"])
        assert allowed.status_code == 200

        # Publishing a new version requires acceptance again; accepting an old version is 409.
        newer = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(title="Console Terms newer"),
        ).json()["data"]
        created_ids.append(newer["id"])
        client.post(f"/api/v1/terms/{newer['id']}/publish", headers=sa["headers"])
        stale = client.post(f"/api/v1/terms/{term['id']}/accept", headers=sa["headers"])
        assert stale.status_code == 409
        assert client.get("/api/v1/admin/dashboard/overview", headers=sa["headers"]).status_code == 403
    finally:
        _cleanup_terms(created_ids)


def test_mobile_signup_terms_contract_same_transaction_and_replay(client):
    sa = _staff(client, "super_admin")
    created_ids: list[str] = []
    try:
        term = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(
                audience="user",
                title="Customer Terms",
                summary="Terms for customer app sign-up.",
            ),
        ).json()["data"]
        created_ids.append(term["id"])
        assert client.post(f"/api/v1/terms/{term['id']}/publish", headers=sa["headers"]).status_code == 200

        missing = _signup(client, f"missing-{uuid.uuid4().hex[:8]}@test.vasoolkaro")
        assert missing.status_code == 422
        email = f"terms-ok-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
        wrong = _signup(client, email, terms_id=str(uuid.uuid4()))
        assert wrong.status_code == 409
        ok = _signup(client, email, terms_id=term["id"])
        assert ok.status_code == 201, ok.text
        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.email == email))
            assert user is not None
            acceptance = db.scalar(
                select(TermsAcceptance).where(
                    TermsAcceptance.terms_id == uuid.UUID(term["id"]), TermsAcceptance.user_id == user.id
                )
            )
            assert acceptance is not None and acceptance.platform in ("web", "mobile")
    finally:
        _cleanup_terms(created_ids)
