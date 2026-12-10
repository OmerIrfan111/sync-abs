"""Full price details, fixed store fees, no-loss floor that a rule cannot weaken,
and orders tagged by whether they came from our own listings."""
from decimal import Decimal

from app.models.listing import Listing
from app.models.marketplace import Marketplace
from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
from app.models.order import Order
from app.models.order_item import OrderItem
from app.models.pricing_rule import PricingRule
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.services.order_service import OrderService
from app.services.pricing_service import PricingService


def _store(db, fee="13.25", fixed="0.40", name="eBay Detail"):
    m = Marketplace(name=name, adapter_class="MockEBayAdapter", is_active=True)
    db.add(m)
    db.commit()
    db.add(MarketplaceFeeSchedule(marketplace_id=m.id, fee_percentage=Decimal(fee),
                                  fixed_fee=Decimal(fixed) if fixed else None))
    db.commit()
    return m


def _product(db, sku="PD-1", cost="100.00", shipping="10.00"):
    supplier = db.query(Supplier).filter(Supplier.name == "Detail Supplier").first()
    if not supplier:
        supplier = Supplier(name="Detail Supplier", adapter_class="MockSupplierAdapter", is_active=True)
        db.add(supplier)
    product = Product(sku=sku, title="Detail Thing", brand="Acme")
    db.add(product)
    db.commit()
    db.add(SupplierProduct(product_id=product.id, supplier_id=supplier.id, supplier_sku=sku, cost=Decimal(cost),
                           qty_available=5, base_shipping_charge=Decimal(shipping), availability_status="ACTIVE"))
    db.commit()
    return product


def test_break_even_and_profit_include_the_fixed_per_order_fee(db_session):
    store = _store(db_session)
    pricing = PricingService(db_session)
    # (110 + 0.40) / (1 - 0.1325) = 127.27 rounded up
    assert pricing.break_even(Decimal("110"), Decimal("13.25"), Decimal("0.40")) == Decimal("127.27")
    assert pricing.profit_at(Decimal("127.27"), Decimal("110"), store.id) >= 0
    assert pricing.profit_at(Decimal("127.26"), Decimal("110"), store.id) < Decimal("0.01")


def test_a_rule_with_a_lower_fee_cannot_weaken_the_no_loss_floor(db_session):
    store = _store(db_session, fee="15", fixed=None)
    db_session.add(PricingRule(rule_type="FEE_MARGIN", marketplace_fee=Decimal("2"), desired_margin=Decimal("0")))
    db_session.commit()
    price = PricingService(db_session).calculate_price(Decimal("100"), marketplace_id=store.id)
    assert price * Decimal("0.85") >= Decimal("100")  # covers the store's real 15%


def test_price_details_show_every_amount(client, db_session):
    store = _store(db_session)
    product = _product(db_session)
    db_session.add(PricingRule(rule_type="PERCENTAGE_MARKUP", percentage=Decimal("30")))
    db_session.commit()
    p = client.get(f"/api/v1/rules/preview/{product.id}?marketplace_id={store.id}&price=200").json()["pricing"]
    assert p["supplier_cost"] == 100.0 and p["base_shipping_charge"] == 10.0 and p["effective_cost"] == 110.0
    assert "30" in p["rule_text"] and p["calculated_price"] == 143.0
    d = p["price_details"]
    assert d["store_fee_amount"] == 26.5 and d["store_fixed_fee"] == 0.4
    assert d["profit"] == round(200 - 26.5 - 0.4 - 110, 2)
    assert p["rule_price_details"]["selling_price"] == 143.0


def test_publish_warns_when_the_store_fee_is_not_set(client, db_session):
    store = Marketplace(name="No Fee Store", adapter_class="MockEBayAdapter", is_active=True)
    db_session.add(store)
    db_session.commit()
    product = _product(db_session, sku="PD-NOFEE")
    warnings = client.get(f"/api/v1/operations/products/{product.id}/publish-warnings?marketplace_id={store.id}").json()["warnings"]
    assert any("fee is not set" in w for w in warnings)


def test_fee_schedule_saves_the_fixed_fee(client, db_session, admin_auth_headers):
    store = Marketplace(name="Fee Save Store", adapter_class="MockEBayAdapter", is_active=True)
    db_session.add(store)
    db_session.commit()
    res = client.put(f"/api/v1/marketplaces/{store.id}/fee-schedule",
                     json={"fee_percentage": 13.25, "fixed_fee": 0.4}, headers=admin_auth_headers)
    assert res.status_code == 200, res.text
    got = client.get(f"/api/v1/marketplaces/{store.id}/fee-schedule").json()
    assert Decimal(str(got["fixed_fee"])) == Decimal("0.40")


def test_order_lines_match_our_listing_by_store_item_number_even_when_paused(db_session):
    store = _store(db_session, name="eBay Source")
    product = _product(db_session, sku="PD-SRC")
    listing = Listing(product_id=product.id, marketplace_id=store.id, external_listing_id="1234567890",
                      status="OUT_OF_STOCK", selling_price=Decimal("150"), listed_qty=0)
    db_session.add(listing)
    db_session.commit()
    service = OrderService(db_session)
    found_product, found_listing = service.match_listing(store.id, "something-else", "1234567890")
    assert found_listing.id == listing.id and found_product.id == product.id
    # By SKU, ignoring case, still finds the paused listing.
    found_product, found_listing = service.match_listing(store.id, " pd-src ", None)
    assert found_listing.id == listing.id


def test_orders_are_tagged_and_filtered_by_source(client, db_session):
    store = _store(db_session, name="eBay Tag")
    product = _product(db_session, sku="PD-TAG")
    listing = Listing(product_id=product.id, marketplace_id=store.id, status="ACTIVE",
                      selling_price=Decimal("150"), listed_qty=2)
    db_session.add(listing)
    db_session.commit()
    ours = Order(marketplace_id=store.id, marketplace_order_id="SRC-OURS", status="PENDING_ROUTING", order_total=Decimal("150"))
    other = Order(marketplace_id=store.id, marketplace_order_id="SRC-OTHER", status="PENDING_ROUTING", order_total=Decimal("20"))
    db_session.add_all([ours, other])
    db_session.commit()
    db_session.add_all([
        OrderItem(order_id=ours.id, product_id=product.id, listing_id=listing.id, sku="PD-TAG", quantity=1, unit_price=Decimal("150")),
        OrderItem(order_id=other.id, sku="UNKNOWN", quantity=1, unit_price=Decimal("20")),
    ])
    db_session.commit()

    by_id = {o["marketplace_order_id"]: o for o in client.get("/api/v1/orders").json()["orders"]}
    assert by_id["SRC-OURS"]["source"] == "OUR_LISTINGS"
    assert by_id["SRC-OTHER"]["source"] == "NOT_LISTED"
    assert {o["marketplace_order_id"] for o in client.get("/api/v1/orders?source=ours").json()["orders"]} == {"SRC-OURS"}
    assert "SRC-OTHER" in {o["marketplace_order_id"] for o in client.get("/api/v1/orders?source=other").json()["orders"]}
    item = client.get(f"/api/v1/orders/{ours.id}").json()["items"][0]
    assert item["listing_price"] is not None and item["listing_price_mode"] == "RULE"
