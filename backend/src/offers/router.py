from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from src.auth.dependencies import csrf_protect, get_current_user, require_roles
from src.core.db import get_db
from src.db.models import User
from src.offers import service
from src.offers.service import OfferCreateIn, OfferCrudUpdateIn, OfferUpdateIn

router = APIRouter(tags=["offers"])
retailer_router = APIRouter(prefix="/retailer", tags=["retailer"])


@router.get("/offers")
def list_offers(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    limit: int | None = Query(default=None, ge=1, le=100),
    category: str | None = None,
    q: str | None = None,
    search: str | None = Query(default=None, max_length=200),
    status: str | None = Query(default=None, pattern="^(active|paused|ended)$"),
    sort: str = Query(default="ending_soon", pattern="^(ending_soon|cashback|newest)$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    roles = service._user_roles(db, user)
    effective_limit = limit or page_size
    if roles & {"retailer", "admin", "super_admin"}:
        return service.list_offers_crud(
            db, user, page=page, limit=effective_limit, search=search or q, status=status
        )
    catalog_q = q or search
    return service.list_public_offers(
        db, page=page, page_size=effective_limit, category=category, q=catalog_q, sort=sort
    )


@router.get("/offers/activations")
def list_offer_activations(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.list_offer_activations(db, user, page=page, page_size=page_size)


@router.get("/offers/{offer_id}")
def get_offer(
    offer_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    roles = service._user_roles(db, user)
    if roles & {"retailer", "admin", "super_admin"}:
        return service.get_offer_crud(db, user, offer_id)
    offer = service.get_public_offer(db, offer_id, user)
    return service.OfferOut.model_validate(offer)


@router.post("/offers", status_code=201, dependencies=[Depends(csrf_protect)])
def create_offer_crud(
    body: OfferCreateIn,
    user: User = Depends(require_roles("retailer", "admin", "super_admin")),
    db: Session = Depends(get_db),
):
    result = service.create_offer_crud(db, user, body)
    db.commit()
    return result


@router.patch("/offers/{offer_id}", dependencies=[Depends(csrf_protect)])
def update_offer_crud(
    offer_id: uuid.UUID,
    body: OfferCrudUpdateIn,
    user: User = Depends(require_roles("retailer", "admin", "super_admin")),
    db: Session = Depends(get_db),
):
    result = service.update_offer_crud(db, user, offer_id, body)
    db.commit()
    return result


@router.delete("/offers/{offer_id}", status_code=204, dependencies=[Depends(csrf_protect)])
def delete_offer_crud(
    offer_id: uuid.UUID,
    user: User = Depends(require_roles("retailer", "admin", "super_admin")),
    db: Session = Depends(get_db),
):
    service.delete_offer_crud(db, user, offer_id)
    db.commit()
    return Response(status_code=204)


@router.post("/offers/{offer_id}/activate", status_code=200, dependencies=[Depends(csrf_protect)])
def activate_offer(
    offer_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    activation = service.activate_offer(db, user, offer_id)
    db.commit()
    return service.OfferActivationOut.model_validate(activation)


@retailer_router.post("/offers", status_code=201)
def create_offer(
    body: OfferCreateIn,
    user: User = Depends(require_roles("admin", "super_admin", "retailer")),
    db: Session = Depends(get_db),
):
    offer = service.create_offer(db, user, body)
    db.commit()
    return service.RetailerOfferOut.model_validate(offer)


@retailer_router.get("/offers", response_model=None)
def list_my_offers(
    user: User = Depends(require_roles("admin", "super_admin", "retailer")),
    db: Session = Depends(get_db),
):
    return {"items": service.list_retailer_offers(db, user)}


@retailer_router.patch("/offers/{offer_id}")
def update_offer(
    offer_id: uuid.UUID,
    body: OfferUpdateIn,
    user: User = Depends(require_roles("admin", "super_admin", "retailer")),
    db: Session = Depends(get_db),
):
    offer = service.update_offer(db, user, offer_id, body)
    db.commit()
    return service.RetailerOfferOut.model_validate(offer)


@retailer_router.get("/offers/stats")
def offer_stats(
    user: User = Depends(require_roles("admin", "super_admin", "retailer")),
    db: Session = Depends(get_db),
):
    return {"items": service.retailer_claim_stats(db, user)}
