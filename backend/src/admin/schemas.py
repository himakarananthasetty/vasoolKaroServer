"""Pydantic request schemas for admin endpoints.

Unknown privileged fields are rejected; nothing here accepts roles, account
types, financial balances, or security fields.
"""

from __future__ import annotations

import re
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AdminCustomerCreateIn(_StrictModel):
    full_name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=320)

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("full_name must not be empty")
        return v

    @field_validator("email")
    @classmethod
    def _norm_email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("invalid email address")
        return v


class AdminRetailerCreateIn(_StrictModel):
    owner_name: str = Field(min_length=1, max_length=120)
    email: str = Field(min_length=3, max_length=320)
    business_name: str = Field(min_length=2, max_length=80)
    store_id: uuid.UUID | None = None

    @field_validator("owner_name", "business_name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be empty")
        return v

    @field_validator("business_name")
    @classmethod
    def _business_len(cls, v: str) -> str:
        if not (2 <= len(v) <= 80):
            raise ValueError("business_name must be 2-80 characters")
        return v

    @field_validator("email")
    @classmethod
    def _norm_email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("invalid email address")
        return v


class SystemSettingPatchIn(_StrictModel):
    enabled: bool


class AdminTeamInviteIn(_StrictModel):
    full_name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=3, max_length=320)
    role: str = Field(default="admin", pattern="^(admin|super_admin)$")

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not (2 <= len(v) <= 80):
            raise ValueError("full_name must be 2-80 characters")
        return v

    @field_validator("email")
    @classmethod
    def _norm_email(cls, v: str) -> str:
        v = v.strip().lower()
        if "@" not in v or v.startswith("@") or v.endswith("@"):
            raise ValueError("invalid email address")
        return v


class AdminTeamReasonIn(_StrictModel):
    reason: str = Field(min_length=3, max_length=200)


class AdminTeamNoteIn(_StrictModel):
    note: str | None = Field(default=None, max_length=200)


class AdminStoreAssignmentIn(_StrictModel):
    store_ids: list[uuid.UUID] = Field(max_length=200)


# ---------------------------------------------------------------------------
# User management / account administration (Section J)
# ---------------------------------------------------------------------------

_PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")


def _clean_email(v: str) -> str:
    email = v.strip().lower()
    if "@" not in email or email.startswith("@") or email.endswith("@") or len(email) < 3:
        raise ValueError("invalid email address")
    return email


def _clean_phone(v: str | None) -> str | None:
    if v is None:
        return None
    phone = v.strip()
    if phone == "":
        return None
    if not _PHONE_RE.match(phone):
        raise ValueError("phone must be 7-15 digits with an optional leading +")
    return phone


class AdminUserCreateIn(_StrictModel):
    full_name: str = Field(min_length=2, max_length=80)
    email: str = Field(min_length=3, max_length=320)
    phone: str | None = Field(default=None, max_length=20)
    password: str | None = Field(default=None, min_length=8, max_length=128)
    status: Literal["active", "suspended"] | None = None

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not (2 <= len(v) <= 80):
            raise ValueError("full_name must be 2-80 characters")
        return v

    @field_validator("email")
    @classmethod
    def _norm_email(cls, v: str) -> str:
        return _clean_email(v)

    @field_validator("phone")
    @classmethod
    def _norm_phone(cls, v: str | None) -> str | None:
        return _clean_phone(v)


class AdminAccountCreateIn(AdminUserCreateIn):
    store_ids: list[uuid.UUID] = Field(min_length=1, max_length=200)


class AdminUserUpdateIn(_StrictModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=80)
    phone: str | None = Field(default=None, max_length=20)
    status: Literal["active", "suspended"] | None = None

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if not (2 <= len(v) <= 80):
            raise ValueError("full_name must be 2-80 characters")
        return v

    @field_validator("phone")
    @classmethod
    def _norm_phone(cls, v: str | None) -> str | None:
        return _clean_phone(v)


class AdminCashbackGrantIn(_StrictModel):
    amount_cents: int = Field(gt=0, le=100_000_000)
    reason: str = Field(min_length=3, max_length=200)
    idempotency_key: str = Field(min_length=1, max_length=64)

    @field_validator("reason", "idempotency_key")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()


class AdminCashbackRevokeIn(AdminCashbackGrantIn):
    source_transaction_id: uuid.UUID


class AdminPasswordResetIn(_StrictModel):
    new_password: str = Field(min_length=8, max_length=128)


class AdminUserAccessIn(_StrictModel):
    status: Literal["active", "suspended"]
    reason: str | None = Field(default=None, max_length=200)

    @field_validator("reason")
    @classmethod
    def _strip_reason(cls, v: str | None) -> str | None:
        return v.strip() if isinstance(v, str) else v
