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

from src.core.errors import Conflict, NotFound, TermsValidationError, ValidationError
from src.db.models import AuditLog, Terms, TermsAcceptance, User, UserRole

DOC_TYPES = {"terms_of_service", "privacy_policy"}
AUDIENCES = {"admin", "user", "retailer"}
LANGUAGES = {"en", "hi"}
PLATFORMS = {"web", "mobile"}

_ACTIVE_HTML = re.compile(r"<\s*(script|style|iframe|object|embed|form)\b|javascript\s*:|on[a-z]+\s*=", re.IGNORECASE)


class TermsDraftIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    doc_type: str = Field(min_length=1, max_length=30)
    audience: str = Field(min_length=1, max_length=20)
    language_code: str = Field(min_length=2, max_length=10)
    title: str = Field(min_length=3, max_length=200)
    summary: str = Field(min_length=10, max_length=1000)
    content: str = Field(min_length=20, max_length=100_000)
    change_note: str = Field(min_length=3, max_length=500)
    requires_accept: bool = True

    @field_validator("doc_type")
    @classmethod
    def _doc_type(cls, v: str) -> str:
        v = v.strip()
        if v not in DOC_TYPES:
            raise ValueError(f"doc_type must be one of: {sorted(DOC_TYPES)}")
        return v

    @field_validator("audience")
    @classmethod
    def _audience(cls, v: str) -> str:
        v = v.strip()
        if v not in AUDIENCES:
            raise ValueError(f"audience must be one of: {sorted(AUDIENCES)}")
        return v

    @field_validator("language_code")
    @classmethod
    def _language(cls, v: str) -> str:
        v = v.strip()
        if v not in LANGUAGES:
            raise ValueError(f"language_code must be one of: {sorted(LANGUAGES)}")
        return v

    @field_validator("title", "summary", "content", "change_note")
    @classmethod
    def _safe_text(cls, v: str) -> str:
        v = v.strip()
        if _ACTIVE_HTML.search(v):
            raise ValueError("content contains disallowed active HTML")
        return v


def _roles(db: Session, user: User) -> set[str]:
    return set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())


def audience_for_user(db: Session, user: User) -> str:
    roles = _roles(db, user)
    if roles & {"admin", "super_admin", "reviewer"}:
        return "admin"
    if user.account_type == "retailer" or "retailer" in roles:
        return "retailer"
    return "user"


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
        "published_at": row.published_at,
        "created_by": str(row.created_by) if row.created_by else None,
        "created_at": row.created_at,
        "updated_by": str(row.updated_by) if row.updated_by else None,
        "updated_at": row.updated_at,
        "published_by": str(row.published_by) if row.published_by else None,
    }


def current_version(
    db: Session,
    *,
    doc_type: str,
    language_code: str,
    audience: str | None = None,
    now: datetime | None = None,
) -> Terms | None:
    now = now or datetime.now(UTC)
    stmt = select(Terms).where(
        Terms.doc_type == doc_type,
        Terms.language_code == language_code,
        Terms.status == "published",
        Terms.effective_at.is_not(None),
        Terms.effective_at <= now,
    )
    if audience is not None:
        stmt = stmt.where(Terms.audience == audience)
    rows = list(db.scalars(stmt.order_by(Terms.effective_at.desc(), Terms.version_no.desc())).all())
    if not rows:
        return None
    # Prefer the user audience when the caller omitted audience (mobile public call).
    if audience is None:
        rows.sort(key=lambda r: (r.audience != "user", -(r.effective_at.timestamp() if r.effective_at else 0), -r.version_no))
    return rows[0]


def _current_rows_for_audience(db: Session, audience: str, now: datetime | None = None) -> list[Terms]:
    now = now or datetime.now(UTC)
    stmt = select(Terms).where(
        Terms.audience == audience,
        Terms.status == "published",
        Terms.effective_at.is_not(None),
        Terms.effective_at <= now,
    )
    rows = list(db.scalars(stmt).all())
    rows.sort(
        key=lambda r: (
            r.doc_type != "terms_of_service",
            r.language_code != "en",
            -(r.effective_at.timestamp() if r.effective_at else 0),
            -r.version_no,
        )
    )
    return rows


def _accepted_ids(db: Session, user_id: uuid.UUID) -> set[uuid.UUID]:
    return set(db.scalars(select(TermsAcceptance.terms_id).where(TermsAcceptance.user_id == user_id)).all())


def required_current_for_user(db: Session, user: User) -> Terms | None:
    audience = audience_for_user(db, user)
    rows = _current_rows_for_audience(db, audience)
    accepted = _accepted_ids(db, user.id)
    for row in rows:
        if row.requires_accept and row.id not in accepted:
            return row
    return None


def user_must_accept_terms(db: Session, user: User) -> bool:
    """Single-query hot-path check used by the auth dependency."""
    return bool(
        db.scalar(
            text(
                """
                SELECT EXISTS (
                  SELECT 1
                    FROM vasoolkaro_customer_terms t
                   WHERE t.audience = CASE
                           WHEN EXISTS (
                             SELECT 1 FROM vasoolkaro_customer_user_roles r
                              WHERE r.user_id = :uid AND r.role IN ('admin', 'super_admin', 'reviewer')
                           ) THEN 'admin'
                           WHEN :account_type = 'retailer' OR EXISTS (
                             SELECT 1 FROM vasoolkaro_customer_user_roles r
                              WHERE r.user_id = :uid AND r.role = 'retailer'
                           ) THEN 'retailer'
                           ELSE 'user'
                         END
                     AND t.status = 'published'
                     AND t.effective_at IS NOT NULL
                     AND t.effective_at <= now()
                     AND t.requires_accept
                     AND NOT EXISTS (
                       SELECT 1 FROM vasoolkaro_customer_terms_acceptances a
                        WHERE a.terms_id = t.id AND a.user_id = :uid
                     )
                )
                """
            ),
            {"uid": user.id, "account_type": user.account_type},
        )
    )


def status_for_user(db: Session, user: User) -> dict[str, Any]:
    audience = audience_for_user(db, user)
    rows = _current_rows_for_audience(db, audience)
    accepted = _accepted_ids(db, user.id)
    required = next((r for r in rows if r.requires_accept and r.id not in accepted), None)
    if required is not None:
        return {"must_accept": True, "terms": terms_out(required)}
    canonical = rows[0] if rows else None
    return {"must_accept": False, "terms": terms_out(canonical) if canonical else None}


def list_terms(db: Session) -> list[Terms]:
    return list(
        db.scalars(
            select(Terms).order_by(Terms.created_at.desc(), Terms.version_no.desc())
        ).all()
    )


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
        updated_by=None,
        updated_at=datetime.now(UTC),
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise Conflict("Terms version conflict; retry the draft creation.") from exc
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


def update_draft(db: Session, actor: User, terms_id: uuid.UUID, body: TermsDraftIn) -> Terms:
    row = db.get(Terms, terms_id)
    if row is None:
        raise NotFound("Terms version not found.")
    if row.status != "draft":
        raise Conflict("Published or archived terms versions are immutable.")
    row.doc_type = body.doc_type
    row.audience = body.audience
    row.language_code = body.language_code
    row.title = body.title
    row.summary = body.summary
    row.content = body.content
    row.change_note = body.change_note
    row.requires_accept = body.requires_accept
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


def publish(db: Session, actor: User, terms_id: uuid.UUID) -> Terms:
    row = db.get(Terms, terms_id)
    if row is None:
        raise NotFound("Terms version not found.")
    if row.status != "draft":
        raise Conflict("Only draft terms versions can be published.")
    now = datetime.now(UTC)
    others = db.scalars(
        select(Terms).where(
            Terms.doc_type == row.doc_type,
            Terms.audience == row.audience,
            Terms.language_code == row.language_code,
            Terms.status == "published",
            Terms.id != row.id,
        )
    ).all()
    for other in others:
        other.status = "archived"
        other.updated_by = actor.id
        other.updated_at = now
    row.status = "published"
    row.published_by = actor.id
    row.published_at = now
    row.effective_at = row.effective_at or now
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
    platform: str,
    ip_address: str | None,
    user_agent: str | None,
) -> TermsAcceptance:
    if platform not in PLATFORMS:
        raise ValidationError("platform must be 'web' or 'mobile'.")
    row = db.get(Terms, terms_id)
    if row is None:
        raise NotFound("Terms version not found.")
    current = current_version(
        db, doc_type=row.doc_type, language_code=row.language_code, audience=row.audience
    )
    if current is None or current.id != row.id or row.status != "published":
        raise Conflict("This terms version is not current.")
    existing = db.scalar(
        select(TermsAcceptance).where(TermsAcceptance.terms_id == row.id, TermsAcceptance.user_id == user.id)
    )
    if existing is not None:
        return existing
    acceptance = TermsAcceptance(
        id=uuid.uuid4(),
        terms_id=row.id,
        user_id=user.id,
        accepted_at=datetime.now(UTC),
        platform=platform,
        ip_address=ip_address,
        user_agent=user_agent,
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
            actor_kind="admin" if audience_for_user(db, user) == "admin" else "user",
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
    platform: str,
    ip_address: str | None,
    user_agent: str | None,
) -> None:
    required = required_current_for_user(db, user)
    if required is None:
        return
    if terms_id is None:
        raise TermsValidationError("terms_id is required for the current terms version.")
    if terms_id != required.id:
        raise Conflict("Terms version changed; fetch the current terms and retry signup.")
    existing = db.scalar(
        select(TermsAcceptance).where(TermsAcceptance.terms_id == required.id, TermsAcceptance.user_id == user.id)
    )
    if existing is not None:
        return
    db.add(
        TermsAcceptance(
            id=uuid.uuid4(),
            terms_id=required.id,
            user_id=user.id,
            accepted_at=datetime.now(UTC),
            platform=platform if platform in PLATFORMS else "mobile",
            ip_address=ip_address,
            user_agent=user_agent,
        )
    )
    db.flush()
