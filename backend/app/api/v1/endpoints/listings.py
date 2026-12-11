from typing import Optional, List
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.orm import Session
from sqlalchemy import desc

from app.core.database import get_db
from app.models.listing import Listing
from app.models.product import Product
from app.models.marketplace import Marketplace
from app.models.sync_log import SyncLog
from app.schemas.listing import (
    ListingPublishRequest,
    ListingUpdate,
    ListingResponse,
    PaginatedListingsResponse
)
from app.services.listing_service import ListingService

router = APIRouter()

@router.get("", response_model=PaginatedListingsResponse)
def list_listings(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    marketplace_id: Optional[int] = Query(None),
    product_id: Optional[int] = Query(None),
    status: Optional[str] = Query(None),
    db: Session = Depends(get_db)
):
    query = db.query(Listing)
    if marketplace_id:
        query = query.filter(Listing.marketplace_id == marketplace_id)
    if product_id:
        query = query.filter(Listing.product_id == product_id)
    if status:
        query = query.filter(Listing.status == status)

    total = query.count()
    skip = (page - 1) * page_size
    listings = query.order_by(desc(Listing.updated_at)).offset(skip).limit(page_size).all()

    items = []
    for l in listings:
        items.append(ListingResponse(
            id=l.id,
            product_id=l.product_id,
            product_sku=l.product.sku if l.product else None,
            product_title=l.product.title if l.product else None,
            marketplace_id=l.marketplace_id,
            marketplace_name=l.marketplace.name if l.marketplace else None,
            external_listing_id=l.external_listing_id,
            status=l.status,
            selling_price=l.selling_price,
            price_mode="MANUAL" if l.price_mode == "MANUAL" else "RULE",
            manual_profit=l.manual_profit,
            store_status=l.store_status,
            store_problem=l.store_problem,
            store_checked_at=l.store_checked_at,
            listed_qty=l.listed_qty,
            handling_days=l.handling_days,
            last_updated_at=l.last_updated_at,
            created_at=l.created_at,
            updated_at=l.updated_at
        ))

    total_pages = (total + page_size - 1) // page_size if total > 0 else 1

    return PaginatedListingsResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages
    )

@router.get("/{listing_id}/real-status")
def get_real_listing_status(listing_id: int, db: Session = Depends(get_db)):
    """
    Checks the listing's ACTUAL state against the live marketplace, instead
    of trusting our own possibly-stale status column. For Walmart items
    created via the async item-match feed, polls the real feed_id (saved at
    publish time) via Walmart's own feed-status endpoint so a PENDING listing
    isn't just a permanent guess — this reports exactly what Walmart says
    happened to it (still processing / succeeded / the real error).
    """
    l = db.query(Listing).filter(Listing.id == listing_id).first()
    if not l:
        raise HTTPException(status_code=404, detail="Listing not found")

    marketplace = l.marketplace
    if not marketplace:
        raise HTTPException(status_code=400, detail="Listing has no associated marketplace")

    service = ListingService(db)
    adapter = service.get_adapter_for_marketplace(marketplace)

    feed_log = (
        db.query(SyncLog)
        .filter(
            SyncLog.product_id == l.product_id,
            SyncLog.field_changed == f"{marketplace.name.lower()}_feed_id",
        )
        .order_by(desc(SyncLog.synced_at))
        .first()
    )

    # The listing feed only says whether the listing request was accepted; once
    # a listing is past PENDING, ask the store whether buyers can see it.
    if feed_log and hasattr(adapter, "get_feed_status") and (l.status == "PENDING" or not hasattr(adapter, "get_store_status")):
        try:
            feed_result = adapter.get_feed_status(feed_log.new_value)
            return {"check_method": "feed_status", "feed_id": feed_log.new_value, "result": feed_result}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not reach {marketplace.name} to check feed status: {exc}")

    if hasattr(adapter, "get_store_status") and l.external_listing_id:
        try:
            store = service.check_listing_store_status(l, adapter)
            return {"check_method": "store_status", "result": store}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Could not reach {marketplace.name} to check listing status: {exc}")

    try:
        live_result = adapter.get_listing(l.external_listing_id)
        return {"check_method": "listing_lookup", "result": live_result}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not reach {marketplace.name} to check listing status: {exc}")


@router.get("/{listing_id}", response_model=ListingResponse)
def get_listing(listing_id: int, db: Session = Depends(get_db)):
    l = db.query(Listing).filter(Listing.id == listing_id).first()
    if not l:
        raise HTTPException(status_code=404, detail="Listing not found")
    return ListingResponse(
        id=l.id,
        product_id=l.product_id,
        product_sku=l.product.sku if l.product else None,
        product_title=l.product.title if l.product else None,
        marketplace_id=l.marketplace_id,
        marketplace_name=l.marketplace.name if l.marketplace else None,
        external_listing_id=l.external_listing_id,
        status=l.status,
        selling_price=l.selling_price,
        price_mode="MANUAL" if l.price_mode == "MANUAL" else "RULE",
        manual_profit=l.manual_profit,
        store_status=l.store_status,
        store_problem=l.store_problem,
        store_checked_at=l.store_checked_at,
        listed_qty=l.listed_qty,
        handling_days=l.handling_days,
        last_updated_at=l.last_updated_at,
        created_at=l.created_at,
        updated_at=l.updated_at
    )

@router.post("/publish", response_model=ListingResponse, status_code=status.HTTP_201_CREATED)
def publish_listing(payload: ListingPublishRequest, db: Session = Depends(get_db)):
    service = ListingService(db)
    try:
        listing = service.publish_product_to_marketplace(
            product_id=payload.product_id,
            marketplace_id=payload.marketplace_id,
            custom_price=payload.custom_price,
            custom_qty=payload.custom_qty,
            custom_title=payload.custom_title,
            custom_description=payload.custom_description,
            custom_image_url=payload.custom_image_url,
            custom_weight_lbs=payload.custom_weight_lbs,
            allow_unknown_freight=payload.allow_unknown_freight,
        )
        return ListingResponse(
            id=listing.id,
            product_id=listing.product_id,
            product_sku=listing.product.sku if listing.product else None,
            product_title=listing.product.title if listing.product else None,
            marketplace_id=listing.marketplace_id,
            marketplace_name=listing.marketplace.name if listing.marketplace else None,
            external_listing_id=listing.external_listing_id,
            status=listing.status,
            selling_price=listing.selling_price,
            price_mode="MANUAL" if listing.price_mode == "MANUAL" else "RULE",
            manual_profit=listing.manual_profit,
            store_status=listing.store_status,
            store_problem=listing.store_problem,
            store_checked_at=listing.store_checked_at,
            listed_qty=listing.listed_qty,
            handling_days=listing.handling_days,
            last_updated_at=listing.last_updated_at,
            created_at=listing.created_at,
            updated_at=listing.updated_at
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.put("/{listing_id}", response_model=ListingResponse)
def update_listing(listing_id: int, payload: ListingUpdate, db: Session = Depends(get_db)):
    service = ListingService(db)
    listing = db.query(Listing).filter(Listing.id == listing_id).first()
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")

    try:
        if payload.selling_price is not None:
            # A typed price: kept at the same profit from now on (never a loss).
            service.set_manual_price(listing_id, payload.selling_price)
        updated = service.update_listing_on_marketplace(
            listing_id=listing_id,
            new_qty=payload.listed_qty,
            new_status=payload.status
        )
        return ListingResponse(
            id=updated.id,
            product_id=updated.product_id,
            product_sku=updated.product.sku if updated.product else None,
            product_title=updated.product.title if updated.product else None,
            marketplace_id=updated.marketplace_id,
            marketplace_name=updated.marketplace.name if updated.marketplace else None,
            external_listing_id=updated.external_listing_id,
            status=updated.status,
            selling_price=updated.selling_price,
            price_mode="MANUAL" if updated.price_mode == "MANUAL" else "RULE",
            manual_profit=updated.manual_profit,
            store_status=updated.store_status,
            store_problem=updated.store_problem,
            store_checked_at=updated.store_checked_at,
            listed_qty=updated.listed_qty,
            handling_days=updated.handling_days,
            last_updated_at=updated.last_updated_at,
            created_at=updated.created_at,
            updated_at=updated.updated_at
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/{listing_id}/reactivate", response_model=ListingResponse)
def reactivate_listing(listing_id: int, db: Session = Depends(get_db)):
    service = ListingService(db)
    try:
        reactivated = service.reactivate_listing_on_marketplace(listing_id)
        return ListingResponse(
            id=reactivated.id,
            product_id=reactivated.product_id,
            product_sku=reactivated.product.sku if reactivated.product else None,
            product_title=reactivated.product.title if reactivated.product else None,
            marketplace_id=reactivated.marketplace_id,
            marketplace_name=reactivated.marketplace.name if reactivated.marketplace else None,
            external_listing_id=reactivated.external_listing_id,
            status=reactivated.status,
            selling_price=reactivated.selling_price,
            price_mode="MANUAL" if reactivated.price_mode == "MANUAL" else "RULE",
            manual_profit=reactivated.manual_profit,
            store_status=reactivated.store_status,
            store_problem=reactivated.store_problem,
            store_checked_at=reactivated.store_checked_at,
            listed_qty=reactivated.listed_qty,
            handling_days=reactivated.handling_days,
            last_updated_at=reactivated.last_updated_at,
            created_at=reactivated.created_at,
            updated_at=reactivated.updated_at
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.post("/{listing_id}/sync", response_model=ListingResponse)
def sync_listing(listing_id: int, db: Session = Depends(get_db)):
    service = ListingService(db)
    listing = db.query(Listing).filter(Listing.id == listing_id).first()
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")

    try:
        if listing.status in ["WITHDRAWN", "PAUSED"]:
            updated = service.reactivate_listing_on_marketplace(listing.id)
        else:
            updated = service.update_listing_on_marketplace(
                listing_id=listing.id,
                new_price=listing.selling_price,
                new_qty=listing.listed_qty
            )
        return ListingResponse(
            id=updated.id,
            product_id=updated.product_id,
            product_sku=updated.product.sku if updated.product else None,
            product_title=updated.product.title if updated.product else None,
            marketplace_id=updated.marketplace_id,
            marketplace_name=updated.marketplace.name if updated.marketplace else None,
            external_listing_id=updated.external_listing_id,
            status=updated.status,
            selling_price=updated.selling_price,
            price_mode="MANUAL" if updated.price_mode == "MANUAL" else "RULE",
            manual_profit=updated.manual_profit,
            store_status=updated.store_status,
            store_problem=updated.store_problem,
            store_checked_at=updated.store_checked_at,
            listed_qty=updated.listed_qty,
            handling_days=updated.handling_days,
            last_updated_at=updated.last_updated_at,
            created_at=updated.created_at,
            updated_at=updated.updated_at
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

@router.post("/{listing_id}/withdraw", response_model=ListingResponse)
def withdraw_listing(listing_id: int, db: Session = Depends(get_db)):
    service = ListingService(db)
    try:
        withdrawn = service.withdraw_listing_from_marketplace(listing_id)
        return ListingResponse(
            id=withdrawn.id,
            product_id=withdrawn.product_id,
            product_sku=withdrawn.product.sku if withdrawn.product else None,
            product_title=withdrawn.product.title if withdrawn.product else None,
            marketplace_id=withdrawn.marketplace_id,
            marketplace_name=withdrawn.marketplace.name if withdrawn.marketplace else None,
            external_listing_id=withdrawn.external_listing_id,
            status=withdrawn.status,
            selling_price=withdrawn.selling_price,
            price_mode="MANUAL" if withdrawn.price_mode == "MANUAL" else "RULE",
            manual_profit=withdrawn.manual_profit,
            store_status=withdrawn.store_status,
            store_problem=withdrawn.store_problem,
            store_checked_at=withdrawn.store_checked_at,
            listed_qty=withdrawn.listed_qty,
            handling_days=withdrawn.handling_days,
            last_updated_at=withdrawn.last_updated_at,
            created_at=withdrawn.created_at,
            updated_at=withdrawn.updated_at
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

@router.delete("/{listing_id}")
def delete_listing(listing_id: int, db: Session = Depends(get_db)):
    service = ListingService(db)
    listing = db.query(Listing).filter(Listing.id == listing_id).first()
    if not listing:
        raise HTTPException(status_code=404, detail="Listing not found")
    # Not gated to status == "ACTIVE": a marketplace with async item
    # creation (Walmart's MP_ITEM_MATCH feed) can go genuinely live
    # within seconds while our local status still says PENDING, since
    # that only gets caught up by reconciliation every 10 minutes.
    # retire_or_withdraw_listing always attempts cleanup whenever we have
    # a real external_listing_id — it's a harmless no-op if the item was
    # never actually created (real incident: product 00TF99, 2026-10-07).
    retirement_note = service.retire_or_withdraw_listing(listing)
    db.delete(listing)
    db.commit()
    return {
        "success": True,
        "message": "Listing removed from store successfully",
        "marketplace_cleanup": retirement_note,
    }


@router.post("/reconcile-store/{marketplace_id}")
def reconcile_store_listings(marketplace_id: int, db: Session = Depends(get_db)):
    """
    Fetches all live products directly from the connected store (e.g. Shopify),
    reconciles their statuses, external IDs, and prices, and populates or updates
    the local Listings table.
    """
    marketplace = db.query(Marketplace).filter(Marketplace.id == marketplace_id).first()
    if not marketplace:
        raise HTTPException(status_code=404, detail="Marketplace not found")

    service = ListingService(db)
    adapter = service.get_adapter_for_marketplace(marketplace)

    try:
        synced_count = service.reconcile_marketplace_listings(marketplace, adapter)
    except Exception as err:
        raise HTTPException(status_code=500, detail=f"Failed to reconcile store listings: {err}")

    if synced_count == 0 and "shopify" not in marketplace.adapter_class.lower() and "shopify" not in marketplace.name.lower():
        return {"success": True, "synced_count": 0, "message": f"Reconciliation not required for {marketplace.name}"}

    return {"success": True, "synced_count": synced_count, "message": f"Successfully synced {synced_count} listings from {marketplace.name}"}



@router.post("/{listing_id}/use-rule-price")
def use_rule_price(listing_id: int, db: Session = Depends(get_db)):
    """Stop using a typed price: the listing follows the pricing rules again."""
    try:
        listing = ListingService(db).use_rule_price(listing_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"success": True, "selling_price": float(listing.selling_price), "price_mode": "RULE"}
