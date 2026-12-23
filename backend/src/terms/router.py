"""Terms & Conditions API routes."""

from __future__ import annotations

import ipaddress
import uuid

from fastapi import APIRouter, Body, Depends, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.auth.dependencies import client_ip, csrf_protect, get_current_user
from src.core.db import get_db
from src.core.errors import TermsForbidden
from src.db.models import User, UserRole
from src.terms import service
from src.terms.service import TermsAcceptIn, TermsDraftIn, TermsPatchIn, TermsPublishIn

router = APIRouter(prefix="/terms", tags=["terms"])


def _require_super_admin(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> User:
    roles = set(db.scalars(select(UserRole.role).where(UserRole.user_id == user.id)).all())
    if "super_admin" not in roles:
        raise TermsForbidden()
    return user


_sa = Depends(_require_super_admin)


def _safe_ip(request: Request) -> str | None:
    value = client_ip(request)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


@router.get("/current")
def current_terms(
    doc_type: str = Query(pattern="^(terms|privacy)$"),
    language: str = Query(min_length=2, max_length=20),
    db: Session = Depends(get_db),
):
    row = service.current_version_public(db, doc_type=doc_type, language_code=language)
    return service.terms_out(row)


@router.get("/status")
def terms_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.status_for_user(db, user)


@router.get("")
def list_terms(user: User = _sa, db: Session = Depends(get_db)):
    rows = service.list_terms(db)
    return {"items": [service.terms_out(row) for row in rows], "total": len(rows)}


@router.post("", status_code=201, dependencies=[Depends(csrf_protect)])
def create_terms(body: TermsDraftIn, user: User = _sa, db: Session = Depends(get_db)):
    row = service.create_draft(db, user, body)
    db.commit()
    return service.terms_out(row)


@router.patch("/{terms_id}", dependencies=[Depends(csrf_protect)])
def update_terms(terms_id: uuid.UUID, body: TermsPatchIn, user: User = _sa, db: Session = Depends(get_db)):
    row = service.update_draft(db, user, terms_id, body)
    db.commit()
    return service.terms_out(row)


@router.post("/{terms_id}/publish", dependencies=[Depends(csrf_protect)])
def publish_terms(
    terms_id: uuid.UUID,
    body: TermsPublishIn | None = Body(default=None),
    user: User = _sa,
    db: Session = Depends(get_db),
):
    row = service.publish(db, user, terms_id, body.effective_at if body is not None else None)
    db.commit()
    return service.terms_out(row)


@router.post("/{terms_id}/accept", dependencies=[Depends(csrf_protect)])
def accept_terms(
    terms_id: uuid.UUID,
    request: Request,
    body: TermsAcceptIn | None = Body(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    service.accept_terms(
        db,
        user,
        terms_id,
        platform=body.platform if body is not None else None,
        ip_address=_safe_ip(request),
        user_agent=(
            body.user_agent
            if body is not None and body.user_agent
            else (request.headers.get("user-agent") or "")
        )[:300]
        or None,
    )
    db.commit()
    return {"accepted": True}
