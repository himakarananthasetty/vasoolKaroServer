"""User location saving: POST /me/location (docs/BACKEND_HANDOFF.md)."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select

from src.core.db import SessionLocal
from src.db.models import RateLimitEvent, UserLocation


def _body(**overrides):
    payload = {
        "latitude": 12.971599,
        "longitude": 77.594566,
        "accuracy_meters": 8.5,
        "recorded_at": "2026-12-15T10:30:00Z",
    }
    payload.update(overrides)
    return payload


def test_location_requires_auth(client):
    r = client.post("/api/v1/me/location", json=_body())
    assert r.status_code == 401


def test_location_saved_for_authenticated_user(client, shopper):
    r = client.post("/api/v1/me/location", headers=shopper["headers"], json=_body())
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True}

    with SessionLocal() as db:
        row = db.get(UserLocation, shopper["user"]["id"])
        assert row is not None
        assert float(row.latitude) == 12.971599
        assert float(row.longitude) == 77.594566
        assert row.accuracy_meters == 8.5
        assert row.recorded_at == datetime(2026, 12, 15, 10, 30, tzinfo=UTC)


def test_location_overwrites_single_row(client, shopper):
    assert client.post("/api/v1/me/location", headers=shopper["headers"], json=_body()).status_code == 200
    assert (
        client.post(
            "/api/v1/me/location",
            headers=shopper["headers"],
            json=_body(latitude=13.0, longitude=78.0, accuracy_meters=None),
        ).status_code
        == 200
    )

    with SessionLocal() as db:
        count = db.scalar(select(func.count()).select_from(UserLocation).where(UserLocation.user_id == shopper["user"]["id"]))
        assert count == 1
        row = db.get(UserLocation, shopper["user"]["id"])
        assert row is not None
        assert float(row.latitude) == 13.0
        assert float(row.longitude) == 78.0
        assert row.accuracy_meters is None


def test_location_is_private_per_user(client, shopper, retailer):
    assert client.post("/api/v1/me/location", headers=shopper["headers"], json=_body()).status_code == 200

    with SessionLocal() as db:
        assert db.get(UserLocation, shopper["user"]["id"]) is not None
        assert db.get(UserLocation, retailer["user"]["id"]) is None


def test_location_rejects_out_of_range_and_unknown_fields(client, shopper):
    for payload in (
        _body(latitude=90.1),
        _body(latitude=-90.1),
        _body(longitude=180.1),
        _body(longitude=-180.1),
        _body(accuracy_meters=-1),
        {**_body(), "user_id": "00000000-0000-0000-0000-000000000000"},
    ):
        r = client.post("/api/v1/me/location", headers=shopper["headers"], json=payload)
        assert r.status_code == 422, (payload, r.text)


def test_location_rate_limited_per_user(client, shopper):
    user_id = shopper["user"]["id"]
    with SessionLocal() as db:
        for _ in range(30):
            db.add(
                RateLimitEvent(
                    action="location_save",
                    subject_kind="user",
                    subject_id=str(user_id),
                    occurred_at=datetime.now(UTC),
                )
            )
        db.commit()

    r = client.post("/api/v1/me/location", headers=shopper["headers"], json=_body())
    assert r.status_code == 429
    assert r.json()["error"]["code"] == "rate_limited"
