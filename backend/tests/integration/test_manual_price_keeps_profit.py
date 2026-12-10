"""A typed price stays and keeps its profit as the cost moves; nothing is ever listed at a loss."""
from decimal import Decimal

import pytest

from app.models.marketplace import Marketplace
from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
from app.models.pricing_rule import PricingRule
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.services.listing_service import ListingService


def _setup(db, fee="10", cost="450.00"):
    supplier = Supplier(name="Keep Profit Supplier", adapter_class="MockSupplierAdapter", is_active=True)
    store = Marketplace(name="Keep Profit Store", adapter_class="MockEBayAdapter", is_active=True)
    product = Product(sku="KP-1", title="Keep Profit Thing", brand="Acme")
    db.add_all([supplier, store, product])
    db.commit()
    db.add(MarketplaceFeeSchedule(marketplace_id=store.id, fee_percentage=Decimal(fee)))
    sp = SupplierProduct(product_id=product.id, supplier_id=supplier.id, supplier_sku="KP-1",
                         cost=Decimal(cost), qty_available=10, base_shipping_charge=Decimal("0.00"),
                         availability_status="ACTIVE")
    db.add(sp)
    db.add(PricingRule(rule_type="PERCENTAGE_MARKUP", percentage=Decimal("20")))
    db.commit()
    return product, store, sp


def _effective(sp):
    return sp.cost + (sp.base_shipping_charge or 0)


def test_typed_price_survives_the_sync_and_follows_cost_with_the_same_profit(db_session):
    product, store, sp = _setup(db_session)
    service = ListingService(db_session)
    listing = service.publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("600.00"))
    db_session.refresh(sp)
    assert listing.price_mode == "MANUAL"
    profit = listing.manual_profit
    assert profit == (Decimal("600.00") * Decimal("0.90") - _effective(sp)).quantize(Decimal("0.01"))

    # The 5-minute check with an unchanged cost leaves the typed price alone.
    service.sync_all_listings_for_product(product.id)
    db_session.refresh(listing)
    assert listing.selling_price == Decimal("600.00")

    # Cost rises by $20: the price rises so the profit after the 10% fee is unchanged.
    sp.cost = sp.cost + Decimal("20.00")
    db_session.commit()
    service.sync_all_listings_for_product(product.id)
    db_session.refresh(listing)
    assert listing.price_mode == "MANUAL"
    after_fee = listing.selling_price * Decimal("0.90") - _effective(sp)
    assert abs(after_fee - profit) <= Decimal("0.01")
    assert listing.selling_price > Decimal("600.00")


def test_typed_price_below_break_even_is_refused(db_session):
    product, store, _ = _setup(db_session, fee="10", cost="450.00")
    with pytest.raises(ValueError, match="would lose money"):
        ListingService(db_session).publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("460.00"))


def test_rule_priced_listing_follows_the_rules_and_never_a_loss(db_session):
    product, store, sp = _setup(db_session, fee="10")
    service = ListingService(db_session)
    listing = service.publish_product_to_marketplace(product.id, store.id)
    assert listing.price_mode is None
    db_session.refresh(sp)
    assert listing.selling_price == (_effective(sp) * Decimal("1.20")).quantize(Decimal("0.01"))

    # A rule that would lose money after the fee is held at break-even.
    rule = db_session.query(PricingRule).first()
    rule.percentage = Decimal("5")
    db_session.commit()
    service.sync_all_listings_for_product(product.id)
    db_session.refresh(listing)
    assert listing.selling_price * Decimal("0.90") >= _effective(sp)


def test_editing_price_on_listings_page_keeps_it_and_use_rule_price_goes_back(client, db_session):
    product, store, sp = _setup(db_session)
    listing = ListingService(db_session).publish_product_to_marketplace(product.id, store.id)

    res = client.put(f"/api/v1/listings/{listing.id}", json={"selling_price": "650.00"})
    assert res.status_code == 200, res.text
    assert res.json()["price_mode"] == "MANUAL" and Decimal(res.json()["selling_price"]) == Decimal("650.00")

    res = client.put(f"/api/v1/listings/{listing.id}", json={"selling_price": "100.00"})
    assert res.status_code == 400 and "lose money" in res.json()["detail"]

    res = client.post(f"/api/v1/listings/{listing.id}/use-rule-price")
    assert res.status_code == 200
    db_session.refresh(listing)
    db_session.refresh(sp)
    assert listing.price_mode is None
    assert listing.selling_price == (_effective(sp) * Decimal("1.20")).quantize(Decimal("0.01"))


def test_republishing_without_a_price_keeps_your_price(db_session):
    product, store, _ = _setup(db_session)
    service = ListingService(db_session)
    service.publish_product_to_marketplace(product.id, store.id, custom_price=Decimal("600.00"))
    listing = service.publish_product_to_marketplace(product.id, store.id, custom_title="New title")
    assert listing.price_mode == "MANUAL" and listing.selling_price == Decimal("600.00")
