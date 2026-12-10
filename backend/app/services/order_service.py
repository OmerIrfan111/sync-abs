import logging
from sqlalchemy.exc import IntegrityError
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Optional, List, Dict, Any

from sqlalchemy.orm import Session
from sqlalchemy import func, and_

from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.purchase_order import PurchaseOrder
from app.models.order_event import OrderEvent
from app.models.error_log import ErrorLog
from app.models.product import Product
from app.models.listing import Listing
from app.models.marketplace import Marketplace
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.core.security import decrypt_credential
from app.core.config import settings
from app.services import freight_service, order_checks, product_identity
from app.services.alerts_service import MARKETPLACE_PROBLEM, ORDER_ATTENTION, raise_alert, resolve_alerts

logger = logging.getLogger(__name__)


class SandboxViolationError(RuntimeError):
    """Raised when a live financial transaction or order is attempted while DRY_RUN is active."""
    pass


class SupplierCancelBlockedError(RuntimeError):
    """
    Raised when cancellation is requested but a real supplier order is
    already SUBMITTED/CONFIRMED/SHIPPED. The order is moved to CANCEL_FAILED
    (not CANCELLED) so the status stays honest — the supplier is still
    fulfilling it. Callers must surface this as an error/warning, never as
    a plain success.
    """
    pass


LIVE_PO_STATUSES = ("SUBMITTED", "CONFIRMED", "SHIPPED", "DELIVERED")
OPEN_ORDER_STATUSES = ("PENDING_ROUTING", "ROUTED", "PO_SUBMITTED")


class OrderService:
    def __init__(self, db: Session):
        self.db = db

    @staticmethod
    def supports_live_submission(supplier: Supplier) -> bool:
        """True for the suppliers with a real order-submission API wired up
        (D&H, Ingram Micro, TD SYNNEX). Anything else, e.g. Ma Labs, has no
        order API and must be ordered by a person."""
        name_lower = (supplier.name or "").lower()
        adapter_lower = (supplier.adapter_class or "").lower()
        return (
            "d&h" in name_lower or "dandh" in adapter_lower
            or "ingram" in name_lower or "ingram" in adapter_lower
            or "synnex" in name_lower or "synnex" in adapter_lower
        )

    # ──────────────────────────────────────────────
    # 1. ORDER INGESTION
    # ──────────────────────────────────────────────

    def ingest_marketplace_orders(self, marketplace_id: int) -> List[Order]:
        """
        Fetches new orders from a marketplace via its adapter and creates
        Order + OrderItem records. Deduplicates by marketplace_order_id.
        """
        marketplace = self.db.query(Marketplace).filter(Marketplace.id == marketplace_id).first()
        if not marketplace or not marketplace.is_active:
            return []

        adapter = self._get_adapter(marketplace)

        alert_type = f"{MARKETPLACE_PROBLEM}_{marketplace.id}"
        try:
            raw_orders = adapter.fetch_orders()
        except NotImplementedError:
            logger.info(f"Order import is not supported for {marketplace.name}")
            return []
        except Exception as exc:
            logger.error(f"Failed to fetch orders from {marketplace.name}: {exc}")
            message = (f"New orders could not be downloaded from {marketplace.name}. "
                       f"{order_checks.explain_error(exc, marketplace.name)}")
            raise_alert(self.db, alert_type, message)
            raise ConnectionError(message) from exc
        resolve_alerts(self.db, alert_type)

        created_orders: List[Order] = []

        for raw in raw_orders:
            mkt_order_id = str(raw.get("order_id", ""))
            if not mkt_order_id:
                continue

            # Deduplicate
            existing = self.db.query(Order).filter(
                Order.marketplace_order_id == mkt_order_id
            ).first()
            if existing:
                if existing.marketplace_id == marketplace.id:
                    self.apply_marketplace_update(existing, raw)
                continue

            # Each order is created inside its own savepoint, so one that fails
            # (e.g. a second ingestion run already inserted the same marketplace
            # order) is skipped on its own instead of poisoning the whole session
            # and losing every other order in this batch.
            try:
                with self.db.begin_nested():
                    order = self._create_order_from_raw(marketplace, raw, mkt_order_id)
            except IntegrityError:
                logger.warning(f"{marketplace.name} order {mkt_order_id} was already ingested by another run; skipping")
                continue
            except Exception as exc:
                logger.exception(f"Could not ingest {marketplace.name} order {mkt_order_id}: {exc}")
                continue
            created_orders.append(order)

        self.db.commit()
        self._refresh_open_orders(marketplace, adapter, {str(r.get("order_id")) for r in raw_orders})
        logger.info(f"Ingested {len(created_orders)} new orders from {marketplace.name}")
        return created_orders

    def _refresh_open_orders(self, marketplace: Marketplace, adapter, already_seen: set, limit: int = 40) -> None:
        """
        An order drops out of the marketplace's "unshipped" list once it is
        shipped or cancelled, so open orders are re-read by id. Oldest check
        first, a few per run. Also fills in details for orders imported before
        they were captured.
        """
        query = self.db.query(Order).filter(
            Order.marketplace_id == marketplace.id,
            (Order.status.in_(OPEN_ORDER_STATUSES)) | (Order.details.is_(None)),
        )
        if already_seen:
            query = query.filter(Order.marketplace_order_id.notin_(already_seen))
        candidates = query.order_by(Order.updated_at.asc()).limit(limit).all()
        if not candidates:
            return
        try:
            ids = [o.marketplace_order_id for o in candidates]
            fresh = {str(r.get("order_id")): r for r in adapter.fetch_orders_by_ids(ids)}
        except NotImplementedError:
            return
        except Exception as exc:
            logger.warning(f"Could not refresh open {marketplace.name} orders: {exc}")
            return
        now = datetime.now(timezone.utc)
        for order in candidates:
            raw = fresh.get(order.marketplace_order_id)
            if raw:
                self.apply_marketplace_update(order, raw)
            order.updated_at = now  # move to the back of the queue
        self.db.commit()

    def apply_marketplace_update(self, order: Order, raw: dict) -> None:
        """Brings a stored order in line with what the marketplace says now."""
        placed = any(po.status in LIVE_PO_STATUSES for po in order.purchase_orders)

        details = raw.get("details")
        if details:
            previous = order.details or {}
            if previous.get("address_edited"):
                details = {**details, "address_edited": previous["address_edited"]}
            order.details = details
        if raw.get("ship_by"):
            order.ship_by = raw["ship_by"]
        if raw.get("tax_total") is not None:
            order.tax_total = Decimal(str(raw["tax_total"]))

        address = raw.get("shipping_address")
        if address and not placed and not (order.details or {}).get("address_edited"):
            order.shipping_address = address

        self._set_fees(order, raw)

        state = raw.get("marketplace_state")
        if not state or state == order.marketplace_state:
            return
        order.marketplace_state = state

        if state in ("CANCELLED", "REFUNDED", "CANCEL_REQUESTED"):
            if placed and order.status not in ("DELIVERED", "COMPLETED"):
                raise_alert(
                    self.db, ORDER_ATTENTION,
                    f"Order #{order.id}: the buyer's order is now {state.replace('_', ' ').lower()}, but it was "
                    "already ordered from the supplier. Contact the supplier to stop or return it.",
                    order_id=order.id,
                )
            elif state != "CANCEL_REQUESTED" and order.status in OPEN_ORDER_STATUSES:
                order.status = "CANCELLED"
                for po in order.purchase_orders:
                    po.status = "CANCELLED"
                self._add_event(order.id, "CANCELLED_ON_MARKETPLACE", {"marketplace_state": state})
        elif state == "SHIPPED" and not placed and order.status in OPEN_ORDER_STATUSES:
            order.status = "SHIPPED"
            order.shipped_at = order.shipped_at or datetime.now(timezone.utc)
            for po in order.purchase_orders:
                po.status = "CANCELLED"
            self._add_event(order.id, "SHIPPED_OUTSIDE_APP", {
                "note": "The marketplace shows this order as already shipped, so nothing will be ordered.",
            })

    def _set_fees(self, order: Order, raw: dict) -> None:
        """Real marketplace fee when reported; otherwise an estimate that is labelled as one."""
        reported = Decimal(str(raw.get("marketplace_fees") or 0))
        if reported > 0:
            order.marketplace_fees = reported
            return
        from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
        schedule = self.db.query(MarketplaceFeeSchedule).filter(
            MarketplaceFeeSchedule.marketplace_id == order.marketplace_id
        ).first()
        if not schedule or not schedule.fee_percentage:
            return
        order.marketplace_fees = (
            (order.order_total or Decimal("0")) * schedule.fee_percentage / Decimal("100")
        ).quantize(Decimal("0.01"))
        details = dict(order.details or {})
        money = dict(details.get("money") or {})
        money["marketplace_fee"] = str(order.marketplace_fees)
        money["fee_is_estimate"] = True
        details["money"] = money
        order.details = details

    def _create_order_from_raw(self, marketplace: Marketplace, raw: dict, mkt_order_id: str) -> Order:
        """Builds one Order with its items and received-event from a marketplace's raw order."""
        order = Order(
            marketplace_id=marketplace.id,
            marketplace_order_id=mkt_order_id,
            buyer_username=raw.get("buyer_username", ""),
            buyer_name=raw.get("buyer_name", ""),
            shipping_address=raw.get("shipping_address", {}),
            order_total=Decimal(str(raw.get("order_total", 0))),
            marketplace_fees=Decimal(str(raw.get("marketplace_fees", 0))),
            currency=raw.get("currency", "USD"),
            status="PENDING_ROUTING",
            ordered_at=raw.get("ordered_at"),
        )
        self.db.add(order)
        self.db.flush()

        # Create line items
        for item_data in raw.get("items", []):
            sku = item_data.get("sku", "")
            title = item_data.get("title", "")
            qty = int(item_data.get("quantity", 1))
            unit_price = Decimal(str(item_data.get("unit_price", 0)))

            # Which of our listings sold this (and so which product to buy).
            product, listing = self.match_listing(marketplace.id, sku, item_data.get("listing_ref"))

            order_item = OrderItem(
                order_id=order.id,
                product_id=product.id if product else None,
                listing_id=listing.id if listing else None,
                marketplace_item_id=item_data.get("item_id", ""),
                sku=sku,
                title=title or (product.title if product else "Unknown Item"),
                quantity=qty,
                unit_price=unit_price,
                status="PENDING",
            )
            self.db.add(order_item)

        # Record event
        self._add_event(order.id, "ORDER_RECEIVED", {
            "marketplace": marketplace.name,
            "marketplace_order_id": mkt_order_id,
            "total": str(order.order_total),
            "items_count": len(raw.get("items", [])),
        })
        self.db.flush()
        self.apply_marketplace_update(order, raw)
        return order

    # ──────────────────────────────────────────────
    # 2. ORDER ROUTING
    # ──────────────────────────────────────────────

    def route_order(self, order_id: int) -> Order:
        """
        Routes each item in the order to the best available supplier:
        sorts active, in-stock supplier offers by real delivered cost
        (base cost + shipping), tests connectivity, and picks the
        cheapest healthy one.
        """
        order = self._get_order(order_id)
        if order.status not in ("PENDING_ROUTING", "ROUTED"):
            raise ValueError(f"Order {order_id} cannot be routed (status: {order.status})")

        routed_items = 0
        unroutable_items = 0

        for item in order.items:
            # Items that could not be routed before are tried again.
            if item.status not in ("PENDING", "UNROUTABLE"):
                continue

            if not item.product_id:
                item.status = "UNROUTABLE"
                item.routing_note = (
                    f"No catalog match for SKU '{item.sku or 'unknown'}' — this listing "
                    "wasn't published through this system, so there's no supplier on file for it."
                )
                unroutable_items += 1
                continue

            product = self.db.query(Product).filter(Product.id == item.product_id).first()
            if not product:
                item.status = "UNROUTABLE"
                item.routing_note = "Linked product record no longer exists in the catalog."
                unroutable_items += 1
                continue

            banner = "[SANDBOX] " if settings.DRY_RUN else ""
            active_sps = [
                sp for sp in product.supplier_products
                if sp.availability_status == "ACTIVE" and sp.supplier and sp.supplier.is_active
            ]

            # Separate items with stock covering requested quantity vs best available
            mismatched = [sp for sp in active_sps if not product_identity.is_usable(sp)]
            active_sps = [sp for sp in active_sps if product_identity.is_usable(sp)]
            for sp in active_sps:
                if freight_service.is_dandh(sp.supplier):
                    freight_service.refresh_flag(self.db, sp)
                    freight_service.apply_to_supplier_product(self.db, sp)

            candidates_with_stock = [sp for sp in active_sps if sp.qty_available >= item.quantity]
            if not candidates_with_stock:
                candidates_with_stock = [sp for sp in active_sps if sp.qty_available > 0]

            def delivered_cost(sp: SupplierProduct) -> Decimal:
                shipping = sp.base_shipping_charge if sp.base_shipping_charge is not None else Decimal("0.00")
                return sp.cost + Decimal(str(shipping))

            def unknown_freight(sp: SupplierProduct) -> bool:
                return sp.free_freight_eligible is False and sp.base_shipping_charge is None

            # An offer with unknown freight is only used when nothing else exists.
            candidates_to_try = sorted(candidates_with_stock, key=lambda sp: (unknown_freight(sp), delivered_cost(sp)))

            chosen_sp = None
            for cand in candidates_to_try:
                # Test connectivity to verify supplier is healthy and responsive
                try:
                    from app.services.sync_service import SyncService
                    adapter = SyncService(self.db).get_adapter_for_supplier(cand.supplier)
                    adapter.test_connection()
                    chosen_sp = cand
                    break
                except Exception as sup_err:
                    logger.warning(
                        f"{banner}Supplier {cand.supplier.name} unavailable for order item {item.id} ({sup_err}). "
                        "Falling back to next available supplier."
                    )
                    continue

            # If all connection tests failed, fallback to the top candidate if available
            if not chosen_sp and candidates_to_try:
                chosen_sp = candidates_to_try[0]

            if chosen_sp:
                item.supplier_id = chosen_sp.supplier_id
                item.supplier_cost = chosen_sp.cost
                item.status = "ROUTED"
                tot_cost = delivered_cost(chosen_sp)
                shipping_text = (
                    "freight amount unknown" if unknown_freight(chosen_sp)
                    else f"shipping: ${chosen_sp.base_shipping_charge or 0.00}"
                )
                item.routing_note = (
                    f"{banner}Routed to {chosen_sp.supplier.name} (Delivered Cost: ${tot_cost} "
                    f"[base: ${chosen_sp.cost}, {shipping_text}], "
                    f"Stock: {chosen_sp.qty_available})"
                )
                routed_items += 1

                # Real freight cost from Ingram Micro if applicable
                supplier = chosen_sp.supplier
                if supplier and "ingram" in supplier.name.lower():
                    estimate = None
                    try:
                        from app.services.sync_service import SyncService
                        adapter = SyncService(self.db).get_adapter_for_supplier(supplier)
                        estimate = adapter.get_freight_estimate(
                            ship_to_address=order.shipping_address or {},
                            line_items=[{"ingramPartNumber": chosen_sp.supplier_sku, "quantity": item.quantity}],
                        )
                    except Exception as e:
                        logger.warning(f"Freight estimate failed for order item {item.id}: {e}")
                    item.shipping_cost = estimate if estimate is not None else chosen_sp.base_shipping_charge
                elif chosen_sp.free_freight_eligible is False and chosen_sp.base_shipping_charge is not None:
                    # Freight is charged per unit on these (heavy) items.
                    item.shipping_cost = chosen_sp.base_shipping_charge * item.quantity
                else:
                    item.shipping_cost = chosen_sp.base_shipping_charge
            else:
                item.status = "UNROUTABLE"
                if not active_sps and mismatched and all(product_identity.is_stale(sp) for sp in mismatched):
                    item.routing_note = (f"{banner}No supplier has confirmed a price or stock for this item in over "
                                         f"{product_identity.STALE_AFTER_DAYS} days. Check with the supplier.")
                elif not active_sps and mismatched:
                    item.routing_note = (f"{banner}The supplier listing for this item is flagged as possibly a "
                                         "different product. Review it under Suppliers > Product mismatches.")
                elif not active_sps:
                    item.routing_note = f"{banner}No connected supplier on file for this item."
                elif not candidates_with_stock:
                    item.routing_note = f"{banner}All connected suppliers are currently out of stock for this item."
                else:
                    item.routing_note = f"{banner}All candidate suppliers encountered API errors or are unavailable."
                unroutable_items += 1

        if routed_items > 0:
            order.status = "ROUTED"
            self._add_event(order.id, "SUPPLIER_ROUTED", {
                "routed_items": routed_items,
                "total_items": len(order.items),
            })

        if unroutable_items > 0:
            self._add_event(order.id, "ROUTING_INCOMPLETE", {
                "unroutable_items": unroutable_items,
                "total_items": len(order.items),
            })

        self.db.commit()
        return order

    # ──────────────────────────────────────────────
    # 3. PURCHASE ORDER GENERATION
    # ──────────────────────────────────────────────

    def create_purchase_orders(self, order_id: int) -> List[PurchaseOrder]:
        """
        Groups routed items by supplier and creates PurchaseOrder records.
        """
        # Row lock: two clicks at once must not create two purchase orders.
        self.db.query(Order.id).filter(Order.id == order_id).with_for_update().first()
        order = self._get_order(order_id)
        self.db.refresh(order)
        if order.status not in ("ROUTED",):
            raise ValueError(f"Order {order_id} must be routed before creating POs (status: {order.status})")

        stopped = [i for i in order_checks.check_order(self.db, order) if i["code"].startswith("marketplace_")]
        if stopped:
            raise ValueError(order_checks.sentence(stopped))

        # Group items by supplier_id
        supplier_items: Dict[int, List[OrderItem]] = {}
        for item in order.items:
            if item.supplier_id and item.status == "ROUTED":
                supplier_items.setdefault(item.supplier_id, []).append(item)

        if not supplier_items:
            raise ValueError("No routed items found to create purchase orders")

        purchase_orders: List[PurchaseOrder] = []

        for supplier_id, items in supplier_items.items():
            total_cost = sum(
                (item.supplier_cost or Decimal("0")) * item.quantity
                for item in items
            )

            po = PurchaseOrder(
                order_id=order.id,
                supplier_id=supplier_id,
                po_number=self._generate_po_number(),
                status="DRAFT",
                total_cost=total_cost,
                shipping_address=order.shipping_address,
            )
            self.db.add(po)
            self.db.flush()

            # Mark items as ordered
            for item in items:
                item.status = "ORDERED"

            supplier = self.db.query(Supplier).filter(Supplier.id == supplier_id).first()
            self._add_event(order.id, "PO_CREATED", {
                "po_number": po.po_number,
                "supplier": supplier.name if supplier else f"Supplier #{supplier_id}",
                "total_cost": str(total_cost),
                "items_count": len(items),
            })

            purchase_orders.append(po)

        # Stays ROUTED while some items still have no purchase order, so they are not forgotten.
        if all(item.status == "ORDERED" for item in order.items):
            order.status = "PO_SUBMITTED"
        self.db.commit()
        logger.info(f"Created {len(purchase_orders)} PO(s) for Order #{order_id}")
        return purchase_orders

    # ──────────────────────────────────────────────
    # 3b. SUPPLIER ORDER SUBMISSION CONFIRMATION
    # ──────────────────────────────────────────────

    def submit_purchase_order(self, po_id: int, supplier_order_id: str) -> PurchaseOrder:
        """
        Records that a DRAFT purchase order has actually been placed with the
        real supplier (D&H, Ingram Micro, etc.) and captures the supplier's
        own order confirmation number. This is a manual, human-confirmed step
        — placing a real order spends real money, so this system does not
        auto-submit purchase orders to suppliers; it records the outcome once
        a person has done so through the supplier's own channel.

        Recording a real supplier_order_id here is also the prerequisite for
        automated shipping confirmation later: any supplier adapter that
        implements check_shipment_status() can be polled using this ID
        instead of requiring a human to manually type in tracking info.
        """
        po = self.db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
        if not po:
            raise ValueError(f"Purchase order {po_id} not found")
        if po.status != "DRAFT":
            raise ValueError(f"Purchase order {po_id} must be DRAFT to submit (status: {po.status})")
        if not supplier_order_id or not supplier_order_id.strip():
            raise ValueError("A real supplier order confirmation number is required")

        po.supplier_order_id = supplier_order_id.strip()
        po.status = "SUBMITTED"
        po.submitted_at = datetime.now(timezone.utc)

        self._add_event(po.order_id, "PO_SUBMITTED_TO_SUPPLIER", {
            "po_number": po.po_number,
            "supplier_order_id": po.supplier_order_id,
        })

        self.db.commit()
        return po

    def submit_purchase_order_live(self, po_id: int) -> PurchaseOrder:
        """
        Actually places a DRAFT purchase order with the real supplier via
        their order-submission API, instead of requiring a human to place it
        manually on the supplier's own website and type the confirmation
        number back in. Implemented for D&H and Ingram Micro — the only two
        suppliers whose real order-submission API spec is wired up here.

        Placing a real order spends real money. It is triggered either by a
        person (the Orders page button) or, when AUTO_ORDER_ENABLED is on, by
        AutoFulfillmentService after its margin, spending-cap and live-stock
        checks pass. Nothing else calls this.
        """
        # Row lock held until commit: a double click must not order twice from the supplier.
        po = (self.db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id)
              .with_for_update().populate_existing().first())
        if not po:
            raise ValueError(f"Purchase order {po_id} not found")
        if po.status != "DRAFT":
            raise ValueError(f"Purchase order {po_id} must be DRAFT to submit (status: {po.status})")
        if po.order.status == "CANCELLED":
            raise ValueError("Nothing was sent to the supplier: this order is cancelled.")

        supplier = self.db.query(Supplier).filter(Supplier.id == po.supplier_id).first()
        if not supplier:
            raise ValueError(f"Supplier {po.supplier_id} not found")

        problems = order_checks.blockers(order_checks.check_order(self.db, self._get_order(po.order_id)))
        if problems:
            raise ValueError("Nothing was sent to the supplier. " + order_checks.sentence(problems))

        banner = "[SANDBOX] " if settings.DRY_RUN else ""
        if settings.DRY_RUN:
            if getattr(self, "force_real_money", False):
                raise SandboxViolationError("SANDBOX GUARD: Real money transaction blocked while DRY_RUN is active!")

            logger.info(f"{banner}Dry run active. Simulating purchase order submission for PO #{po.po_number} to {supplier.name}")
            simulated_order_id = f"SANDBOX-{supplier.name[:3].upper()}-{uuid.uuid4().hex[:8].upper()}"
            po.supplier_order_id = simulated_order_id
            po.status = "SUBMITTED"
            po.submitted_at = datetime.now(timezone.utc)
            self._add_event(po.order_id, "PO_SUBMITTED_TO_SUPPLIER", {
                "po_number": po.po_number,
                "supplier_order_id": po.supplier_order_id,
                "method": "sandbox_simulated",
            })
            self.db.commit()
            return po

        name_lower = supplier.name.lower()
        adapter_lower = supplier.adapter_class.lower()
        is_dandh = "d&h" in name_lower or "dandh" in adapter_lower
        is_ingram = "ingram" in name_lower or "ingram" in adapter_lower
        is_synnex = "synnex" in name_lower or "synnex" in adapter_lower
        if not is_dandh and not is_ingram and not is_synnex:
            raise ValueError(
                f"Live order submission is only implemented for D&H, Ingram Micro, and TD SYNNEX right now, not {supplier.name}. "
                "Use the manual 'Mark as Submitted' flow for this supplier."
            )

        order = self._get_order(po.order_id)
        # Real bug found 2026-10-09: create_purchase_orders() sets item.status
        # = "ORDERED" (not "ROUTED") the moment a PO is created — which
        # happens *before* this method can ever be called, since Create PO
        # is the prerequisite step. Filtering on "ROUTED" here meant this
        # would raise "No routed items" on literally every real order, 100%
        # of the time — invisible until now because DRY_RUN=True's
        # simulated path returns before ever reaching this line.
        items = [item for item in order.items if item.supplier_id == po.supplier_id and item.status == "ORDERED"]
        if not items:
            raise ValueError(f"No ordered items for supplier {supplier.name} on order {order.id}")

        line_items = []
        supplier_products = []
        for item in items:
            sp = (
                self.db.query(SupplierProduct)
                .filter(SupplierProduct.product_id == item.product_id, SupplierProduct.supplier_id == po.supplier_id)
                .first()
            )
            if not sp:
                raise ValueError(
                    f"No {supplier.name} catalog entry found for order item {item.id} (product {item.product_id}); "
                    "cannot determine the real supplier item ID to order."
                )
            # unitPrice is required by TD SYNNEX's real SubmitPO schema
            # (every line must carry a real price, not be auto-priced) —
            # harmless extra key for Ingram/D&H, which ignore it.
            line_items.append({
                "itemId": sp.supplier_sku,
                "orderQuantity": item.quantity,
                "unitPrice": sp.cost,
            })
            supplier_products.append((item, sp))

        addr = order.shipping_address or {}
        delivery_address = {
            "country": addr.get("country", "US"),
            "city": addr.get("city", ""),
            "street": addr.get("street", ""),
            "street2": addr.get("street2", ""),
            "postalCode": addr.get("zip", addr.get("postalCode", "")),
            "region": addr.get("state", addr.get("region", "")),
            "attention": addr.get("name", ""),
            "deliveryName": addr.get("name", ""),
            "phone": addr.get("phone", ""),
            "email": addr.get("email") or (order.buyer_username if order.buyer_username and "@" in order.buyer_username else ""),
        }

        from app.services.sync_service import SyncService
        adapter = SyncService(self.db).get_adapter_for_supplier(supplier)

        extra_kwargs = {}
        if is_dandh:
            # D&H's real order schema confirms shipments[].branch is
            # OPTIONAL ("D&H will select the best warehouse if one is not
            # entered") — so the real fix is not to guess/require a branch
            # at all, just to stop forcing one ("BR01", unconditionally,
            # regardless of real stock) when we don't actually have a
            # confident answer. Only pass a branch when a single real D&H
            # branch (per WarehouseStock data) genuinely covers every line
            # on this PO; otherwise omit it and let D&H's own system route
            # it, which it already does correctly by design.
            from app.models.warehouse import Warehouse, WarehouseStock

            candidate_codes = None
            for item, sp in supplier_products:
                codes = {
                    code for (code,) in (
                        self.db.query(Warehouse.code)
                        .join(WarehouseStock, WarehouseStock.warehouse_id == Warehouse.id)
                        .filter(
                            WarehouseStock.supplier_product_id == sp.id,
                            WarehouseStock.qty_available >= item.quantity,
                        )
                        .all()
                    )
                }
                candidate_codes = codes if candidate_codes is None else (candidate_codes & codes)

            if candidate_codes:
                extra_kwargs["branch"] = sorted(candidate_codes)[0]

        try:
            result = adapter.submit_order(
                customer_purchase_order=po.po_number,
                line_items=line_items,
                delivery_address=delivery_address,
                **extra_kwargs,
            )
        except Exception as exc:
            message = order_checks.explain_error(exc, supplier.name, ordering=True)
            self._add_event(po.order_id, "PO_SUBMIT_FAILED", {"po_number": po.po_number, "error": message})
            self.db.commit()
            error_type = ConnectionError if isinstance(exc, ConnectionError) else ValueError
            raise error_type(message) from exc

        po.supplier_order_id = str(result.get("id") or result.get("orderNumber") or "")
        po.status = "SUBMITTED"
        po.submitted_at = datetime.now(timezone.utc)

        self._add_event(po.order_id, "PO_SUBMITTED_TO_SUPPLIER", {
            "po_number": po.po_number,
            "supplier_order_id": po.supplier_order_id,
            "method": "live_api",
        })

        self.db.commit()
        return po

    # ──────────────────────────────────────────────
    # 4. TRACKING & SHIPMENT
    # ──────────────────────────────────────────────

    def poll_supplier_tracking(self) -> int:
        """
        Polls each real-supplier PO that's been submitted but has no tracking
        number yet, via the adapter's check_shipment_status(), and records
        any real tracking info found. Without this, a supplier's order
        confirmation number (from submit_purchase_order_live) would sit on
        the PO forever with nothing ever checking whether it shipped — this
        is what actually closes that loop automatically.

        Suppliers without a meaningful check_shipment_status() (the base
        class default returns None) are skipped harmlessly. Returns the
        number of POs that got a real tracking number this run.
        """
        from app.services.sync_service import SyncService

        pending_pos = self.db.query(PurchaseOrder).filter(
            PurchaseOrder.status.in_(["SUBMITTED", "CONFIRMED"]),
            PurchaseOrder.supplier_order_id.isnot(None),
            PurchaseOrder.tracking_number.is_(None),
        ).all()

        sync_service = SyncService(self.db)
        found_pos: List[PurchaseOrder] = []

        for po in pending_pos:
            supplier = self.db.query(Supplier).filter(Supplier.id == po.supplier_id).first()
            if not supplier:
                continue
            try:
                adapter = sync_service.get_adapter_for_supplier(supplier)
                status = adapter.check_shipment_status(po.supplier_order_id)
            except Exception as exc:
                logger.warning(f"Tracking poll failed for PO {po.po_number}: {exc}")
                continue

            self._record_supplier_charges(po, status)
            if not status or not status.get("tracking_number"):
                continue

            po.tracking_number = status["tracking_number"]
            po.carrier = status.get("carrier") or ""
            po.status = "SHIPPED"
            shipped_at_raw = status.get("shipped_at")
            parsed_shipped_at = None
            if shipped_at_raw:
                try:
                    parsed_shipped_at = datetime.fromisoformat(str(shipped_at_raw).replace("Z", "+00:00"))
                except (ValueError, TypeError):
                    parsed_shipped_at = None
            po.shipped_at = parsed_shipped_at or datetime.now(timezone.utc)

            self._add_event(po.order_id, "TRACKING_FOUND", {
                "po_number": po.po_number,
                "tracking_number": po.tracking_number,
                "carrier": po.carrier,
                "method": "supplier_api_poll",
            })
            found_pos.append(po)

        self.db.commit()

        for po in found_pos:
            try:
                self.update_tracking(po.order_id, po.tracking_number, po.carrier, supplier_id=po.supplier_id)
            except Exception as exc:
                logger.error(f"Failed to push newly-found tracking for PO {po.po_number}: {exc}")

        return len(found_pos)

    def _record_supplier_charges(self, po: PurchaseOrder, status: Optional[Dict[str, Any]]) -> None:
        """Stores the freight and tax the supplier actually billed, and learns from it."""
        if not isinstance(status, dict):
            return
        tax = status.get("tax_total")
        if tax is not None:
            po.actual_tax = Decimal(str(tax))
        freight = status.get("freight_amount")
        if freight is None:
            return
        first_time = po.actual_freight is None
        po.actual_freight = Decimal(str(freight))
        items = [i for i in po.order.items if i.supplier_id == po.supplier_id]
        if len(items) != 1:
            return  # a combined freight bill cannot be split honestly between items
        item = items[0]
        item.shipping_cost = po.actual_freight
        sp = self.db.query(SupplierProduct).filter(
            SupplierProduct.product_id == item.product_id, SupplierProduct.supplier_id == po.supplier_id
        ).first()
        if first_time and sp and sp.free_freight_eligible is False and po.actual_freight > 0:
            freight_service.record_billed(self.db, sp, (po.actual_freight / item.quantity).quantize(Decimal("0.01")))

    def poll_supplier_delivery(self) -> int:
        """
        Polls each shipped-but-not-yet-delivered PO for real delivery
        confirmation via the adapter's check_shipment_status(). Without this,
        an order sits at SHIPPED forever — there was previously no path to
        DELIVERED/COMPLETED at all (mark_delivered()/complete_order() existed
        as methods but nothing ever called them).

        Only Ingram Micro's check_shipment_status() currently returns a real
        delivered_at (confirmed field: carrierDetails.deliveredDate in Get
        Order Details v7); D&H's tracking endpoint has no documented
        delivery-confirmation field, so D&H POs are left for manual
        "Mark Delivered" instead of being auto-detected — never guessed.

        When every PO on an order is DELIVERED, the order itself is marked
        DELIVERED too. complete_order() (a further, often business-decision-
        gated step, e.g. after a return window) is intentionally NOT
        auto-triggered here — that stays a manual action.

        Returns the number of POs marked delivered this run.
        """
        from app.services.sync_service import SyncService

        shipped_pos = self.db.query(PurchaseOrder).filter(
            PurchaseOrder.status == "SHIPPED",
            PurchaseOrder.supplier_order_id.isnot(None),
        ).all()

        sync_service = SyncService(self.db)
        delivered_order_ids: set = set()
        delivered_count = 0

        for po in shipped_pos:
            supplier = self.db.query(Supplier).filter(Supplier.id == po.supplier_id).first()
            if not supplier:
                continue
            try:
                adapter = sync_service.get_adapter_for_supplier(supplier)
                status = adapter.check_shipment_status(po.supplier_order_id)
            except Exception as exc:
                logger.warning(f"Delivery poll failed for PO {po.po_number}: {exc}")
                continue

            self._record_supplier_charges(po, status)
            delivered_at_raw = (status or {}).get("delivered_at")
            if not delivered_at_raw:
                continue

            po.status = "DELIVERED"
            self._add_event(po.order_id, "PO_DELIVERED", {
                "po_number": po.po_number,
                "method": "supplier_api_poll",
            })
            delivered_count += 1
            delivered_order_ids.add(po.order_id)

        self.db.commit()

        for order_id in delivered_order_ids:
            order = self._get_order(order_id)
            if order.purchase_orders and all(po.status == "DELIVERED" for po in order.purchase_orders):
                try:
                    self.mark_delivered(order_id)
                except Exception as exc:
                    logger.error(f"Failed to mark order {order_id} delivered: {exc}")

        return delivered_count

    def update_tracking(
        self,
        order_id: int,
        tracking_number: str,
        carrier: Optional[str] = None,
        supplier_id: Optional[int] = None,
    ) -> Order:
        """
        Updates tracking info on the order's PO(s) and pushes tracking
        to the marketplace via the adapter. With supplier_id, only that
        supplier's parcel is marked shipped.
        """
        order = self._get_order(order_id)
        tracking_number = (tracking_number or "").strip()
        if not tracking_number:
            raise ValueError("Type the tracking number first.")
        if order.status in ("CANCELLED", "DELIVERED", "COMPLETED"):
            raise ValueError(f"Order #{order_id} is {order.status.lower()}, so tracking can't be added to it.")

        waiting = ("DRAFT", "SUBMITTED", "CONFIRMED")
        for po in order.purchase_orders:
            if po.status in waiting and supplier_id in (None, po.supplier_id):
                po.tracking_number = tracking_number
                po.carrier = carrier or ""
                po.status = "SHIPPED"
                po.shipped_at = datetime.now(timezone.utc)

        # A split order is only shipped once every part of it is.
        partial = supplier_id is not None and (
            any(po.status in waiting for po in order.purchase_orders)
            or any(item.supplier_id != supplier_id and item.status != "ORDERED" for item in order.items)
            or len({po.supplier_id for po in order.purchase_orders if po.status != "CANCELLED"}) > 1
        )
        everything_out = supplier_id is None or not (
            any(po.status in waiting for po in order.purchase_orders)
            or any(item.status != "ORDERED" and item.supplier_id != supplier_id for item in order.items)
        )
        if everything_out:
            order.status = "SHIPPED"
            order.shipped_at = datetime.now(timezone.utc)
        push_error: Optional[str] = None

        # Push tracking to marketplace
        if order.marketplace_id:
            marketplace = self.db.query(Marketplace).filter(
                Marketplace.id == order.marketplace_id
            ).first()
            if marketplace:
                try:
                    adapter = self._get_adapter(marketplace)
                    # Real per-line identifiers (Walmart's actual orderLine
                    # lineNumbers, captured at ingestion) — without these, a
                    # multi-item order only gets its first line marked
                    # shipped on the marketplace's side, silently leaving
                    # the rest stuck even though this call reports success.
                    real_line_ids = [
                        item.marketplace_item_id for item in order.items
                        if item.marketplace_item_id and (not partial or item.supplier_id == supplier_id)
                    ]
                    if marketplace.adapter_class == "LiveEBayAdapter" and not partial:
                        real_line_ids = []  # eBay marks the whole order when no lines are named
                    try:
                        adapter.update_tracking(
                            order.marketplace_order_id,
                            tracking_number,
                            carrier or "",
                            line_item_ids=real_line_ids or None,
                        )
                    except TypeError:
                        adapter.update_tracking(
                            order.marketplace_order_id,
                            tracking_number,
                            carrier or ""
                        )
                    logger.info(f"Pushed tracking {tracking_number} to {marketplace.name} for order {order.marketplace_order_id}")
                except Exception as exc:
                    logger.error(f"Failed to push tracking to {marketplace.name}: {exc}")
                    push_error = (
                        f"Order #{order.id}: the tracking number {tracking_number} was saved here but NOT sent to "
                        f"{marketplace.name}. Enter it on {marketplace.name} yourself, or try again. "
                        f"{order_checks.explain_error(exc, marketplace.name)}"
                    )

        self._add_event(order.id, "TRACKING_UPDATED", {
            "tracking_number": tracking_number,
            "carrier": carrier or "",
            **({"error": push_error} if push_error else {}),
        })

        self.db.commit()
        if push_error:
            raise_alert(self.db, ORDER_ATTENTION, push_error, order_id=order.id)
        order.push_error = push_error
        return order

    # ──────────────────────────────────────────────
    # FIXING INCOMPLETE ORDERS
    # ──────────────────────────────────────────────

    ADDRESS_FIELDS = ("name", "company", "street", "street2", "city", "state", "zip", "country", "phone", "email")

    def update_shipping_address(self, order_id: int, changes: Dict[str, Any], actor: str = "") -> Order:
        order = self._get_order(order_id)
        if any(po.status in LIVE_PO_STATUSES for po in order.purchase_orders):
            raise ValueError("The supplier already has this order, so changing the address here would not "
                             "change where it ships. Contact the supplier.")
        address = dict(order.shipping_address or {})
        for field in self.ADDRESS_FIELDS:
            if changes.get(field) is not None:
                address[field] = changes[field].strip()
        if changes.get("zip") is not None:
            address["postalCode"] = address["zip"]
        order.shipping_address = address
        order.buyer_name = address.get("name") or order.buyer_name
        order.details = {**(order.details or {}), "address_edited": True}
        for po in order.purchase_orders:
            if po.status == "DRAFT":
                po.shipping_address = address
        self._add_event(order.id, "ADDRESS_EDITED", {"by": actor})
        self.db.commit()
        return order

    def match_listing(self, marketplace_id: Optional[int], sku: Optional[str], listing_ref: Optional[str]):
        """Finds which of our listings sold an order line, and its product.
        1. The store's own listing id (eBay item number, Walmart SKU).
        2. The SKU (we list under our product SKU), ignoring case and spaces.
        Any listing status counts: the last unit selling usually pauses the
        listing before the order is downloaded."""
        from app.models.listing import Listing
        product, listing = None, None
        ref = (listing_ref or "").strip()
        if ref and marketplace_id:
            listing = self.db.query(Listing).filter(
                Listing.marketplace_id == marketplace_id, Listing.external_listing_id == ref
            ).first()
            product = listing.product if listing else None
        clean_sku = (sku or "").strip()
        if not product and clean_sku:
            product = (
                self.db.query(Product).filter(Product.sku == clean_sku).first()
                or self.db.query(Product).filter(func.lower(Product.sku) == clean_sku.lower()).first()
            )
        if product and not listing and marketplace_id:
            candidates = self.db.query(Listing).filter(
                Listing.product_id == product.id, Listing.marketplace_id == marketplace_id
            ).all()
            listing = next((l for l in candidates if l.status == "ACTIVE"), candidates[0] if candidates else None)
        return product, listing

    def link_item_to_product(self, order_id: int, item_id: int, sku: str) -> Order:
        order = self._get_order(order_id)
        item = next((i for i in order.items if i.id == item_id), None)
        if not item:
            raise ValueError("That item is not part of this order.")
        if item.status == "ORDERED":
            raise ValueError("This item has already been put on a purchase order.")
        product = self.db.query(Product).filter(Product.sku == sku.strip()).first()
        if not product:
            raise ValueError(f"No catalog product has the SKU '{sku.strip()}'. "
                             "Search the Catalog page for the right SKU.")
        item.product_id = product.id
        _, listing = self.match_listing(order.marketplace_id, product.sku, None)
        item.listing_id = listing.id if listing else None
        item.status = "PENDING"
        item.routing_note = None
        item.supplier_id = None
        item.supplier_cost = None
        item.shipping_cost = None
        if order.status == "ROUTED" and not any(i.status == "ROUTED" for i in order.items):
            order.status = "PENDING_ROUTING"
        self._add_event(order.id, "ITEM_LINKED", {"item": item.title, "sku": product.sku})
        self.db.commit()
        return order

    def mark_delivered(self, order_id: int) -> Order:
        """
        Marks order as delivered. Only valid from SHIPPED — an order that
        was never routed/submitted/shipped has no real delivery to confirm,
        and allowing any status to jump straight to DELIVERED would corrupt
        the lifecycle that profitability/analytics reporting keys off of
        (real bug found 2026-10-09: this had no transition check at all).
        """
        order = self._get_order(order_id)
        if order.status != "SHIPPED":
            raise ValueError(
                f"Cannot mark Order #{order_id} delivered from status {order.status} — "
                "it must be SHIPPED first."
            )
        order.status = "DELIVERED"
        order.delivered_at = datetime.now(timezone.utc)

        for po in order.purchase_orders:
            if po.status == "SHIPPED":
                po.status = "DELIVERED"

        self._add_event(order.id, "DELIVERED", {})
        self.db.commit()
        return order

    def complete_order(self, order_id: int) -> Order:
        """Marks order as completed (post-delivery). Only valid from DELIVERED."""
        order = self._get_order(order_id)
        if order.status != "DELIVERED":
            raise ValueError(
                f"Cannot complete Order #{order_id} from status {order.status} — "
                "it must be DELIVERED first."
            )
        order.status = "COMPLETED"
        self._add_event(order.id, "COMPLETED", {})
        self.db.commit()
        return order

    # ──────────────────────────────────────────────
    # 5. CANCELLATION
    # ──────────────────────────────────────────────

    def cancel_order(self, order_id: int, reason: str = "") -> Order:
        """
        Cancels an order and its associated POs — but only when cancelling
        is actually true. If any PO is already SUBMITTED/CONFIRMED/SHIPPED
        with a real supplier, this system has no way to cancel that real
        order automatically, so marking our own status CANCELLED here would
        be dishonest (the supplier may still be shipping it). In that case
        nothing about the order is touched at all — this raises
        SupplierCancelBlockedError and the caller must surface it as an
        error, never as a plain success. An ErrorLog row is still written
        (so it surfaces on the dashboard/Needs Attention), but that's a
        separate audit record, not a change to the order itself.
        """
        order = self._get_order(order_id)
        if order.status in ("DELIVERED", "COMPLETED"):
            raise ValueError(f"Cannot cancel a {order.status} order")

        blocking_pos = [
            po for po in order.purchase_orders
            if po.status in ("SUBMITTED", "CONFIRMED", "SHIPPED")
        ]

        if blocking_pos:
            for po in blocking_pos:
                self.db.add(ErrorLog(
                    error_type="INVENTORY_MISMATCH",
                    supplier_id=po.supplier_id,
                    message=(
                        f"Cancellation of Order #{order.id} was requested, but PO {po.po_number} "
                        f"(confirmation #{po.supplier_order_id or 'unknown'}) was already "
                        f"{po.status.lower()} with the real supplier. This system cannot cancel "
                        f"a real supplier order automatically — contact the supplier directly, "
                        f"then resolve this order manually."
                    ),
                    status="PENDING",
                ))
            self.db.commit()
            po_list = ", ".join(po.po_number for po in blocking_pos)
            raise SupplierCancelBlockedError(
                f"Order #{order_id} could NOT be cancelled: purchase order(s) {po_list} "
                f"are already placed with the real supplier. Contact the supplier directly "
                f"to stop or return the shipment — this system cannot do that automatically. "
                f"The order's status has not been changed."
            )

        order.status = "CANCELLED"

        for po in order.purchase_orders:
            if po.status not in ("DELIVERED",):
                po.status = "CANCELLED"

        for item in order.items:
            item.status = "PENDING"

        self._add_event(order.id, "CANCELLED", {"reason": reason})
        self.db.commit()
        return order

    def reopen_order(self, order_id: int) -> Order:
        """
        Reverses a CANCELLED order back to its prior working status, for
        cases where cancellation was a mistake or the marketplace order
        turned out to still be valid. Only valid from CANCELLED — a
        CANCEL_FAILED order was never actually cancelled (the real supplier
        order is still in flight), so there's nothing to reopen there; staff
        should resolve it through the normal tracking/delivery flow instead.

        Items keep whatever supplier_id they had before cancellation (never
        cleared by cancel_order), so that's used to tell which items were
        already routed vs. never routed, and route them back accordingly.
        Purchase orders are left CANCELLED as an audit trail — use "Create PO"
        again after reopening to generate fresh ones.
        """
        order = self._get_order(order_id)
        if order.status != "CANCELLED":
            raise ValueError(
                f"Order {order_id} is not cancelled (status: {order.status}) — nothing to reopen."
            )

        any_routed = False
        for item in order.items:
            if item.supplier_id:
                item.status = "ROUTED"
                any_routed = True
            else:
                item.status = "PENDING"

        order.status = "ROUTED" if any_routed else "PENDING_ROUTING"

        self._add_event(order.id, "REOPENED", {})
        self.db.commit()
        return order

    # ──────────────────────────────────────────────
    # 6. STATISTICS
    # ──────────────────────────────────────────────

    def get_stats(self) -> Dict[str, Any]:
        """Returns aggregate order statistics for the dashboard."""
        total = self.db.query(func.count(Order.id)).scalar() or 0
        pending = self.db.query(func.count(Order.id)).filter(Order.status == "PENDING_ROUTING").scalar() or 0
        awaiting = self.db.query(func.count(Order.id)).filter(
            Order.status.in_(["ROUTED", "PO_SUBMITTED"])
        ).scalar() or 0
        shipped = self.db.query(func.count(Order.id)).filter(Order.status == "SHIPPED").scalar() or 0
        delivered = self.db.query(func.count(Order.id)).filter(
            Order.status.in_(["DELIVERED", "COMPLETED"])
        ).scalar() or 0
        cancelled = self.db.query(func.count(Order.id)).filter(Order.status == "CANCELLED").scalar() or 0

        # Revenue last 30 days
        thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)
        revenue_30d = self.db.query(func.sum(Order.order_total)).filter(
            Order.ordered_at >= thirty_days_ago,
            Order.status.notin_(["CANCELLED", "REFUNDED"])
        ).scalar() or Decimal("0")

        # Today's orders
        today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        today_count = self.db.query(func.count(Order.id)).filter(
            Order.created_at >= today_start
        ).scalar() or 0

        # Average order value
        avg_val = Decimal("0")
        if total > 0:
            total_revenue = self.db.query(func.sum(Order.order_total)).filter(
                Order.status.notin_(["CANCELLED", "REFUNDED"])
            ).scalar() or Decimal("0")
            non_cancelled = self.db.query(func.count(Order.id)).filter(
                Order.status.notin_(["CANCELLED", "REFUNDED"])
            ).scalar() or 1
            avg_val = (Decimal(str(total_revenue)) / non_cancelled).quantize(Decimal("0.01"))

        return {
            "total_orders": total,
            "pending_routing": pending,
            "awaiting_shipment": awaiting,
            "shipped": shipped,
            "delivered": delivered,
            "cancelled": cancelled,
            "revenue_30d": revenue_30d,
            "orders_today": today_count,
            "avg_order_value": avg_val,
        }

    # ──────────────────────────────────────────────
    # INTERNAL HELPERS
    # ──────────────────────────────────────────────

    def _get_order(self, order_id: int) -> Order:
        order = self.db.query(Order).filter(Order.id == order_id).first()
        if not order:
            raise ValueError(f"Order {order_id} not found")
        return order

    def _get_adapter(self, marketplace: Marketplace):
        import json
        credentials = {}
        if marketplace.credentials_encrypted:
            try:
                credentials = json.loads(decrypt_credential(marketplace.credentials_encrypted))
            except Exception:
                pass
        from app.adapters.registry import get_marketplace_adapter
        return get_marketplace_adapter(marketplace.adapter_class, credentials=credentials)

    def _add_event(self, order_id: int, event_type: str, details: Dict[str, Any]):
        event = OrderEvent(
            order_id=order_id,
            event_type=event_type,
            details=details,
        )
        self.db.add(event)

    @staticmethod
    def _generate_po_number() -> str:
        """Generates a unique PO number like PO-20260922-A1B2C3."""
        date_part = datetime.now(timezone.utc).strftime("%Y%m%d")
        unique_part = uuid.uuid4().hex[:6].upper()
        return f"PO-{date_part}-{unique_part}"
