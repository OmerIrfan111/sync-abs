"""Handling time, D&H freight settings and the product-mismatch review."""
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import require_role
from app.core.database import get_db
from app.models.listing import Listing
from app.models.marketplace import Marketplace
from app.models.product import Product
from app.models.supplier_product import SupplierProduct
from app.services import freight_service, match_review_service
from app.services.app_settings_service import get_freight_config, set_freight_config
from app.services.listing_service import ListingService
from app.services.order_checks import explain_error

router = APIRouter()
admin_only = [Depends(require_role("admin"))]


@router.get("/products/{product_id}/publish-warnings")
def publish_warnings(product_id: int, marketplace_id: Optional[int] = None, db: Session = Depends(get_db)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="That product no longer exists.")
    result = freight_service.publish_warnings(db, product)
    if marketplace_id:
        from app.models.marketplace import Marketplace
        from app.services.pricing_service import PricingService
        store = db.query(Marketplace).filter(Marketplace.id == marketplace_id).first()
        if store and PricingService(db).marketplace_fee(store.id) is None:
            result["warnings"].append(
                f"{store.name}'s fee is not set, so the price only covers your cost and shipping, not what "
                f"{store.name} keeps from each sale. Set it under Store Fees on the Pricing & Stock Rules page."
            )
    return result


# ── Handling time ──

class HandlingUpdate(BaseModel):
    handling_days: int = Field(..., ge=0, le=30)
    policy_id: Optional[str] = None          # eBay shipping policy
    apply_to_existing: bool = False          # Walmart: push to every item in the account


class ListingHandlingUpdate(BaseModel):
    handling_days: int = Field(..., ge=0, le=30)


def _marketplace(db: Session, marketplace_id: int) -> Marketplace:
    marketplace = db.query(Marketplace).filter(Marketplace.id == marketplace_id).first()
    if not marketplace:
        raise HTTPException(status_code=404, detail="Marketplace not found.")
    return marketplace


def _handling_state(db: Session, marketplace: Marketplace) -> dict:
    state = {
        "marketplace_id": marketplace.id,
        "handling_days": marketplace.handling_days,
        "policy_id": marketplace.fulfillment_policy_id,
        "kind": "unsupported",
        "policies": [],
        "note": f"Handling time can't be changed from this app for {marketplace.name} yet.",
        "error": None,
    }
    adapter = ListingService(db).get_adapter_for_marketplace(marketplace)
    if hasattr(adapter, "list_shipping_policies"):
        state["kind"] = "ebay_policy"
        state["note"] = ("eBay keeps handling time on your shipping policy. Changing it here changes it for "
                         "every eBay listing that uses that policy, including ones not made by this app.")
        try:
            state["policies"] = adapter.list_shipping_policies()
        except Exception as exc:
            state["error"] = explain_error(exc, marketplace.name)
    elif hasattr(adapter, "set_handling_days_bulk"):
        state["kind"] = "per_item"
        state["note"] = ("Walmart calls this 'fulfillment lag time'. It allows 0 or 1 day; 2 days or more needs "
                         "Walmart's approval for the category. Changes take a while to show on Walmart.")
    return state


@router.get("/marketplaces/{marketplace_id}/handling")
def get_handling(marketplace_id: int, db: Session = Depends(get_db)):
    return _handling_state(db, _marketplace(db, marketplace_id))


@router.put("/marketplaces/{marketplace_id}/handling", dependencies=admin_only)
def set_handling(marketplace_id: int, payload: HandlingUpdate, db: Session = Depends(get_db)):
    marketplace = _marketplace(db, marketplace_id)
    service = ListingService(db)
    adapter = service.get_adapter_for_marketplace(marketplace)
    message = f"Handling time saved: {payload.handling_days} day(s)."
    try:
        if hasattr(adapter, "set_policy_handling_days"):
            policy_id = payload.policy_id or marketplace.fulfillment_policy_id
            if not policy_id:
                raise ValueError("Choose which eBay shipping policy to change.")
            adapter.set_policy_handling_days(policy_id, payload.handling_days)
            marketplace.fulfillment_policy_id = policy_id
            message = (f"eBay shipping policy updated to {payload.handling_days} day(s) handling. "
                       "New listings from this app will use that policy.")
        elif hasattr(adapter, "set_handling_days_bulk"):
            if payload.apply_to_existing:
                skus = adapter.list_all_skus()
                adapter.set_handling_days_bulk(skus, payload.handling_days)
                message = (f"Sent {payload.handling_days}-day handling time for {len(skus)} item(s) to "
                           f"{marketplace.name}. It processes the change over the next while.")
        else:
            raise ValueError(f"Handling time can't be changed from this app for {marketplace.name} yet.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=explain_error(exc, marketplace.name))
    marketplace.handling_days = payload.handling_days
    db.commit()
    return {"message": message, **_handling_state(db, marketplace)}


@router.put("/listings/{listing_id}/handling")
def set_listing_handling(listing_id: int, payload: ListingHandlingUpdate, db: Session = Depends(get_db)):
    listing = db.query(Listing).filter(Listing.id == listing_id).first()
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found.")
    previous = listing.handling_days
    listing.handling_days = payload.handling_days
    problem = ListingService(db).apply_handling_time(listing)
    if problem:
        listing.handling_days = previous
        db.commit()
        raise HTTPException(status_code=400, detail=problem)
    db.commit()
    return {"message": f"Handling time for this listing set to {payload.handling_days} day(s)."}


# ── D&H freight ──

class FreightSettings(BaseModel):
    per_lb: Optional[Decimal] = Field(default=None, ge=0, le=100)
    minimum: Optional[Decimal] = Field(default=None, ge=0, le=100000)


class ItemShipping(BaseModel):
    amount: Optional[Decimal] = Field(default=None, ge=0, le=100000)


def _freight_state(db: Session) -> dict:
    config = get_freight_config(db)
    flagged = db.query(SupplierProduct).filter(SupplierProduct.free_freight_eligible.is_(False))
    checked = db.query(SupplierProduct).filter(SupplierProduct.freight_checked_at.isnot(None)).count()
    unknown = flagged.filter(SupplierProduct.base_shipping_charge.is_(None))
    return {
        "per_lb": str(config.per_lb) if config.per_lb else None,
        "minimum": str(config.minimum),
        "items_checked": checked,
        "items_with_freight": flagged.count(),
        "items_unknown": unknown.count(),
        "items": [
            {
                "supplier_product_id": sp.id,
                "sku": sp.supplier_sku,
                "title": sp.product.title,
                "weight_lbs": (sp.shipping_info or {}).get("weight_lbs"),
                "amount": str(sp.base_shipping_charge) if sp.base_shipping_charge is not None else None,
                "source": sp.shipping_source,
            }
            for sp in flagged.order_by(SupplierProduct.base_shipping_charge.isnot(None), SupplierProduct.id)
            .limit(100).all()
        ],
    }


@router.get("/freight")
def get_freight(db: Session = Depends(get_db)):
    return _freight_state(db)


@router.put("/freight", dependencies=admin_only)
def set_freight(payload: FreightSettings, db: Session = Depends(get_db)):
    set_freight_config(db, payload.per_lb, payload.minimum)
    for sp in db.query(SupplierProduct).filter(SupplierProduct.free_freight_eligible.is_(False)).all():
        freight_service.apply_to_supplier_product(db, sp)
    db.commit()
    return _freight_state(db)


@router.put("/freight/items/{supplier_product_id}")
def set_item_shipping(supplier_product_id: int, payload: ItemShipping, db: Session = Depends(get_db)):
    sp = db.query(SupplierProduct).filter(SupplierProduct.id == supplier_product_id).first()
    if not sp:
        raise HTTPException(status_code=404, detail="Supplier item not found.")
    if payload.amount is None:
        sp.shipping_source = None
        sp.shipping_status = "valid"
        sp.base_shipping_charge = None if sp.free_freight_eligible is False else sp.supplier.default_shipping_charge
        freight_service.apply_to_supplier_product(db, sp)
    else:
        sp.base_shipping_charge = payload.amount
        sp.shipping_source = freight_service.MANUAL
        sp.shipping_status = "valid"
    db.commit()
    return _freight_state(db)


# ── Product mismatches ──

@router.get("/mismatches")
def get_mismatches(db: Session = Depends(get_db)):
    return {"mismatches": match_review_service.list_conflicts(db)}


@router.post("/mismatches/{supplier_product_id}/same")
def mismatch_is_same(supplier_product_id: int, db: Session = Depends(get_db)):
    try:
        match_review_service.confirm_same(db, supplier_product_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"message": "Marked as the same product. This supplier will be used again."}


@router.post("/mismatches/{supplier_product_id}/split")
def mismatch_is_different(supplier_product_id: int, db: Session = Depends(get_db)):
    try:
        product = match_review_service.split_off(db, supplier_product_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"message": f"Separated into its own catalog product (SKU {product.sku})."}
