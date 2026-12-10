import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import desc, func

from app.api.deps import require_role
from app.core.config import settings
from app.core.database import get_db
from app.services.app_settings_service import get_auto_order_config, set_auto_order_config
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.purchase_order import PurchaseOrder
from app.models.order_event import OrderEvent
from app.models.marketplace import Marketplace
from app.services.order_service import OrderService, SupplierCancelBlockedError
from app.schemas.order import (
    OrderResponse,
    OrderDetailResponse,
    OrderItemResponse,
    PurchaseOrderResponse,
    OrderEventResponse,
    OrderStatsResponse,
    TrackingUpdate,
    PurchaseOrderSubmit,
    AddressUpdate,
    ItemLink,
)
from app.api.deps import get_current_user
from app.services.order_checks import check_order, explain_error

logger = logging.getLogger(__name__)
router = APIRouter()


def _source(order: Order) -> dict:
    """Whether the order was sold from listings made in this app."""
    items = order.items or []
    ours = sum(1 for i in items if i.listing_id)
    if items and ours == len(items):
        source = "OUR_LISTINGS"
    elif ours:
        source = "PARTLY"
    else:
        source = "NOT_LISTED"
    return {"source": source, "items_from_listings": ours}


def _order_to_response(order: Order) -> OrderResponse:
    """Converts an Order model to an OrderResponse schema."""
    return OrderResponse(
        id=order.id,
        marketplace_id=order.marketplace_id,
        marketplace_name=order.marketplace.name if order.marketplace else None,
        marketplace_order_id=order.marketplace_order_id,
        buyer_username=order.buyer_username,
        buyer_name=order.buyer_name,
        shipping_address=order.shipping_address or {},
        order_total=order.order_total,
        marketplace_fees=order.marketplace_fees,
        currency=order.currency,
        status=order.status,
        ordered_at=order.ordered_at,
        shipped_at=order.shipped_at,
        delivered_at=order.delivered_at,
        notes=order.notes,
        auto_order_status=order.auto_order_status,
        auto_order_note=order.auto_order_note,
        marketplace_state=order.marketplace_state,
        ship_by=order.ship_by,
        tax_total=order.tax_total,
        items_count=len(order.items) if order.items else 0,
        **_source(order),
        created_at=order.created_at,
    )


def _order_to_detail(order: Order, db: Session) -> OrderDetailResponse:
    """Converts an Order model to a full detail response including items, POs, events."""
    items = []
    for item in (order.items or []):
        items.append(OrderItemResponse(
            id=item.id,
            order_id=item.order_id,
            product_id=item.product_id,
            listing_id=item.listing_id,
            marketplace_item_id=item.marketplace_item_id,
            sku=item.sku,
            title=item.title,
            quantity=item.quantity,
            unit_price=item.unit_price,
            supplier_cost=item.supplier_cost,
            shipping_cost=item.shipping_cost,
            supplier_id=item.supplier_id,
            supplier_name=item.supplier.name if item.supplier else None,
            status=item.status,
            routing_note=item.routing_note,
            product_sku=item.product.sku if item.product else None,
            listing_status=item.listing.status if item.listing else None,
            listing_price=item.listing.selling_price if item.listing else None,
            listing_price_mode=("MANUAL" if item.listing.price_mode == "MANUAL" else "RULE") if item.listing else None,
        ))

    pos = []
    for po in (order.purchase_orders or []):
        pos.append(PurchaseOrderResponse(
            id=po.id,
            order_id=po.order_id,
            supplier_id=po.supplier_id,
            supplier_name=po.supplier.name if po.supplier else None,
            po_number=po.po_number,
            supplier_order_id=po.supplier_order_id,
            status=po.status,
            total_cost=po.total_cost,
            tracking_number=po.tracking_number,
            carrier=po.carrier,
            submitted_at=po.submitted_at,
            shipped_at=po.shipped_at,
            created_at=po.created_at,
            actual_freight=po.actual_freight,
            actual_tax=po.actual_tax,
        ))

    events = []
    for ev in (order.events or []):
        events.append(OrderEventResponse(
            id=ev.id,
            order_id=ev.order_id,
            event_type=ev.event_type,
            details=ev.details or {},
            created_at=ev.created_at,
        ))

    base = _order_to_response(order)
    return OrderDetailResponse(
        **base.model_dump(),
        items=items,
        purchase_orders=pos,
        events=events,
        details=order.details,
        issues=check_order(db, order) if order.status in ("PENDING_ROUTING", "ROUTED", "PO_SUBMITTED") else [],
    )


# ──────────────────────────────────────────────
# GET /orders  —  List all orders
# ──────────────────────────────────────────────

# ──────────────────────────────────────────────
# Automatic ordering: status + on/off switch (defined before /{order_id})
# ──────────────────────────────────────────────

class AutoOrderSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    max_order_value: Optional[Decimal] = Field(default=None, gt=0, le=1000000)
    min_profit: Optional[Decimal] = Field(default=None, ge=0, le=1000000)


def _auto_order_state(db: Session) -> dict:
    config = get_auto_order_config(db)
    counts = dict(
        db.query(Order.auto_order_status, func.count(Order.id))
        .filter(Order.auto_order_status.isnot(None))
        .group_by(Order.auto_order_status)
        .all()
    )
    return {
        "enabled": config.enabled,
        "max_order_value": str(config.max_order_value),
        "min_profit": str(config.min_profit),
        # While DRY_RUN is on, "placing" an order only simulates it.
        "simulated_orders_only": bool(settings.DRY_RUN),
        "counts": {k: int(counts.get(k, 0)) for k in ("COMPLETED", "HELD", "MANUAL_NEEDED", "FAILED", "PROCESSING")},
    }


@router.get("/auto-order")
def get_auto_order_state(db: Session = Depends(get_db)):
    return _auto_order_state(db)


@router.put("/auto-order", dependencies=[Depends(require_role("admin"))])
def update_auto_order_settings(payload: AutoOrderSettingsUpdate, db: Session = Depends(get_db)):
    set_auto_order_config(db, payload.enabled, payload.max_order_value, payload.min_profit)
    if payload.enabled is not None:
        logger.warning(f"Automatic ordering turned {'ON' if payload.enabled else 'OFF'} by an admin")
    return _auto_order_state(db)


@router.get("")
def list_orders(
    status: Optional[str] = Query(None, description="Filter by status"),
    marketplace_id: Optional[int] = Query(None, description="Filter by marketplace"),
    date_from: Optional[date] = Query(None, description="Only orders placed on or after this day"),
    date_to: Optional[date] = Query(None, description="Only orders placed on or before this day"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    source: Optional[str] = Query(None, pattern="^(ours|other)$",
                                  description="ours = sold from listings made in this app; other = needs linking"),
    db: Session = Depends(get_db),
):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=400, detail="The 'from' date is after the 'to' date. Please swap them.")

    query = db.query(Order).options(
        joinedload(Order.marketplace),
        joinedload(Order.items),
    )

    # The day an order was placed on the marketplace; falls back to when we
    # first saw it if the marketplace did not give a time.
    placed_at = func.coalesce(Order.ordered_at, Order.created_at)
    if date_from:
        query = query.filter(placed_at >= datetime.combine(date_from, time.min))
    if date_to:
        query = query.filter(placed_at < datetime.combine(date_to + timedelta(days=1), time.min))

    if status:
        query = query.filter(Order.status == status.upper())
    if marketplace_id:
        query = query.filter(Order.marketplace_id == marketplace_id)

    if source:
        has_listed = db.query(OrderItem.order_id).filter(OrderItem.listing_id.isnot(None))
        has_unlisted = db.query(OrderItem.order_id).filter(OrderItem.listing_id.is_(None))
        if source == "ours":  # every item was sold from a listing made in this app
            query = query.filter(Order.id.in_(has_listed), ~Order.id.in_(has_unlisted))
        else:  # at least one item was not listed through this app
            query = query.filter(Order.id.in_(has_unlisted))

    total = query.count()
    orders = query.order_by(desc(Order.created_at)).offset(
        (page - 1) * page_size
    ).limit(page_size).all()

    return {
        "orders": [_order_to_response(o) for o in orders],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ──────────────────────────────────────────────
# GET /orders/stats  —  Order statistics
# ──────────────────────────────────────────────

@router.get("/stats")
def order_stats(db: Session = Depends(get_db)):
    service = OrderService(db)
    stats = service.get_stats()
    return OrderStatsResponse(**stats)


# ──────────────────────────────────────────────
# GET /orders/{id}  —  Order detail
# ──────────────────────────────────────────────

@router.get("/{order_id}")
def get_order(order_id: int, db: Session = Depends(get_db)):
    order = db.query(Order).options(
        joinedload(Order.marketplace),
        joinedload(Order.items).joinedload(OrderItem.supplier),
        joinedload(Order.purchase_orders).joinedload(PurchaseOrder.supplier),
        joinedload(Order.events),
    ).filter(Order.id == order_id).first()

    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    return _order_to_detail(order, db)


# ──────────────────────────────────────────────
# POST /orders/sync  —  Trigger manual order ingestion
# ──────────────────────────────────────────────

@router.post("/sync")
def sync_orders(db: Session = Depends(get_db)):
    """Manually trigger order ingestion from all active marketplaces."""
    service = OrderService(db)
    marketplaces = db.query(Marketplace).filter(Marketplace.is_active == True).all()

    total_ingested = 0
    results = []
    for mp in marketplaces:
        try:
            new_orders = service.ingest_marketplace_orders(mp.id)
            total_ingested += len(new_orders)
            results.append({
                "marketplace": mp.name,
                "new_orders": len(new_orders),
                "status": "success"
            })
        except Exception as exc:
            results.append({
                "marketplace": mp.name,
                "new_orders": 0,
                "status": f"error: {str(exc)}"
            })

    failed = [r for r in results if r["status"] != "success"]
    message = f"{total_ingested} new order(s) downloaded."
    if failed:
        message += " Problems: " + " ".join(r["status"].removeprefix("error: ") for r in failed)
    return {
        "total_new_orders": total_ingested,
        "marketplaces": results,
        "failed": len(failed),
        "message": message,
    }


# ──────────────────────────────────────────────
# POST /orders/{id}/route  —  Route order to suppliers
# ──────────────────────────────────────────────

@router.post("/{order_id}/route")
def route_order(order_id: int, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        order = service.route_order(order_id)
        routed = sum(1 for item in order.items if item.status == "ROUTED")
        unroutable = [item for item in order.items if item.status == "UNROUTABLE"]

        if routed and not unroutable:
            message = f"Order #{order_id}: all {routed} item(s) routed to a supplier."
        elif routed and unroutable:
            message = f"Order #{order_id}: {routed} item(s) routed, {len(unroutable)} could not be routed — see item details."
        else:
            reasons = "; ".join(sorted({item.routing_note for item in unroutable if item.routing_note}))
            message = f"Order #{order_id}: nothing could be routed. {reasons}"

        return {
            "success": True,
            "status": order.status,
            "routed_count": routed,
            "unroutable_count": len(unroutable),
            "message": message,
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# POST /orders/{id}/create-po  —  Create purchase orders
# ──────────────────────────────────────────────

@router.post("/{order_id}/create-po")
def create_purchase_order(order_id: int, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        pos = service.create_purchase_orders(order_id)
        return {
            "success": True,
            "purchase_orders": [
                {"po_number": po.po_number, "supplier_id": po.supplier_id, "total_cost": str(po.total_cost)}
                for po in pos
            ],
            "message": f"Created {len(pos)} purchase order(s) for Order #{order_id}",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# PUT /purchase-orders/{id}/submit  —  Record real supplier order confirmation
# ──────────────────────────────────────────────

@router.put("/purchase-orders/{po_id}/submit")
def submit_purchase_order(po_id: int, payload: PurchaseOrderSubmit, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        po = service.submit_purchase_order(po_id, payload.supplier_order_id)
        return {
            "success": True,
            "status": po.status,
            "supplier_order_id": po.supplier_order_id,
            "message": f"PO {po.po_number} marked as submitted to supplier",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# POST /purchase-orders/{id}/submit-live  —  Actually place the order with the real supplier
# ──────────────────────────────────────────────

@router.post("/purchase-orders/{po_id}/submit-live")
def submit_purchase_order_live(po_id: int, db: Session = Depends(get_db)):
    """
    Places this DRAFT purchase order with the real supplier via their order
    API (currently D&H only). This spends real money — the button click that
    calls this endpoint IS the human confirmation; there is no second
    "are you sure" beyond the one already required client-side.
    """
    service = OrderService(db)
    try:
        po = service.submit_purchase_order_live(po_id)
        return {
            "success": True,
            "status": po.status,
            "supplier_order_id": po.supplier_order_id,
            "message": f"PO {po.po_number} submitted to the real supplier. Confirmation: {po.supplier_order_id}",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        logger.exception(f"Submitting purchase order {po_id} failed")
        raise HTTPException(status_code=502, detail=explain_error(e, "The supplier", ordering=True))


# ──────────────────────────────────────────────
# PUT /orders/{id}/tracking  —  Update tracking
# ──────────────────────────────────────────────

@router.put("/{order_id}/tracking")
def update_tracking(order_id: int, payload: TrackingUpdate, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        order = service.update_tracking(order_id, payload.tracking_number, payload.carrier)
        return {
            "success": True,
            "status": order.status,
            "tracking_number": payload.tracking_number,
            "warning": getattr(order, "push_error", None),
            "message": getattr(order, "push_error", None)
            or f"Tracking updated and pushed to marketplace for Order #{order_id}",
        }
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# PUT /orders/{id}/deliver  —  Mark delivered
# ──────────────────────────────────────────────

@router.put("/{order_id}/deliver")
def deliver_order(order_id: int, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        order = service.mark_delivered(order_id)
        return {"success": True, "status": order.status, "message": f"Order #{order_id} marked delivered"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# PUT /orders/{id}/complete  —  Mark completed
# ──────────────────────────────────────────────

@router.put("/{order_id}/complete")
def complete_order(order_id: int, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        order = service.complete_order(order_id)
        return {"success": True, "status": order.status, "message": f"Order #{order_id} marked completed"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# PUT /orders/{id}/cancel  —  Cancel order
# ──────────────────────────────────────────────

@router.put("/{order_id}/cancel")
def cancel_order(order_id: int, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        order = service.cancel_order(order_id)
        return {"success": True, "status": order.status, "message": f"Order #{order_id} cancelled"}
    except SupplierCancelBlockedError as e:
        # 409: the request was understood, but cancellation genuinely did not
        # happen — the order moved to CANCEL_FAILED instead. Never a plain
        # success here; the frontend must surface this distinctly.
        raise HTTPException(status_code=409, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# PUT /orders/{id}/reopen  —  Undo a cancellation
# ──────────────────────────────────────────────

@router.put("/{order_id}/reopen")
def reopen_order(order_id: int, db: Session = Depends(get_db)):
    service = OrderService(db)
    try:
        order = service.reopen_order(order_id)
        return {"success": True, "status": order.status, "message": f"Order #{order_id} reopened"}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


# ──────────────────────────────────────────────
# Fixing incomplete orders
# ──────────────────────────────────────────────

@router.put("/{order_id}/address")
def update_address(order_id: int, payload: AddressUpdate, db: Session = Depends(get_db),
                   user=Depends(get_current_user)):
    try:
        order = OrderService(db).update_shipping_address(order_id, payload.model_dump(), actor=user.email)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return _order_to_detail(order, db)


@router.put("/{order_id}/items/{item_id}/product")
def link_item_product(order_id: int, item_id: int, payload: ItemLink, db: Session = Depends(get_db)):
    try:
        order = OrderService(db).link_item_to_product(order_id, item_id, payload.sku)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    db.refresh(order)
    return _order_to_detail(order, db)
