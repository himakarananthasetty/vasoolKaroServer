from __future__ import annotations

import math
from datetime import UTC, date, datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ProfileUpdateIn(BaseModel):
    """Field allow-list — mirrors the old column-level grants."""

    full_name: str | None = Field(default=None, max_length=120)
    phone_number: str | None = Field(default=None, max_length=20)
    date_of_birth: date | None = None
    address: str | None = Field(default=None, max_length=200)
    notify_offers: bool | None = None
    notify_receipts: bool | None = None
    marketing_opt_in: bool | None = None
    personalised_offers: bool | None = None

    @field_validator("full_name", "phone_number", "address")
    @classmethod
    def strip(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v


class UserLocationIn(BaseModel):
    """POST /me/location body (docs/BACKEND_HANDOFF.md "User location saving").

    ``extra="forbid"`` keeps callers from supplying another user's id or any
    field outside this contract. The row is always keyed to the token owner.
    """

    model_config = ConfigDict(extra="forbid")

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_meters: float | None = Field(default=None, ge=0)
    recorded_at: datetime

    @field_validator("latitude", "longitude", "accuracy_meters")
    @classmethod
    def _finite(cls, v: float | None) -> float | None:
        if v is not None and not math.isfinite(v):
            raise ValueError("must be a finite number")
        return v

    @field_validator("recorded_at")
    @classmethod
    def _aware(cls, v: datetime) -> datetime:
        return v if v.tzinfo is not None else v.replace(tzinfo=UTC)


class ProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: object
    email: str
    full_name: str | None
    account_type: str
    business_name: str | None
    phone_number: str | None
    date_of_birth: date | None
    address: str | None
    avatar_path: str | None
    referral_code: str
    referred_by: object | None
    notify_offers: bool
    notify_receipts: bool
    marketing_opt_in: bool
    personalised_offers: bool
    deactivated_at: datetime | None
    must_change_password: bool = False
    created_at: datetime
    updated_at: datetime
    # Authorization (read-only; derived from user_roles, never accepted as input)
    role: str | None = None
    admin_level: str | None = None
