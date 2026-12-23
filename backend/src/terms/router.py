"""Terms & Conditions API routes."""

from __future__ import annotations

import ipaddress
import uuid

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.orm import Session

from src.auth.dependencies import client_ip, csrf_protect, get_current_user, require_roles
from src.common.envelope import ok
from src.core.db import get_db
from src.core.errors import TermsValidationError
from src.db.models import User
from src.terms import service
from src.terms.service import TermsDraftIn

router = APIRouter(prefix="/terms", tags=["terms"])

_sa = Depends(require_roles("super_admin"))


def _platform(request: Request, default: str) -> str:
    header = (request.headers.get("x-platform") or "").strip().lower()
    if header:
        if header not in service.PLATFORMS:
            raise TermsValidationError("platform must be 'web' or 'mobile'.")
        return header
    agent = (request.headers.get("user-agent") or "").lower()
    if any(token in agent for token in ("expo", "okhttp", "react-native", "mobile")):
        return "mobile"
    return default


def _safe_ip(request: Request) -> str | None:
    value = client_ip(request)
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


@router.get("/current")
def current_terms(
    doc_type: str = Query(pattern="^(terms_of_service|privacy_policy)$"),
    language: str = Query(pattern="^(en|hi)$"),
    audience: str | None = Query(default=None, pattern="^(admin|user|retailer)$"),
    db: Session = Depends(get_db),
):
    row = service.current_version(db, doc_type=doc_type, language_code=language, audience=audience)
    return ok(service.terms_out(row) if row else None, message="Current terms fetched successfully")


@router.get("/status")
def terms_status(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return ok(service.status_for_user(db, user), message="Terms status fetched successfully")


@router.get("")
def list_terms(user: User = _sa, db: Session = Depends(get_db)):
    rows = service.list_terms(db)
    items = [service.terms_out(row) for row in rows]
    return ok({"items": items, "total": len(items)}, message="Terms versions fetched successfully")


@router.post("", status_code=201, dependencies=[Depends(csrf_protect)])
def create_terms(body: TermsDraftIn, user: User = _sa, db: Session = Depends(get_db)):
    row = service.create_draft(db, user, body)
    db.commit()
    return ok(service.terms_out(row), message="Terms draft created successfully")


@router.patch("/{terms_id}", dependencies=[Depends(csrf_protect)])
def update_terms(terms_id: uuid.UUID, body: TermsDraftIn, user: User = _sa, db: Session = Depends(get_db)):
    row = service.update_draft(db, user, terms_id, body)
    db.commit()
    return ok(service.terms_out(row), message="Terms draft updated successfully")


@router.post("/{terms_id}/publish", dependencies=[Depends(csrf_protect)])
def publish_terms(terms_id: uuid.UUID, user: User = _sa, db: Session = Depends(get_db)):
    row = service.publish(db, user, terms_id)
    db.commit()
    return ok(service.terms_out(row), message="Terms version published successfully")


@router.post("/{terms_id}/accept", dependencies=[Depends(csrf_protect)])
def accept_terms(
    terms_id: uuid.UUID,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    platform = _platform(request, "web")
    service.accept_terms(
        db,
        user,
        terms_id,
        platform=platform,
        ip_address=_safe_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:500] or None,
    )
    db.commit()
    return ok({"accepted": True}, message="Terms accepted successfully")
