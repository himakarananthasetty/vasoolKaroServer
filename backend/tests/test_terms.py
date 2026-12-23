"""Terms & Conditions management, acceptance gate, and mobile signup contract."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from src.core.db import SessionLocal
from src.db.models import Terms, TermsAcceptance, User
from tests.test_stores_foundation import _staff


def _draft_payload(**overrides):
    payload = {
        "doc_type": "terms",
        "audience": "customer",
        "language_code": "en",
        "title": "Terms and Conditions",
        "summary": "Short plain-language summary",
        "content": "Full plain text terms and conditions content.",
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


def test_terms_draft_versioning_publish_current_fallback_and_immutability(client):
    sa = _staff(client, "super_admin")
    created_ids: list[str] = []
    try:
        first = client.post("/api/v1/terms", headers=sa["headers"], json=_draft_payload())
        assert first.status_code == 201, first.text
        v1 = first.json()
        created_ids.append(v1["id"])
        assert v1["version_no"] == 1 and v1["status"] == "draft" and v1["doc_type"] == "terms"

        second = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(title="Terms v2 title"),
        )
        assert second.status_code == 201
        v2 = second.json()
        created_ids.append(v2["id"])
        assert v2["version_no"] == 2

        patched = client.patch(
            f"/api/v1/terms/{v1['id']}",
            headers=sa["headers"],
            json={"title": "Terms revised", "summary": None},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["title"] == "Terms revised" and patched.json()["summary"] is None
        malicious = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(content="<p>Hello</p><script>alert(1)</script>"),
        )
        assert malicious.status_code == 422

        admin = _staff(client, "admin")
        assert client.get("/api/v1/terms", headers=admin["headers"]).status_code == 403

        missing = client.get("/api/v1/terms/current", params={"doc_type": "terms", "language": "en"})
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "terms_not_found"

        published = client.post(f"/api/v1/terms/{v1['id']}/publish", headers=sa["headers"], json={})
        assert published.status_code == 200, published.text
        body = published.json()
        assert body["status"] == "published" and body["published_at"] and body["effective_at"]
        immutable = client.patch(f"/api/v1/terms/{v1['id']}", headers=sa["headers"], json={"title": "No edit"})
        assert immutable.status_code == 409 and immutable.json()["error"]["code"] == "terms_immutable"
        replay = client.post(f"/api/v1/terms/{v1['id']}/publish", headers=sa["headers"], json={})
        assert replay.status_code == 409 and replay.json()["error"]["code"] == "terms_immutable"

        current = client.get("/api/v1/terms/current", params={"doc_type": "terms", "language": "en"})
        assert current.status_code == 200 and current.json()["id"] == v1["id"]
        fallback = client.get("/api/v1/terms/current", params={"doc_type": "terms", "language": "hi"})
        assert fallback.status_code == 200 and fallback.json()["id"] == v1["id"]
        assert fallback.json()["language_code"] == "en"
        assert client.get("/api/v1/terms/current", params={"doc_type": "bad", "language": "en"}).status_code == 422

        published2 = client.post(f"/api/v1/terms/{v2['id']}/publish", headers=sa["headers"], json={})
        assert published2.status_code == 200
        current2 = client.get("/api/v1/terms/current", params={"doc_type": "terms", "language": "en"})
        assert current2.json()["id"] == v2["id"]
        assert client.post(f"/api/v1/terms/{v2['id']}/publish", headers=sa["headers"], json={}).status_code == 409
    finally:
        _cleanup_terms(created_ids)


def test_terms_gate_blocks_protected_routes_and_accept_unblocks(client):
    sa = _staff(client, "super_admin")
    created_ids: list[str] = []
    try:
        created = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(audience="all", title="Terms for everyone", summary="Summary for all users."),
        )
        term = created.json()
        created_ids.append(term["id"])
        published = client.post(f"/api/v1/terms/{term['id']}/publish", headers=sa["headers"], json={})
        assert published.status_code == 200, published.text

        status = client.get("/api/v1/terms/status", headers=sa["headers"])
        assert status.status_code == 200 and status.json()["must_accept"] is True
        assert status.json()["terms"]["id"] == term["id"]

        blocked = client.get("/api/v1/admin/dashboard/overview", headers=sa["headers"])
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "TERMS_NOT_ACCEPTED"
        assert client.get("/api/v1/me", headers=sa["headers"]).status_code == 403
        assert client.get("/api/v1/terms/status", headers=sa["headers"]).status_code == 200

        accepted = client.post(
            f"/api/v1/terms/{term['id']}/accept",
            headers=sa["headers"],
            json={"platform": "web"},
        )
        assert accepted.status_code == 200 and accepted.json() == {"accepted": True}
        duplicate = client.post(f"/api/v1/terms/{term['id']}/accept", headers=sa["headers"], json={})
        assert duplicate.status_code == 200
        assert client.get("/api/v1/terms/status", headers=sa["headers"]).json()["must_accept"] is False
        assert client.get("/api/v1/admin/dashboard/overview", headers=sa["headers"]).status_code == 200

        newer = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(audience="all", title="Terms newer", summary="Newer summary for all users."),
        ).json()
        created_ids.append(newer["id"])
        client.post(f"/api/v1/terms/{newer['id']}/publish", headers=sa["headers"], json={})
        assert client.get("/api/v1/terms/status", headers=sa["headers"]).json()["must_accept"] is True
        assert client.get("/api/v1/terms", headers=sa["headers"]).status_code == 200
        assert client.get("/api/v1/admin/dashboard/overview", headers=sa["headers"]).status_code == 403
        assert client.post(
            f"/api/v1/terms/{newer['id']}/accept", headers=sa["headers"], json={"platform": "ios"}
        ).status_code == 200
        assert client.get("/api/v1/terms/status", headers=sa["headers"]).json()["must_accept"] is False
        with SessionLocal() as db:
            rows = db.scalars(
                select(TermsAcceptance).where(TermsAcceptance.user_id == sa["id"]).order_by(TermsAcceptance.accepted_at)
            ).all()
            assert len(rows) == 2
    finally:
        _cleanup_terms(created_ids)


def test_mobile_signup_terms_contract_same_transaction_and_version_changed(client):
    sa = _staff(client, "super_admin")
    created_ids: list[str] = []
    try:
        term = client.post(
            "/api/v1/terms",
            headers=sa["headers"],
            json=_draft_payload(audience="customer", title="Customer Terms", summary="Terms for customer app sign-up."),
        ).json()
        created_ids.append(term["id"])
        assert client.post(f"/api/v1/terms/{term['id']}/publish", headers=sa["headers"], json={}).status_code == 200

        email = f"terms-ok-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
        missing = _signup(client, f"missing-{uuid.uuid4().hex[:8]}@test.vasoolkaro")
        assert missing.status_code == 409 and missing.json()["error"]["code"] == "terms_version_changed"
        wrong = _signup(client, email, terms_id=str(uuid.uuid4()))
        assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "terms_version_changed"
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
            assert acceptance is not None and acceptance.platform in ("web", "ios", "android", None)
    finally:
        _cleanup_terms(created_ids)
