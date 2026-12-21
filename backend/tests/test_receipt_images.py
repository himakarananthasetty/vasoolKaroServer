"""Receipt image evidence upload, storage, authorization and retrieval."""

from __future__ import annotations

import base64
import hashlib
import uuid
from pathlib import Path

from sqlalchemy import select

from src.core.config import get_settings
from src.core.db import SessionLocal
from src.db.models import Receipt, ReceiptImage, User
from tests.test_stores_foundation import _assign, _staff, _store

JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAusB9Wl2nOQAAAAASUVORK5CYII=")
WEBP_DATA = b"WEBPVP8 " + b"0" * 16
WEBP = b"RIFF" + len(WEBP_DATA).to_bytes(4, "little") + WEBP_DATA
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


def _rn(base: str) -> str:
    return f"{base}-{uuid.uuid4().hex[:10]}"


def _submit_claim(client, shopper, offer) -> str:
    r = client.post(
        "/api/v1/claims/receipts",
        headers=shopper["headers"],
        json={
            "offer_id": offer["id"],
            "merchant_name": "Test Stores",
            "purchase_date": "2026-11-10",
            "total_cents": 30000,
            "receipt_number": _rn("INV"),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _upload(
    client,
    receipt_id: str,
    headers: dict,
    *,
    content: bytes = JPEG,
    filename: str = "receipt.jpg",
    content_type: str = "image/jpeg",
    field: str = "image",
):
    return client.post(
        f"/api/v1/claims/receipts/{receipt_id}/image",
        headers=headers,
        files={field: (filename, content, content_type)},
    )


def test_owner_upload_replace_retrieve_and_pdf_support(client, shopper, offer):
    receipt_id = _submit_claim(client, shopper, offer)

    uploaded = _upload(client, receipt_id, shopper["headers"], content=JPEG)
    assert uploaded.status_code == 201, uploaded.text
    body = uploaded.json()
    assert body["receipt_id"] == receipt_id
    assert body["content_type"] == "image/jpeg"
    assert body["size_bytes"] == len(JPEG)
    assert body["sha256"] == hashlib.sha256(JPEG).hexdigest()
    assert body["original_filename"] == "receipt.jpg"
    assert body["uploaded_at"]

    got = client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert got.status_code == 200
    assert got.headers["content-type"].startswith("image/jpeg")
    assert got.content == JPEG
    assert got.headers["cache-control"] == "private, no-store"

    with SessionLocal() as db:
        first_row = db.scalar(select(ReceiptImage).where(ReceiptImage.receipt_id == uuid.UUID(receipt_id)))
        assert first_row is not None
        old_key = first_row.storage_key
        old_path = Path(get_settings().receipt_image_dir) / old_key

    # Replacing replaces metadata and removes the old file.
    replaced = _upload(
        client,
        receipt_id,
        shopper["headers"],
        content=PNG,
        filename="../nested/receipt.png",
        content_type="image/png",
    )
    assert replaced.status_code == 201, replaced.text
    body2 = replaced.json()
    assert body2["content_type"] == "image/png"
    assert body2["original_filename"] == "receipt.png"
    assert body2["sha256"] == hashlib.sha256(PNG).hexdigest()
    got2 = client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert got2.status_code == 200
    assert got2.headers["content-type"].startswith("image/png")
    assert got2.content == PNG
    with SessionLocal() as db:
        row = db.scalar(select(ReceiptImage).where(ReceiptImage.receipt_id == uuid.UUID(receipt_id)))
        assert row is not None
        assert row.storage_key != old_key
        assert not old_path.exists()

    # WebP and PDF are accepted and served with their real media type.
    webp_up = _upload(
        client, receipt_id, shopper["headers"], content=WEBP, filename="receipt.webp", content_type="image/webp", field="file"
    )
    assert webp_up.status_code == 201, webp_up.text
    assert webp_up.json()["content_type"] == "image/webp"
    pdf_up = _upload(
        client, receipt_id, shopper["headers"], content=PDF, filename="receipt.pdf", content_type="application/pdf"
    )
    assert pdf_up.status_code == 201, pdf_up.text
    assert pdf_up.json()["content_type"] == "application/pdf"
    pdf_got = client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert pdf_got.status_code == 200
    assert pdf_got.headers["content-type"].startswith("application/pdf")
    assert pdf_got.content == PDF


def test_upload_rejects_invalid_empty_oversize_and_missing(client, shopper, offer, monkeypatch):
    receipt_id = _submit_claim(client, shopper, offer)

    assert _upload(client, receipt_id, shopper["headers"], content=b"", filename="empty.jpg").status_code == 400
    assert (
        _upload(client, receipt_id, shopper["headers"], content=b"plain text not image", filename="fake.jpg").status_code == 400
    )
    assert (
        _upload(
            client,
            receipt_id,
            shopper["headers"],
            content=b"\x89PNG\r\n\x1a\n" + b"not really a png",
            filename="fake.png",
            content_type="image/png",
        ).status_code
        == 400
    )
    assert (
        _upload(
            client,
            receipt_id,
            shopper["headers"],
            content=b"RIFF\x00\x00\x00\x00WEBPbad",
            filename="fake.webp",
            content_type="image/webp",
        ).status_code
        == 400
    )
    # No image yet -> honest 404, not empty success.
    missing = client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert missing.status_code == 404
    assert missing.json()["success"] is False

    # Oversize is rejected using configured limit.
    settings = get_settings()
    monkeypatch.setattr(settings, "receipt_image_max_bytes", 32)
    oversize = _upload(client, receipt_id, shopper["headers"], content=JPEG + b"x" * 64)
    assert oversize.status_code == 400
    assert "size limit" in oversize.json()["message"].lower()

    # No file field is a validation error.
    no_file = client.post(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert no_file.status_code == 400


def test_owner_only_authorization_and_auth_required(client, shopper, offer):
    receipt_id = _submit_claim(client, shopper, offer)
    assert _upload(client, receipt_id, shopper["headers"]).status_code == 201

    other_email = f"other-{uuid.uuid4().hex[:8]}@test.vasoolkaro"
    signup = client.post(
        "/api/v1/auth/signup",
        json={"email": other_email, "password": "Str0ng!pass9", "full_name": "Other", "account_type": "shopper"},
    )
    assert signup.status_code == 201
    other_headers = {"Authorization": f"Bearer {signup.json()['access_token']}"}
    # Another user cannot replace or read the image (404 avoids existence leak).
    assert _upload(client, receipt_id, other_headers).status_code == 404
    assert client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=other_headers).status_code == 404
    # Unauthenticated requests get 401.
    assert (
        client.post(f"/api/v1/claims/receipts/{receipt_id}/image", files={"image": ("r.jpg", JPEG, "image/jpeg")}).status_code
        == 401
    )
    assert client.get(f"/api/v1/claims/receipts/{receipt_id}/image").status_code == 401

    # Owner still sees the original image after denied replacement attempt.
    got = client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert got.status_code == 200 and got.content == JPEG


def test_store_and_admin_image_authorization(client, shopper, retailer, offer):
    store_id = _store("Image Evidence Store")
    other_store = _store("Other Image Store")
    with SessionLocal() as db:
        user = db.get(User, uuid.UUID(retailer["user"]["id"]))
        user.store_id = store_id
        db.commit()
    receipt_id = _submit_claim(client, shopper, offer)
    with SessionLocal() as db:
        receipt = db.get(Receipt, uuid.UUID(receipt_id))
        assert receipt is not None and receipt.store_id == store_id
    assert _upload(client, receipt_id, shopper["headers"]).status_code == 201

    super_admin = _staff(client, "super_admin")
    assigned_admin = _staff(client, "admin")
    other_admin = _staff(client, "admin")
    _assign(assigned_admin["id"], store_id)
    _assign(other_admin["id"], other_store)

    for headers in (super_admin["headers"], assigned_admin["headers"]):
        got = client.get(f"/api/v1/stores/{store_id}/receipts/{receipt_id}/image", headers=headers)
        assert got.status_code == 200, got.text
        assert got.headers["content-type"].startswith("image/jpeg")
        assert got.content == JPEG

    # Out-of-scope/nonexistent store paths follow store scope contract.
    assert (
        client.get(f"/api/v1/stores/{store_id}/receipts/{receipt_id}/image", headers=other_admin["headers"]).status_code == 403
    )
    assert (
        client.get(f"/api/v1/stores/{uuid.uuid4()}/receipts/{receipt_id}/image", headers=other_admin["headers"]).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/stores/{other_store}/receipts/{receipt_id}/image", headers=super_admin["headers"]).status_code
        == 404
    )

    # Admin review retrieval: super and assigned admin allowed; other admin 404; shopper 403.
    assert client.get(f"/api/v1/admin/receipts/{receipt_id}/image", headers=super_admin["headers"]).status_code == 200
    assert client.get(f"/api/v1/admin/receipts/{receipt_id}/image", headers=assigned_admin["headers"]).status_code == 200
    assert client.get(f"/api/v1/admin/receipts/{receipt_id}/image", headers=other_admin["headers"]).status_code == 404
    assert client.get(f"/api/v1/admin/receipts/{receipt_id}/image", headers=shopper["headers"]).status_code == 403

    # Missing image on a receipt still returns honest 404 on all retrieval routes.
    other_receipt = _submit_claim(client, shopper, offer)
    assert (
        client.get(f"/api/v1/stores/{store_id}/receipts/{other_receipt}/image", headers=super_admin["headers"]).status_code
        == 404
    )
    assert client.get(f"/api/v1/admin/receipts/{other_receipt}/image", headers=super_admin["headers"]).status_code == 404
    assert client.get(f"/api/v1/claims/receipts/{other_receipt}/image", headers=shopper["headers"]).status_code == 404


def test_missing_storage_file_returns_not_found(client, shopper, offer):
    receipt_id = _submit_claim(client, shopper, offer)
    assert _upload(client, receipt_id, shopper["headers"]).status_code == 201
    with SessionLocal() as db:
        row = db.scalar(select(ReceiptImage).where(ReceiptImage.receipt_id == uuid.UUID(receipt_id)))
        assert row is not None
        key = row.storage_key
    path = Path(get_settings().receipt_image_dir) / key
    path.unlink(missing_ok=True)
    got = client.get(f"/api/v1/claims/receipts/{receipt_id}/image", headers=shopper["headers"])
    assert got.status_code == 404
    assert got.json()["success"] is False
