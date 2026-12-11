"""Walmart price changes reach Walmart, the app shows when Walmart unpublishes
an item, a refused update is reported (not re-listed), and D&H's catalog is no
longer limited to US-made items."""
import io
import json
import urllib.error
from decimal import Decimal
from unittest.mock import patch

import pytest

from app.adapters.marketplaces.live_walmart import LiveWalmartAdapter
from app.adapters.suppliers.d_and_h import DAndHAdapter
from app.models.error_log import ErrorLog
from app.models.listing import Listing
from app.models.marketplace import Marketplace
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.services.listing_service import ListingService

# The real response Walmart gave for one of our items on 2026-12-11.
UNPUBLISHED_ITEM = {"ItemResponse": [{
    "sku": "QZ99", "publishedStatus": "UNPUBLISHED", "lifecycleStatus": "ACTIVE",
    "unpublishedReasons": {"reason": [
        "This item is unpublished because it violates ||Walmart Marketplace's Pricing Rule@@@"
        "https://marketplacelearn.walmart.com/guides/Catalog%20management/Price%20management/Pricing-rules||, "
        "which prevents price gouging, or other unfair or abusive pricing practices. "
        "Review and update the price to republish the item."]},
    "price": {"currency": "USD", "amount": 129.99},
}]}
PUBLISHED_ITEM = {"ItemResponse": [{"sku": "QZ99", "publishedStatus": "PUBLISHED", "lifecycleStatus": "ACTIVE"}]}


def _walmart():
    return LiveWalmartAdapter(credentials={"client_id": "id", "client_secret": "secret", "environment": "production"})


def test_walmart_unpublished_reason_is_read_in_plain_words():
    with patch.object(LiveWalmartAdapter, "_request", return_value=UNPUBLISHED_ITEM):
        result = _walmart().get_store_status("QZ99")
    assert result["exists"] is True and result["published"] is False
    assert result["problem"].startswith(
        "This item is unpublished because it violates Walmart Marketplace's Pricing Rule, which prevents")
    assert "@@@" not in result["problem"] and "||" not in result["problem"]


def test_walmart_missing_item_is_reported_as_not_found():
    err = urllib.error.HTTPError("u", 404, "Not Found", {}, io.BytesIO(b""))
    with patch.object(LiveWalmartAdapter, "_request", side_effect=err):
        result = _walmart().get_store_status("NOPE")
    assert result["exists"] is False and result["status"] == "NOT_FOUND"


def test_walmart_check_that_cannot_reach_walmart_raises():
    with patch.object(LiveWalmartAdapter, "_request", side_effect=ConnectionError("down")):
        with pytest.raises(ConnectionError):
            _walmart().get_store_status("QZ99")


class _FakeStore:
    def __init__(self, response):
        self.response = response

    def get_store_status(self, sku):
        return self.response


def _listing(db):
    store = Marketplace(name="Walmart", adapter_class="MockEBayAdapter", is_active=True)
    product = Product(sku="QZ99", title="Noise Reduction Headphone", brand="Acme")
    db.add_all([store, product])
    db.commit()
    listing = Listing(product_id=product.id, marketplace_id=store.id, external_listing_id="QZ99",
                      status="ACTIVE", selling_price=Decimal("129.99"), listed_qty=5)
    db.add(listing)
    db.commit()
    return listing


def test_unpublished_listing_is_shown_and_alerted_then_cleared(db_session, client):
    listing = _listing(db_session)
    service = ListingService(db_session)
    with patch.object(LiveWalmartAdapter, "_request", return_value=UNPUBLISHED_ITEM):
        service.check_listing_store_status(listing, _walmart())
    db_session.refresh(listing)
    assert listing.store_status == "NOT_LIVE"
    assert "Pricing Rule" in listing.store_problem
    alert = db_session.query(ErrorLog).filter(ErrorLog.error_type == "LISTING_ERROR").one()
    assert alert.status == "PENDING" and "Lower the price" in alert.message

    res = client.get("/api/v1/listings")
    item = next(i for i in res.json()["items"] if i["id"] == listing.id)
    assert item["store_status"] == "NOT_LIVE" and "Pricing Rule" in item["store_problem"]

    # A second check while still unpublished does not add another alert.
    with patch.object(LiveWalmartAdapter, "_request", return_value=UNPUBLISHED_ITEM):
        service.check_listing_store_status(listing, _walmart())
    assert db_session.query(ErrorLog).filter(ErrorLog.error_type == "LISTING_ERROR").count() == 1

    # Walmart republishes it: the warning and the alert go away.
    with patch.object(LiveWalmartAdapter, "_request", return_value=PUBLISHED_ITEM):
        service.check_listing_store_status(listing, _walmart())
    db_session.refresh(listing)
    assert listing.store_status == "LIVE" and listing.store_problem is None
    db_session.refresh(alert)
    assert alert.status == "RESOLVED"


def test_regular_check_covers_live_listings_and_survives_a_failure(db_session):
    listing = _listing(db_session)
    service = ListingService(db_session)
    with patch.object(ListingService, "get_adapter_for_marketplace",
                      return_value=_FakeStore({"exists": True, "published": False, "status": "UNPUBLISHED",
                                               "problem": "Walmart took it down."})):
        counts = service.check_store_statuses()
    assert counts["not_live"] == 1
    db_session.refresh(listing)
    assert listing.store_problem == "Walmart took it down."

    class Broken:
        def get_store_status(self, sku):
            raise ConnectionError("down")

    with patch.object(ListingService, "get_adapter_for_marketplace", return_value=Broken()):
        counts = service.check_store_statuses()
    assert counts["not_checked"] == 1
    db_session.refresh(listing)
    assert listing.store_problem == "Walmart took it down."  # last real answer kept


def _publishable(db):
    supplier = Supplier(name="Upd Supplier", adapter_class="MockSupplierAdapter", is_active=True)
    store = Marketplace(name="Upd Store", adapter_class="MockEBayAdapter", is_active=True)
    product = Product(sku="UPD-1", title="Update Thing", brand="Acme")
    db.add_all([supplier, store, product])
    db.commit()
    db.add(SupplierProduct(product_id=product.id, supplier_id=supplier.id, supplier_sku="UPD-1",
                           cost=Decimal("40.00"), qty_available=10, base_shipping_charge=Decimal("0"),
                           availability_status="ACTIVE"))
    db.commit()
    return product, store


def test_refused_update_is_reported_and_nothing_changes(db_session):
    product, store = _publishable(db_session)
    service = ListingService(db_session)
    listing = service.publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("99.99"))
    real = service.get_adapter_for_marketplace(store)

    class Refusing(type(real)):
        def update_price(self, *a, **k):
            raise RuntimeError("HTTP Error 400: price rejected")

        def get_store_status(self, sku):
            return {"exists": True, "published": True, "status": "PUBLISHED", "problem": None}

    with patch.object(ListingService, "get_adapter_for_marketplace", return_value=Refusing()):
        with pytest.raises(ValueError, match="did not accept the update"):
            service.publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("89.99"))
    db_session.refresh(listing)
    assert listing.selling_price == Decimal("99.99")


def test_dandh_catalog_is_not_limited_to_us_made_items():
    adapter = DAndHAdapter(credentials={"client_id": "c", "client_secret": "s",
                                        "account_number": "1", "environment": "production"})
    urls = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, *a, **k):
        urls.append(req.full_url)
        return Resp(json.dumps({"elements": [], "hasNext": False}).encode())

    with patch.object(DAndHAdapter, "_get_headers", return_value={}), \
         patch("urllib.request.urlopen", side_effect=fake_urlopen):
        adapter.fetch_catalog()
    assert urls and all("countryOfOrigin" not in u for u in urls)


def test_check_real_status_asks_the_store_for_a_live_listing(db_session, client):
    from app.models.sync_log import SyncLog
    listing = _listing(db_session)
    db_session.add(SyncLog(product_id=listing.product_id, field_changed="walmart_feed_id", new_value="FEED1"))
    db_session.commit()

    class Store:
        def get_feed_status(self, feed_id):
            return {"feedStatus": "PROCESSED", "itemsSucceeded": 1}

        def get_store_status(self, sku):
            return {"exists": True, "published": False, "status": "UNPUBLISHED", "problem": "Pricing Rule."}

    with patch.object(ListingService, "get_adapter_for_marketplace", return_value=Store()):
        res = client.get(f"/api/v1/listings/{listing.id}/real-status")
    assert res.status_code == 200, res.text
    assert res.json()["check_method"] == "store_status"
    db_session.refresh(listing)
    assert listing.store_status == "NOT_LIVE"
