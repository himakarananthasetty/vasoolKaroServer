from __future__ import annotations

import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class SignupIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = Field(default=None, max_length=120)
    account_type: str = Field(default="shopper", pattern="^(shopper|retailer)$")
    business_name: str | None = Field(default=None, max_length=80)
    date_of_birth: date | None = None
    terms_id: uuid.UUID | None = None

    @field_validator("full_name", "business_name")
    @classmethod
    def strip(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v


class RegisterIn(BaseModel):
    """Dashboard "Create account" (admin-backend-handoff §2).

    Only the three fields the screen sends are accepted; ``extra="forbid"``
    rejects attempts to smuggle in ``role``/``account_type``/financial fields.
    """

    model_config = ConfigDict(extra="forbid")

    full_name: str = Field(min_length=2, max_length=80)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    terms_id: uuid.UUID | None = None

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not (2 <= len(v) <= 80):
            raise ValueError("full_name must be 2-80 characters")
        return v


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class RefreshIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_token: str


class PasswordChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class PasswordRecoveryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr


class PasswordRecoveryConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=16, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    full_name: str | None
    account_type: str
    business_name: str | None
    phone_number: str | None
    date_of_birth: date | None
    address: str | None
    avatar_path: str | None
    referral_code: str
    referred_by: uuid.UUID | None
    notify_offers: bool
    notify_receipts: bool
    marketing_opt_in: bool
    personalised_offers: bool
    deactivated_at: datetime | None
    must_change_password: bool = False
    created_at: datetime
    updated_at: datetime


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: ProfileOut
