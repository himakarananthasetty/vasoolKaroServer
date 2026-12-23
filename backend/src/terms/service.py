"""Terms & Conditions versioning, acceptance, and status checks."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.core.errors import (
    Conflict,
    NotFound,
    TermsImmutable,
    TermsNotFound,
    TermsVersionChanged,
    ValidationError,
)
from src.db.models import AuditLog, Terms, TermsAcceptance, User, UserRole

DOC_TYPES = {"terms", "privacy"}
AUDIENCES = {"customer", "retailer", "all"}
PLATFORMS = {"ios", "android", "web"}

_ACTIVE_HTML = re.compile(r"<\s*(script|style|iframe|object|embed|form)\b|javascript\s*:|on[a-z]+\s*=", re.IGNORECASE)


def _strip(v: str | None) -> str | None:
    return v.strip() if isinstance(v, str) else v


class TermsDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: str
    audience: str
    language_code: str = Field(min_length=2, max_length=20)
    title: str = Field(min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=1000)
    content: str = Field(min_length=1, max_length=200_000)
    change_note: str | None = Field(default=None, max_length=1000)
    requires_accept: bool = True

    @field_validator("doc_type")
    @classmethod
    def _doc_type(cls, v: str) -> str:
        v = v.strip()
        if v not in DOC_TYPES:
            raise ValueError("doc_type must be 'terms' or 'privacy'")
        return v

    @field_validator("audience")
    @classmethod
    def _audience(cls, v: str) -> str:
        v = v.strip()
        if v not in AUDIENCES:
            raise ValueError("audience must be customer, retailer or all")
        return v

    @field_validator("language_code")
    @classmethod
    def _language(cls, v: str) -> str:
        v = v.strip()
        if not (2 <= len(v) <= 20):
            raise ValueError("language_code must be 2-20 characters")
        return v

    @field_validator("title", "summary", "content", "change_note")
    @classmethod
    def _safe_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if _ACTIVE_HTML.search(v):
            raise ValueError("content contains disallowed active HTML")
        return v


class TermsPatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: str | None = None
    audience: str | None = None
    language_code: str | None = Field(default=None, min_length=2, max_length=20)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    summary: str | None = Field(default=None, max_length=1000)
    content: str | None = Field(default=None, min_length=1, max_length=200_000)
    change_note: str | None = Field(default=None, max_length=1000)
    requires_accept: bool | None = None

    @field_validator("doc_type")
    @classmethod
    def _doc_type(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if v not in DOC_TYPES:
            raise ValueError("doc_type must be 'terms' or 'privacy'")
        return v

    @field_validator("audience")
    @classmethod
    def _audience(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if v not in AUDIENCES:
            raise ValueError("audience must be customer, retailer or all")
        return v

    @field_validator("language_code")
    @classmethod
    def _language(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not (2 <= len(v) <= 20):
            raise ValueError("language_code must be 2-20 characters")
        return v

    @field_validator("title", "summary", "content", "change_note")
    @classmethod
    def _safe_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip()
        if _ACTIVE_HTML.search(v):
            raise ValueError("content contains disallowed active HTML")
        return v


class TermsPublishIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    effective_at: datetime | None = None


class TermsAcceptIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: str | None = Field(default=None, max_length=20)
    user_agent: str | None = Field(default=None, max_length=300)

    @field_validator("platform")
    @classmethod
    def _platform(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip().lower()
        if v not in PLATFORMS:
            raise ValueError("platform must be ios, android or web")
        return v


def _roles(db: Session, user: User) -> set[str]:
    return set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())


def _audiences_for_user(db: Session, user: User) -> list[str]:
    roles = _roles(db, user)
    if roles & {"admin", "super_admin", "reviewer"}:
        return ["all"]
    if user.account_type == "retailer" or "retailer" in roles:
        return ["retailer", "all"]
    return ["customer", "all"]


def audience_for_user(db: Session, user: User) -> str:
    return _audiences_for_user(db, user)[0]


def terms_out(row: Terms) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "doc_type": row.doc_type,
        "audience": row.audience,
        "language_code": row.language_code,
        "version_no": int(row.version_no),
        "title": row.title,
        "summary": row.summary,
        "content": row.content,
        "change_note": row.change_note,
        "status": row.status,
        "requires_accept": bool(row.requires_accept),
        "effective_at": row.effective_at,
        "created_by": str(row.created_by) if row.created_by else None,
        "created_at": row.created_at,
        "updated_by": str(row.updated_by) if row.updated_by else None,
        "updated_at": row.updated_at,
        "published_by": str(row.published_by) if row.published_by else None,
        "published_at": row.published_at,
    }


def current_version_public(db: Session, *, doc_type: str, language_code: str) -> Terms:
    now = datetime.now(UTC)

    def _find(lang: str) -> Terms | None:
        return db.scalar(
            select(Terms)
            .where(
                Terms.doc_type == doc_type,
                Terms.audience == "customer",
                Terms.language_code == lang,
                Terms.status == "published",
                Terms.effective_at.is_not(None),
                Terms.effective_at <= now,
            )
            .order_by(Terms.effective_at.desc(), Terms.version_no.desc())
            .limit(1)
        )

    row = _find(language_code)
    if row is None and language_code != "en":
        row = _find("en")
    if row is None:
        raise TermsNotFound()
    return row


def _current_rows_for_user(db: Session, user: User, now: datetime | None = None) -> list[Terms]:
    now = now or datetime.now(UTC)
    audiences = _audiences_for_user(db, user)
    stmt = select(Terms).where(
        Terms.audience.in_(audiences),
        Terms.status == "published",
        Terms.effective_at.is_not(None),
        Terms.effective_at <= now,
    )
    rows = list(db.scalars(stmt).all())
    rows.sort(
        key=lambda r: (
            -(r.effective_at.timestamp() if r.effective_at else 0),
            -r.version_no,
            r.doc_type != "terms",
        )
    )
    return rows


def _accepted_ids(db: Session, user_id: uuid.UUID) -> set[uuid.UUID]:
    return set(db.scalars(select(TermsAcceptance.terms_id).where(TermsAcceptance.user_id == user_id)).all())


def required_current_for_user(db: Session, user: User) -> Terms | None:
    rows = _current_rows_for_user(db, user)
    if not rows:
        return None
    newest = rows[0]
    if newest.requires_accept and newest.id not in _accepted_ids(db, user.id):
        return newest
    return None


def user_must_accept_terms(db: Session, user: User) -> bool:
    """Single-query hot-path check used by the auth dependency."""
    return bool(
        db.scalar(
            text(
                """
                WITH who AS (
                  SELECT
                    COALESCE(bool_or(role IN ('admin', 'super_admin', 'reviewer')), false) AS is_admin,
                    COALESCE(bool_or(role = 'retailer'), false) AS is_retailer
                    FROM vasoolkaro_customer_user_roles
                   WHERE user_id = :uid
                ), newest AS (
                  SELECT t.id, t.requires_accept
                    FROM vasoolkaro_customer_terms t
                    CROSS JOIN who
                   WHERE t.status = 'published'
                     AND t.effective_at IS NOT NULL
                     AND t.effective_at <= now()
                     AND (
                       t.audience = 'all'
                       OR (t.audience = 'retailer' AND (who.is_retailer OR :account_type = 'retailer'))
                       OR (t.audience = 'customer' AND NOT who.is_admin AND NOT (who.is_retailer OR :account_type = 'retailer'))
                     )
                   ORDER BY t.effective_at DESC, t.version_no DESC
                   LIMIT 1
                )
                SELECT EXISTS (
                  SELECT 1 FROM newest n
                   WHERE n.requires_accept
                     AND NOT EXISTS (
                       SELECT 1 FROM vasoolkaro_customer_terms_acceptances a
                        WHERE a.terms_id = n.id AND a.user_id = :uid
                     )
                )
                """
            ),
            {"uid": user.id, "account_type": user.account_type},
        )
    )


def status_for_user(db: Session, user: User) -> dict[str, Any]:
    rows = _current_rows_for_user(db, user)
    if not rows:
        return {"must_accept": False, "terms": None}
    newest = rows[0]
    accepted = _accepted_ids(db, user.id)
    must_accept = bool(newest.requires_accept and newest.id not in accepted)
    return {"must_accept": must_accept, "terms": terms_out(newest)}


def list_terms(db: Session) -> list[Terms]:
    return list(db.scalars(select(Terms).order_by(Terms.created_at.desc(), Terms.version_no.desc())).all())


def create_draft(db: Session, actor: User, body: TermsDraftIn) -> Terms:
    max_version = (
        db.scalar(
            select(func.max(Terms.version_no)).where(
                Terms.doc_type == body.doc_type,
                Terms.audience == body.audience,
                Terms.language_code == body.language_code,
            )
        )
        or 0
    )
    row = Terms(
        id=uuid.uuid4(),
        doc_type=body.doc_type,
        audience=body.audience,
        language_code=body.language_code,
        version_no=int(max_version) + 1,
        title=body.title,
        summary=body.summary,
        content=body.content,
        change_note=body.change_note,
        status="draft",
        requires_accept=body.requires_accept,
        created_by=actor.id,
        updated_by=actor.id,
        updated_at=datetime.now(UTC),
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise Conflict("Terms version conflict; retry draft creation.") from exc
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            actor_kind="admin",
            action="terms.create",
            entity_type="terms",
            entity_id=str(row.id),
            detail={
                "doc_type": row.doc_type,
                "audience": row.audience,
                "language_code": row.language_code,
                "version_no": row.version_no,
            },
        )
    )
    return row


def update_draft(db: Session, actor: User, terms_id: uuid.UUID, body: TermsPatchIn) -> Terms:
    row = db.get(Terms, terms_id)
    if row is None:
        raise NotFound("Terms version not found.")
    if row.status != "draft":
        raise TermsImmutable()
    data = body.model_dump(exclude_unset=True)
    for field in (
        "doc_type",
        "audience",
        "language_code",
        "title",
        "summary",
        "content",
        "change_note",
        "requires_accept",
    ):
        if field in data:
            value = data[field]
            if field in {"doc_type", "audience", "language_code", "title", "content", "requires_accept"} and value is None:
                continue
            setattr(row, field, value)
    row.updated_by = actor.id
    row.updated_at = datetime.now(UTC)
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            actor_kind="admin",
            action="terms.update_draft",
            entity_type="terms",
            entity_id=str(row.id),
            detail={"version_no": row.version_no},
        )
    )
    return row


def publish(db: Session, actor: User, terms_id: uuid.UUID, effective_at: datetime | None = None) -> Terms:
    row = db.get(Terms, terms_id)
    if row is None:
        raise NotFound("Terms version not found.")
    if row.status != "draft":
        raise TermsImmutable()
    now = datetime.now(UTC)
    if effective_at is not None and effective_at.tzinfo is None:
        effective_at = effective_at.replace(tzinfo=UTC)
    row.status = "published"
    row.published_by = actor.id
    row.published_at = now
    row.effective_at = effective_at or row.effective_at or now
    row.updated_by = actor.id
    row.updated_at = now
    db.flush()
    db.add(
        AuditLog(
            actor_user_id=actor.id,
            actor_kind="admin",
            action="terms.publish",
            entity_type="terms",
            entity_id=str(row.id),
            detail={
                "doc_type": row.doc_type,
                "audience": row.audience,
                "language_code": row.language_code,
                "version_no": row.version_no,
                "effective_at": row.effective_at.isoformat() if row.effective_at else None,
            },
        )
    )
    return row


def accept_terms(
    db: Session,
    user: User,
    terms_id: uuid.UUID,
    *,
    platform: str | None,
    ip_address: str | None,
    user_agent: str | None,
) -> TermsAcceptance:
    if platform is not None and platform not in PLATFORMS:
        raise ValidationError("platform must be ios, android or web.")
    row = db.get(Terms, terms_id)
    if row is None or row.status != "published":
        raise NotFound("Terms version not found.")
    existing = db.scalar(
        select(TermsAcceptance).where(TermsAcceptance.terms_id == row.id, TermsAcceptance.user_id == user.id)
    )
    if existing is not None:
        return existing
    acceptance = TermsAcceptance(
        terms_id=row.id,
        user_id=user.id,
        accepted_at=datetime.now(UTC),
        platform=platform,
        ip_address=ip_address,
        user_agent=(user_agent or None),
    )
    db.add(acceptance)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(
            select(TermsAcceptance).where(TermsAcceptance.terms_id == row.id, TermsAcceptance.user_id == user.id)
        )
        if existing is not None:
            return existing
        raise
    db.add(
        AuditLog(
            actor_user_id=user.id,
            actor_kind="admin" if _roles(db, user) & {"admin", "super_admin", "reviewer"} else "user",
            action="terms.accept",
            entity_type="terms",
            entity_id=str(row.id),
            detail={"version_no": row.version_no, "platform": platform},
        )
    )
    return acceptance


def validate_signup_terms(
    db: Session,
    user: User,
    terms_id: uuid.UUID | None,
    *,
    platform: str | None,
    ip_address: str | None,
    user_agent: str | None,
) -> None:
    required = required_current_for_user(db, user)
    if required is None:
        return
    if terms_id is None or terms_id != required.id:
        raise TermsVersionChanged()
    if platform is not None and platform not in PLATFORMS:
        platform = "web"
    existing = db.scalar(
        select(TermsAcceptance).where(TermsAcceptance.terms_id == required.id, TermsAcceptance.user_id == user.id)
    )
    if existing is not None:
        return
    db.add(
        TermsAcceptance(
            terms_id=required.id,
            user_id=user.id,
            accepted_at=datetime.now(UTC),
            platform=platform,
            ip_address=ip_address,
            user_agent=user_agent,
        )
    )
    db.flush()
