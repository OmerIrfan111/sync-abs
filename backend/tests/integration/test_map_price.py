"""The manufacturer's minimum advertised price (MAP) is saved from D&H and no price goes below it."""
from decimal import Decimal

import pytest

from app.adapters.suppliers.d_and_h import _positive_price
from app.models.marketplace import Marketplace
from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
from app.models.pricing_rule import PricingRule
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.schemas.supplier import NormalizedProduct
from app.services.catalog_service import CatalogService
from app.services.listing_service import ListingService
from app.services.pricing_service import PricingService


def _setup(db, cost="100.00", map_price="150.00", upp_price=None):
    supplier = Supplier(name="MAP Supplier", adapter_class="MockSupplierAdapter", is_active=True)
    store = Marketplace(name="MAP Store", adapter_class="MockEBayAdapter", is_active=True)
    product = Product(sku="MAP-1", title="MAP Thing", brand="Acme")
    db.add_all([supplier, store, product])
    db.commit()
    db.add(MarketplaceFeeSchedule(marketplace_id=store.id, fee_percentage=Decimal("10")))
    sp = SupplierProduct(product_id=product.id, supplier_id=supplier.id, supplier_sku="MAP-1",
                         cost=Decimal(cost), qty_available=10, base_shipping_charge=Decimal("0.00"),
                         availability_status="ACTIVE",
                         map_price=Decimal(map_price) if map_price else None,
                         upp_price=Decimal(upp_price) if upp_price else None)
    db.add(sp)
    db.add(PricingRule(rule_type="PERCENTAGE_MARKUP", percentage=Decimal("20")))  # $120 before MAP
    db.commit()
    return product, store, sp, supplier


def test_dandh_map_values_are_read_correctly():
    assert _positive_price(89.0) == Decimal("89.00")
    assert _positive_price("149.99") == Decimal("149.99")
    assert _positive_price(0.0) is None       # D&H sends 0 when there is no MAP
    assert _positive_price("0.00") is None    # UPP comes back as "0.00" when none
    assert _positive_price(None) is None
    assert _positive_price("n/a") is None


def test_rule_price_is_raised_to_map(db_session):
    product, store, sp, _ = _setup(db_session)
    breakdown = PricingService(db_session).price_breakdown(sp.cost, product.id, store.id, shipping_charge=Decimal("0"))
    assert breakdown["rule_price"] == Decimal("120.00")
    assert breakdown["price"] == Decimal("150.00")
    assert breakdown["map_applied"] is True


def test_rule_price_above_map_is_untouched(db_session):
    product, store, sp, _ = _setup(db_session, map_price="110.00")
    breakdown = PricingService(db_session).price_breakdown(sp.cost, product.id, store.id, shipping_charge=Decimal("0"))
    assert breakdown["price"] == Decimal("120.00") and breakdown["map_applied"] is False


def test_upp_counts_as_a_minimum_too(db_session):
    product, store, sp, _ = _setup(db_session, map_price=None, upp_price="175.00")
    assert PricingService(db_session).minimum_advertised_price(product.id) == Decimal("175.00")
    listing = ListingService(db_session).publish_product_to_marketplace(product.id, store.id)
    assert listing.selling_price == Decimal("175.00")


def test_no_map_means_no_limit(db_session):
    product, store, sp, _ = _setup(db_session, map_price=None)
    assert PricingService(db_session).minimum_advertised_price(product.id) is None
    breakdown = PricingService(db_session).price_breakdown(sp.cost, product.id, store.id, shipping_charge=Decimal("0"))
    assert breakdown["price"] == Decimal("120.00") and breakdown["map_applied"] is False
    assert breakdown["map_price"] is None


def test_typed_price_below_map_is_refused_with_a_clear_message(db_session):
    product, store, _, _ = _setup(db_session)
    with pytest.raises(ValueError, match=r"minimum advertised price \(MAP\) of \$150\.00"):
        ListingService(db_session).publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("140.00"))


def test_editing_a_listing_below_map_is_refused(client, db_session):
    product, store, _, _ = _setup(db_session)
    listing = ListingService(db_session).publish_product_to_marketplace(product.id, store.id)
    res = client.put(f"/api/v1/listings/{listing.id}", json={"selling_price": "130.00"})
    assert res.status_code == 400, res.text
    assert "MAP" in res.text


def test_your_price_never_drops_below_map_when_cost_falls(db_session):
    product, store, sp, _ = _setup(db_session)
    service = ListingService(db_session)
    listing = service.publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("160.00"))
    assert listing.price_mode == "MANUAL"

    # Cost drops by $30: keeping the same profit would mean ~$127, below MAP.
    sp.cost = Decimal("70.00")
    db_session.commit()
    service.sync_all_listings_for_product(product.id)
    db_session.refresh(listing)
    assert listing.selling_price == Decimal("150.00")


def test_sync_saves_and_clears_map(db_session):
    product, store, sp, supplier = _setup(db_session, map_price=None)
    item = dict(supplier_sku="MAP-1", title="MAP Thing", brand="Acme", cost=Decimal("100.00"), quantity=10)
    catalog = CatalogService(db_session)
    catalog.upsert_supplier_product(supplier, NormalizedProduct(**item, map_price=Decimal("199.00")))
    db_session.commit()
    db_session.refresh(sp)
    assert sp.map_price == Decimal("199.00")

    catalog.upsert_supplier_product(supplier, NormalizedProduct(**item))
    db_session.commit()
    db_session.refresh(sp)
    assert sp.map_price is None


def test_preview_shows_map(client, db_session):
    product, store, _, _ = _setup(db_session)
    res = client.get(f"/api/v1/rules/preview/{product.id}?marketplace_id={store.id}&price=140")
    assert res.status_code == 200, res.text
    pricing = res.json()["pricing"]
    assert pricing["map_price"] == 150.0 and pricing["raised_to_map"] is True
    assert pricing["price_details"]["below_map"] is True
    assert pricing["rule_price_details"]["below_map"] is False
