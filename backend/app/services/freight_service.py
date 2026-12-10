"""
Freight for distributors that charge it on some items (D&H).

D&H says per item whether it is free-freight eligible but has no price quote
before ordering. So the charge comes, in this order, from: an amount staff typed
for the item, the amount D&H last actually billed for it, or the per-pound rate
staff configured. With none of those the freight is UNKNOWN: it is never guessed.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from app.models.shipping_history import ProductShippingHistory
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.services.app_settings_service import get_freight_config

logger = logging.getLogger(__name__)

RECHECK_DAYS = 14
MANUAL = "manual"
BILLED = "billed"


@dataclass
class Freight:
    amount: Optional[Decimal]  # per unit; None = unknown
    charged: bool              # True when the supplier charges freight on this item
    source: str                # free_eligible, manual, billed, rate, standard, unknown
    note: str


def is_dandh(supplier: Optional[Supplier]) -> bool:
    if not supplier:
        return False
    return "d&h" in (supplier.name or "").lower() or "dandh" in (supplier.adapter_class or "").lower()


def refresh_flag(db: Session, sp: SupplierProduct, adapter=None, force: bool = False) -> None:
    """Asks D&H whether this item ships free. Leaves the old answer on failure."""
    if not is_dandh(sp.supplier):
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    if not force and sp.freight_checked_at and now - sp.freight_checked_at.replace(tzinfo=None) < timedelta(days=RECHECK_DAYS):
        return
    try:
        if adapter is None:
            from app.services.sync_service import SyncService
            adapter = SyncService(db).get_adapter_for_supplier(sp.supplier)
        info = adapter.fetch_item_freight_info(sp.supplier_sku)
    except Exception as exc:
        logger.warning(f"D&H freight check failed for {sp.supplier_sku}: {exc}")
        return
    if info is None:
        return
    sp.free_freight_eligible = info.get("free_freight_eligible")
    if "upp_price" in info:
        sp.upp_price = info.get("upp_price")
    if info.get("weight_lbs"):
        sp.shipping_info = {**(sp.shipping_info or {}), "weight_lbs": info["weight_lbs"]}
    sp.freight_checked_at = now


def freight_for(db: Session, sp: SupplierProduct) -> Freight:
    standard = sp.base_shipping_charge
    if standard is None and sp.supplier:
        standard = sp.supplier.default_shipping_charge

    if sp.shipping_source == MANUAL and sp.base_shipping_charge is not None:
        return Freight(sp.base_shipping_charge, sp.free_freight_eligible is False, MANUAL,
                       "Shipping amount entered by your team.")

    if sp.free_freight_eligible is not False:
        if sp.free_freight_eligible:
            note = "D&H marks this item free-freight eligible (D&H's own terms apply)."
        else:
            note = "Standard shipping charge."
        source = "free_eligible" if sp.free_freight_eligible else "standard"
        return Freight(standard, False, source, note)

    billed = (
        db.query(ProductShippingHistory)
        .filter(ProductShippingHistory.supplier_product_id == sp.id, ProductShippingHistory.source == BILLED)
        .order_by(desc(ProductShippingHistory.created_at), desc(ProductShippingHistory.id))
        .first()
    )
    if billed:
        return Freight(Decimal(str(billed.shipping_charge)), True, BILLED,
                       "Not free freight. Check D&H's website for the charge. "
                       "The figure used here is what D&H last billed.")

    config = get_freight_config(db)
    weight = (sp.shipping_info or {}).get("weight_lbs")
    if config.per_lb and weight:
        amount = (Decimal(str(weight)) * config.per_lb).quantize(Decimal("0.01"))
        amount = max(amount, config.minimum)
        return Freight(amount, True, "rate",
                       f"Not free freight. Check D&H's website for the charge. The figure used here is only "
                       f"an estimate: {weight} lb x ${config.per_lb}/lb (minimum ${config.minimum}).")

    return Freight(None, True, "unknown",
                   "Not free freight. Check D&H's website for the charge, then enter it under "
                   "D&H freight on the Suppliers page.")


def apply_to_supplier_product(db: Session, sp: SupplierProduct) -> Freight:
    """Keeps the stored shipping charge (used by pricing and routing) in step with freight_for()."""
    freight = freight_for(db, sp)
    if sp.free_freight_eligible is False and freight.source != MANUAL:
        sp.shipping_updated_at = datetime.now(timezone.utc)
        if freight.amount is None:
            sp.shipping_status = "shipping_unknown"
            sp.base_shipping_charge = None
            sp.shipping_source = "freight_unknown"
        else:
            sp.shipping_status = "valid"
            sp.base_shipping_charge = freight.amount
            sp.shipping_source = f"freight_{freight.source}"
    return freight


def record_billed(db: Session, sp: SupplierProduct, per_unit: Decimal) -> None:
    db.add(ProductShippingHistory(
        product_id=sp.product_id,
        supplier_id=sp.supplier_id,
        supplier_product_id=sp.id,
        shipping_charge=per_unit,
        source=BILLED,
        destination_zip="",
        created_at=datetime.now(timezone.utc),
    ))
    db.flush()
    apply_to_supplier_product(db, sp)


def check_pending_flags(db: Session, supplier: Supplier, adapter, limit: int = 150) -> int:
    """Background catch-up: checks in-stock D&H items that have never been checked or are stale."""
    if not is_dandh(supplier) or not hasattr(adapter, "fetch_item_freight_info"):
        return 0
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=RECHECK_DAYS)
    rows = (
        db.query(SupplierProduct)
        .filter(
            SupplierProduct.supplier_id == supplier.id,
            SupplierProduct.qty_available > 0,
            or_(SupplierProduct.freight_checked_at.is_(None), SupplierProduct.freight_checked_at < cutoff),
        )
        .order_by(SupplierProduct.freight_checked_at.isnot(None), SupplierProduct.freight_checked_at, SupplierProduct.id)
        .limit(limit)
        .all()
    )
    for sp in rows:
        refresh_flag(db, sp, adapter=adapter, force=True)
        apply_to_supplier_product(db, sp)
    db.commit()
    return len(rows)


HEAVY_LBS = 50  # above this a flat shipping rate is unlikely to cover the real cost


def refresh_offers(db: Session, product) -> None:
    """Brings the free-freight answer up to date for a product someone is looking at."""
    for offer in product.supplier_products:
        if is_dandh(offer.supplier):
            refresh_flag(db, offer)
            apply_to_supplier_product(db, offer)
    db.commit()


def publish_warnings(db: Session, product) -> dict:
    """What to tell someone before this product goes up for sale."""
    from app.services import product_identity
    from app.services.supplier_selection_service import SupplierSelectionService

    refresh_offers(db, product)
    best = SupplierSelectionService(db).select_best_supplier(product)
    warnings = []
    for offer in product.supplier_products:
        in_play = offer.qty_available > 0 and product_identity.is_usable(offer)
        if (in_play or offer is best) and offer.free_freight_eligible is False and offer.shipping_source != MANUAL:
            warnings.append(f"{offer.supplier.name}: not free freight. Check D&H website.")

    weights = [float(o.shipping_info["weight_lbs"]) for o in product.supplier_products
               if (o.shipping_info or {}).get("weight_lbs")]
    heaviest = max(weights, default=0)
    if best and best.qty_available <= 0:
        warnings.append("No supplier has this in stock right now, so it would be listed with 0 available.")
    elif (best and heaviest >= HEAVY_LBS and best.free_freight_eligible is None
            and best.shipping_source in (None, "default", "standard") and best.base_shipping_charge is not None):
        warnings.append(
            f"This item weighs about {heaviest:.0f} lb, but shipping from {best.supplier.name} is only your flat "
            f"rate of ${best.base_shipping_charge:.2f}. Check the real charge with them."
        )

    advice, blocked = None, False
    if not best and product.supplier_products:
        warnings.append(
            "No supplier offer for this item can be used right now: it is out of date (not confirmed for "
            "over 30 days), flagged as a mismatch, or the supplier is switched off."
        )
        advice, blocked = "Sync the supplier or check the Suppliers page, then try again.", True
    elif best and best.free_freight_eligible is False and best.base_shipping_charge is None:
        advice = ("The app has no freight figure, so its own price leaves freight out. Check D&H's website, "
                  "then make sure your selling price covers it (press Cancel to change the price).")
    return {"warnings": warnings, "blocked": blocked, "advice": advice}
