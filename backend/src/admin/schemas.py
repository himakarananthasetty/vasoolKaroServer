"""Pydantic request schemas for admin endpoints.

Unknown privileged fields are rejected; nothing here accepts roles, account
types, financial balances, or security fields.
"""

from __future__ import annotations

import uuid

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
