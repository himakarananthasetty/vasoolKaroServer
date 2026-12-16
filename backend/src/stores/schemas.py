"""Pydantic request schemas for store-level cashback mutations."""

from __future__ import annotations

import uuid

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CashbackGrantIn(_StrictModel):
    amount_cents: int = Field(gt=0, le=100_000_000)
    reason: str = Field(min_length=3, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=64)

    @field_validator("reason", "idempotency_key")
    @classmethod
    def strip(cls, value: str) -> str:
        return value.strip()


class CashbackRevokeIn(_StrictModel):
    amount_cents: int = Field(gt=0, le=100_000_000)
    source_transaction_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=200)
    idempotency_key: str = Field(min_length=8, max_length=64)

    @field_validator("reason", "idempotency_key")
    @classmethod
    def strip(cls, value: str) -> str:
        return value.strip()
