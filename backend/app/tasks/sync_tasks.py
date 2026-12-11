import logging
from app.tasks.celery_app import celery_app
from app.core.database import SessionLocal
from app.services.app_settings_service import get_auto_order_config
from app.models.supplier import Supplier
from app.services.sync_service import SyncService

logger = logging.getLogger(__name__)

@celery_app.task(bind=True, max_retries=3, default_retry_delay=60)
def sync_supplier_task(self, supplier_id: int):
    """
    Celery task to sync a single supplier asynchronously.
    """
    # Two overlapping syncs of one supplier read the same cursor and race to
    # insert the same new products (unique-key violations on products.sku).
    # Skip instead of racing; the lock expires on its own if a worker dies.
    from app.services.listing_service import get_redis_client
    redis_client = get_redis_client()
    lock = None
    if redis_client:
        lock = redis_client.lock(f"sync:lock:supplier:{supplier_id}", timeout=1800)
        if not lock.acquire(blocking=False):
            logger.info(f"Supplier {supplier_id} sync already running, skipping this run.")
            return {"status": "SKIPPED_ALREADY_RUNNING", "supplier_id": supplier_id}

    db = SessionLocal()
    try:
        service = SyncService(db)
        result = service.sync_supplier(supplier_id)
        logger.info(f"Supplier sync finished for ID {supplier_id}: {result}")
        return result
    except Exception as exc:
        logger.error(f"Error syncing supplier {supplier_id}: {exc}")
        # Exponential backoff retry
        raise self.retry(exc=exc, countdown=2 ** self.request.retries * 30)
    finally:
        db.close()
        if lock:
            try:
                lock.release()
            except Exception:
                pass

@celery_app.task
def sync_all_suppliers_task():
    """
    Periodic task to trigger synchronization for all active suppliers.
    """
    db = SessionLocal()
    try:
        active_suppliers = db.query(Supplier).filter(Supplier.is_active == True).all()
        task_ids = []
        for s in active_suppliers:
            t = sync_supplier_task.delay(s.id)
            task_ids.append(t.id)
        return {"queued_tasks": len(task_ids), "task_ids": task_ids}
    finally:
        db.close()

@celery_app.task(bind=True, max_retries=3, default_retry_delay=30)
def marketplace_push_task(self, product_id: int):
    """
    Celery task: Push updated inventory and price to all active marketplace listings.
    (Spec Section 20 & 31: marketplace_push Calculate quantity and price, update marketplace, retry failures).
    """
    from app.services.listing_service import ListingService
    db = SessionLocal()
    try:
        service = ListingService(db)
        updated_listings = service.sync_all_listings_for_product(product_id)
        logger.info(f"Marketplace push succeeded for Product {product_id}. Updated listings: {len(updated_listings)}")
        return {
            "status": "SUCCESS",
            "product_id": product_id,
            "updated_count": len(updated_listings)
        }
    except Exception as exc:
        logger.error(f"Marketplace push failed for Product {product_id}: {exc}")
        # Exponential backoff retry
        raise self.retry(exc=exc, countdown=2 ** self.request.retries * 15)
    finally:
        db.close()

@celery_app.task
def out_of_stock_monitor_task():
    """
    Safety-net sweep (Spec Section 20): re-applies out-of-stock/reactivation
    logic to every product with at least one non-withdrawn listing. Most OOS
    transitions already happen reactively when a supplier sync detects a
    quantity change (via sync_all_listings_for_product), but this catches
    anything that reactive path could miss — a stale listing whose quantity
    drifted without a detected change event, a manual DB edit, etc.
    """
    from app.models.listing import Listing
    from app.services.listing_service import ListingService

    db = SessionLocal()
    try:
        product_ids = [
            row[0] for row in db.query(Listing.product_id).filter(
                Listing.status.in_(["ACTIVE", "PAUSED", "UNAVAILABLE", "OUT_OF_STOCK"])
            ).distinct().all()
        ]
        service = ListingService(db)
        checked = 0
        for product_id in product_ids:
            try:
                service.sync_all_listings_for_product(product_id)
                checked += 1
            except Exception as exc:
                logger.error(f"Out-of-stock sweep failed for product {product_id}: {exc}")
        logger.info(f"Out-of-stock monitor swept {checked} product(s) with active listings")
        return {"status": "checked", "products_checked": checked}
    finally:
        db.close()

@celery_app.task
def catalog_reconcile_task():
    """
    Daily reconciliation (Spec Section 20): compares internal listing state
    against each active marketplace's actual live state, catching drift
    (price/status changes made directly on the marketplace, listings that
    disappeared, etc.) that wouldn't otherwise be detected.
    """
    from app.models.marketplace import Marketplace
    from app.services.listing_service import ListingService

    db = SessionLocal()
    try:
        service = ListingService(db)
        marketplaces = db.query(Marketplace).filter(Marketplace.is_active == True).all()
        results = []
        for mp in marketplaces:
            try:
                adapter = service.get_adapter_for_marketplace(mp)
                synced_count = service.reconcile_marketplace_listings(mp, adapter)
                results.append({"marketplace": mp.name, "status": "SUCCESS", "synced_count": synced_count})
            except Exception as exc:
                logger.error(f"Catalog reconciliation failed for {mp.name}: {exc}")
                results.append({"marketplace": mp.name, "status": "ERROR", "error": str(exc)})
        logger.info(f"Catalog reconciliation complete for {len(marketplaces)} marketplace(s)")
        return {"status": "reconciled", "results": results}
    finally:
        db.close()

@celery_app.task
def image_backfill_task():
    """
    Periodic task: upgrades a bounded batch of existing products still on a
    generic/unverified fallback photo to a real, title/brand-verified one.
    CatalogService.backfill_product_images() was built as "Feature 4" but
    never called from anywhere until this task — the catalog had been
    showing repeated generic stock photos for every product without a real
    supplier-provided image URL, which this works through incrementally.
    """
    from app.services.catalog_service import CatalogService

    db = SessionLocal()
    try:
        service = CatalogService(db)
        result = service.backfill_product_images(limit=300)
        logger.info(
            f"Image backfill complete: {result['attempted']} attempted, "
            f"{result['matched']} got a real manufacturer photo, "
            f"{result['no_match']} have none available, {result['errors']} to retry"
        )
        return result
    finally:
        db.close()

@celery_app.task
def walmart_match_backfill_task():
    """
    Periodic task: checks a bounded batch of products against Walmart's real
    catalog (CatalogService.backfill_walmart_match_status) so the catalog's
    Walmart-matchability filter stays populated without anyone having to
    trigger the check manually per product.
    """
    from app.services.catalog_service import CatalogService

    db = SessionLocal()
    try:
        service = CatalogService(db)
        result = service.backfill_walmart_match_status(limit=20)
        logger.info(f"Walmart match backfill: {result}")
        return result
    finally:
        db.close()

@celery_app.task
def order_ingestion_task():
    """
    Periodic task: polls all active marketplaces for new orders and ingests them.
    """
    from app.models.marketplace import Marketplace
    from app.services.order_service import OrderService

    db = SessionLocal()
    try:
        service = OrderService(db)
        marketplaces = db.query(Marketplace).filter(Marketplace.is_active == True).all()
        total_ingested = 0
        for mp in marketplaces:
            # A live store with no credentials isn't connected yet; polling it
            # can only fail, and logged an ERROR every 2 minutes for each one.
            if mp.adapter_class.startswith("Live") and not mp.credentials_encrypted:
                continue
            try:
                new_orders = service.ingest_marketplace_orders(mp.id)
                total_ingested += len(new_orders)
            except Exception as exc:
                logger.error(f"Order ingestion failed for marketplace {mp.name}: {exc}")
                continue

            # Only orders created by THIS run are auto-fulfilled, never old
            # ones, and only when AUTO_ORDER_ENABLED is on (see the service
            # for the margin / spending-cap / live-stock checks).
            if new_orders and get_auto_order_config(db).enabled:
                from app.services.auto_fulfillment_service import AutoFulfillmentService
                fulfiller = AutoFulfillmentService(db)
                for new_order in new_orders:
                    try:
                        fulfiller.fulfill_new_order(new_order.id)
                    except Exception as exc:
                        logger.error(f"Auto-fulfillment error for order {new_order.id}: {exc}")
        logger.info(f"Order ingestion task complete: {total_ingested} new order(s) ingested")
        return {"total_new_orders": total_ingested}
    finally:
        db.close()

@celery_app.task
def tracking_sync_task():
    """
    Periodic task, three steps:
    1. Poll each real-supplier PO that's been submitted (has a
       supplier_order_id) but has no tracking number yet, via the supplier's
       own check_shipment_status() API (D&H, Ingram Micro) — auto-discovers
       real tracking instead of requiring a human to check the supplier's
       site and type it in.
    2. Push any tracking number already on a PO (found in step 1, or entered
       manually via the UI) back to the originating marketplace.
    3. Poll each shipped PO for real delivery confirmation (Ingram Micro
       only — see poll_supplier_delivery docstring), marking the order
       DELIVERED once every PO on it has delivered. Without this, orders
       sat at SHIPPED forever with no path forward.
    """
    from app.models.purchase_order import PurchaseOrder
    from app.services.order_service import OrderService

    db = SessionLocal()
    try:
        service = OrderService(db)

        polled_count = service.poll_supplier_tracking()

        pending_pos = db.query(PurchaseOrder).filter(
            PurchaseOrder.status.in_(["SUBMITTED", "CONFIRMED"]),
            PurchaseOrder.tracking_number.isnot(None),
        ).all()

        synced = 0
        for po in pending_pos:
            try:
                service.update_tracking(po.order_id, po.tracking_number, po.carrier, supplier_id=po.supplier_id)
                synced += 1
            except Exception as exc:
                logger.error(f"Tracking sync failed for PO {po.po_number}: {exc}")

        delivered_count = service.poll_supplier_delivery()

        logger.info(
            f"Tracking sync task complete: {polled_count} PO(s) got real tracking from supplier "
            f"polling, {synced} PO(s) pushed to marketplace, {delivered_count} PO(s) confirmed delivered"
        )
        return {"polled_count": polled_count, "synced_count": synced, "delivered_count": delivered_count}
    finally:
        db.close()


@celery_app.task
def reconcile_pending_listings_task():
    """
    Polls real marketplace status for PENDING listings (currently Walmart's
    async MP_ITEM_MATCH feed) so they don't sit at PENDING forever with no
    automatic path to ACTIVE/ERROR — see ListingService.reconcile_pending_async_listings.
    """
    from app.services.listing_service import ListingService

    db = SessionLocal()
    try:
        result = ListingService(db).reconcile_pending_async_listings()
        # And ask each store whether the listings we think are live really are
        # (Walmart can unpublish an item after it was listed).
        result["store_check"] = ListingService(db).check_store_statuses()
        logger.info(f"Pending listing reconciliation: {result}")
        return result
    finally:
        db.close()


@celery_app.task
def backup_health_check_task():
    """Daily: raise an in-app alert if no database backup has completed in 36
    hours (including a backup job that never started), and clear it once one has."""
    from datetime import datetime, timedelta, timezone
    from app.services.alerts_service import BACKUP_PROBLEM, raise_alert, resolve_alerts
    from app.services.app_settings_service import get_backup_status

    db = SessionLocal()
    try:
        status = get_backup_status(db)
        last = status.get("last_backup_at")
        fresh = False
        if last and status.get("status") == "ok":
            try:
                stamp = datetime.fromisoformat(last)
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                fresh = datetime.now(timezone.utc) - stamp < timedelta(hours=36)
            except ValueError:
                fresh = False
        if fresh:
            resolve_alerts(db, BACKUP_PROBLEM)
            return {"backup": "ok"}
        raise_alert(db, BACKUP_PROBLEM, "No database backup has completed in the last 36 hours. Check the backup job in Azure.")
        return {"backup": "overdue"}
    finally:
        db.close()
