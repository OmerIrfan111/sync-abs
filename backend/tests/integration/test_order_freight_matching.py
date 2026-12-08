"""Order details, order safety checks, D&H freight, product mismatches and clear errors."""
import io
import urllib.error
from decimal import Decimal
from datetime import datetime, timezone

import pytest

from app.adapters.marketplaces.live_ebay import LiveEBayAdapter
from app.adapters.marketplaces.live_walmart import LiveWalmartAdapter
from app.models.error_log import ErrorLog
from app.models.marketplace import Marketplace
from app.models.order import Order
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.schemas.supplier import NormalizedProduct
from app.services import freight_service, match_review_service, order_checks, product_identity
from app.services.app_settings_service import set_freight_config
from app.services.catalog_service import CatalogService
from app.services.order_service import OrderService

ADDRESS = {"name": "Jo Buyer", "street": "1 Main St", "street2": "Apt 4", "city": "Austin",
           "state": "TX", "zip": "78701", "country": "US", "phone": "5125550100"}


def _ebay_order(**overrides):
    order = {
        "orderId": "11-1", "creationDate": datetime.now(timezone.utc).isoformat(),
        "orderPaymentStatus": "PAID", "orderFulfillmentStatus": "NOT_STARTED",
        "cancelStatus": {"cancelState": "NONE_REQUESTED"},
        "buyer": {"username": "jo"},
        "pricingSummary": {"total": {"value": "115.00", "currency": "USD"},
                           "deliveryCost": {"value": "15.00"}, "priceSubtotal": {"value": "100.00"}},
        "totalMarketplaceFee": {"value": "13.25"},
        "paymentSummary": {"payments": [{"paymentMethod": "EBAY"}]},
        "fulfillmentStartInstructions": [{"shippingStep": {"shipTo": {
            "fullName": "Jo Buyer", "email": "jo@example.com", "primaryPhone": {"phoneNumber": "5125550100"},
            "contactAddress": {"addressLine1": "1 Main St", "addressLine2": "Apt 4", "city": "Austin",
                               "stateOrProvince": "TX", "postalCode": "78701", "countryCode": "US"}}}}],
        "lineItems": [{"lineItemId": "L1", "sku": "SKU-1", "title": "Acme Widget Router", "quantity": 2,
                       "lineItemCost": {"value": "100.00"},
                       "ebayCollectAndRemitTaxes": [{"amount": {"value": "8.25"}}]}],
    }
    order.update(overrides)
    return LiveEBayAdapter(credentials={})._normalize_order(order)


def _marketplace(db, name="eBay checks"):
    marketplace = Marketplace(name=name, adapter_class="MockEBayAdapter", is_active=True)
    db.add(marketplace)
    db.commit()
    return marketplace


def _offer(db, sku="SKU-1", supplier_name="D&H", cost="40.00", title="Acme Widget Router", **fields):
    product = Product(sku=sku, title=title, brand="Acme")
    supplier = db.query(Supplier).filter(Supplier.name == supplier_name).first()
    if not supplier:
        supplier = Supplier(name=supplier_name, adapter_class="MockSupplierAdapter", is_active=True,
                            default_shipping_charge=Decimal("10.00"))
        db.add(supplier)
    db.add(product)
    db.commit()
    sp = SupplierProduct(product_id=product.id, supplier_id=supplier.id, supplier_sku=f"{supplier_name}-{sku}",
                         cost=Decimal(cost), qty_available=20, base_shipping_charge=Decimal("10.00"), **fields)
    db.add(sp)
    db.commit()
    return product, supplier, sp


def _ingest(db, marketplace, raw):
    order = OrderService(db)._create_order_from_raw(marketplace, raw, raw["order_id"])
    db.commit()
    db.refresh(order)
    return order


def test_ebay_order_keeps_fee_address_line_2_contact_and_tax():
    raw = _ebay_order()
    assert raw["marketplace_fees"] == Decimal("13.25")
    assert raw["shipping_address"]["street2"] == "Apt 4"
    assert raw["shipping_address"]["email"] == "jo@example.com"
    assert raw["tax_total"] == Decimal("8.25")
    assert raw["items"][0]["unit_price"] == Decimal("50.00")
    assert raw["marketplace_state"] == "OPEN"


@pytest.mark.parametrize("changes,state", [
    ({"cancelStatus": {"cancelState": "CANCELED"}}, "CANCELLED"),
    ({"orderPaymentStatus": "FULLY_REFUNDED"}, "REFUNDED"),
    ({"cancelStatus": {"cancelState": "IN_PROGRESS"}}, "CANCEL_REQUESTED"),
    ({"orderPaymentStatus": "PENDING"}, "UNPAID"),
    ({"orderFulfillmentStatus": "FULFILLED"}, "SHIPPED"),
])
def test_ebay_order_state(changes, state):
    assert _ebay_order(**changes)["marketplace_state"] == state


def test_walmart_shipped_order_is_reported_as_shipped_with_tax():
    raw = LiveWalmartAdapter(credentials={})._normalize_order({
        "purchaseOrderId": "W1", "shippingInfo": {"postalAddress": {"address2": "Unit 9"}},
        "orderLines": {"orderLine": [{
            "item": {"sku": "A"}, "orderLineQuantity": {"amount": "1"},
            "charges": {"charge": [{"chargeType": "PRODUCT", "chargeAmount": {"amount": 20.0},
                                    "tax": {"taxAmount": {"amount": 1.5}}}]},
            "orderLineStatuses": {"orderLineStatus": [{"status": "Shipped"}]}}]},
    })
    assert raw["marketplace_state"] == "SHIPPED"
    assert raw["tax_total"] == Decimal("1.5")
    assert raw["shipping_address"]["street2"] == "Unit 9"


@pytest.mark.parametrize("changes,status", [
    ({"orderPaymentStatus": "FULLY_REFUNDED"}, "CANCELLED"),
    ({"orderFulfillmentStatus": "FULFILLED"}, "SHIPPED"),
])
def test_finished_marketplace_order_is_never_left_waiting_to_be_ordered(db_session, changes, status):
    order = _ingest(db_session, _marketplace(db_session), _ebay_order(**changes))
    assert order.status == status
    with pytest.raises(ValueError):
        OrderService(db_session).route_order(order.id)


def test_cancellation_after_supplier_order_raises_an_alert(db_session):
    _offer(db_session)
    marketplace = _marketplace(db_session)
    order = _ingest(db_session, marketplace, _ebay_order())
    service = OrderService(db_session)
    service.route_order(order.id)
    po = service.create_purchase_orders(order.id)[0]
    service.submit_purchase_order(po.id, "CONF-1")

    service.apply_marketplace_update(order, _ebay_order(cancelStatus={"cancelState": "CANCELED"}))

    assert order.status != "CANCELLED"
    alert = db_session.query(ErrorLog).filter(ErrorLog.order_id == order.id).first()
    assert "already ordered from the supplier" in alert.message


def test_incomplete_address_blocks_ordering_until_fixed(db_session):
    _offer(db_session)
    raw = _ebay_order()
    raw["shipping_address"] = {**raw["shipping_address"], "city": "", "zip": "12"}
    order = _ingest(db_session, _marketplace(db_session), raw)
    service = OrderService(db_session)
    service.route_order(order.id)
    po = service.create_purchase_orders(order.id)[0]

    with pytest.raises(ValueError) as error:
        service.submit_purchase_order_live(po.id)
    assert "Nothing was sent" in str(error.value) and "city" in str(error.value)

    service.update_shipping_address(order.id, {"city": "Austin", "zip": "78701"})
    assert service.submit_purchase_order_live(po.id).status == "SUBMITTED"
    # A later marketplace refresh must not undo the correction.
    service.apply_marketplace_update(order, raw)
    assert order.shipping_address["city"] == "Austin"


def test_unlinked_item_can_be_linked_and_then_routed(db_session):
    product, _, _ = _offer(db_session, sku="RIGHT-SKU")
    order = _ingest(db_session, _marketplace(db_session), _ebay_order())
    codes = [i["code"] for i in order_checks.check_order(db_session, order)]
    assert "item_not_linked" in codes

    service = OrderService(db_session)
    with pytest.raises(ValueError):
        service.link_item_to_product(order.id, order.items[0].id, "NOPE")
    service.link_item_to_product(order.id, order.items[0].id, "RIGHT-SKU")
    assert service.route_order(order.id).items[0].supplier_id


def test_freight_is_never_guessed_then_uses_rate_then_actual_bill(db_session):
    _, _, sp = _offer(db_session, free_freight_eligible=False, shipping_info={"weight_lbs": 100})
    assert freight_service.freight_for(db_session, sp).amount is None

    set_freight_config(db_session, Decimal("0.80"), Decimal("25"))
    assert freight_service.apply_to_supplier_product(db_session, sp).amount == Decimal("80.00")
    assert sp.base_shipping_charge == Decimal("80.00")

    freight_service.record_billed(db_session, sp, Decimal("96.50"))
    assert freight_service.freight_for(db_session, sp).amount == Decimal("96.50")


def test_free_freight_item_keeps_the_standard_charge(db_session):
    _, _, sp = _offer(db_session, free_freight_eligible=True)
    freight = freight_service.freight_for(db_session, sp)
    assert freight.charged is False and freight.amount == Decimal("10.00")


@pytest.mark.parametrize("a,b,same", [
    ({"title": "HP 410A Black Toner", "brand": "HP I", "mpn": "CF410A#ABA"},
     {"title": "TONER 410A BLK LJ", "brand": "HP Inc.", "mpn": "CF410A"}, True),
    ({"title": "Logitech MX Keys Keyboard", "brand": "Logitech"},
     {"title": "Corsair 16GB DDR5 Memory", "brand": "Corsair"}, False),
    ({"title": "Cat6 patch cable 10-pack", "brand": "Acme", "mpn": "C6"},
     {"title": "Cat6 patch cable", "brand": "Acme", "mpn": "C6"}, False),
    ({"title": "Acme Router X", "brand": "Acme", "cost": 20},
     {"title": "Acme Router X", "brand": "Acme", "cost": 200}, False),
])
def test_product_comparison(a, b, same):
    assert (product_identity.compare(a, b) == []) is same


def _item(sku, title, brand="Acme", mpn=None, upc=None, cost="40"):
    return NormalizedProduct(supplier_sku=sku, title=title, brand=brand, mpn=mpn, upc=upc, cost=Decimal(cost),
                             quantity=5, stock_status="IN_STOCK", images=[], specs={}, shipping_info={},
                             availability_status="ACTIVE")


def test_same_item_number_at_two_suppliers_is_not_merged(db_session):
    first = Supplier(name="Alpha", adapter_class="MockSupplierAdapter", is_active=True)
    second = Supplier(name="Beta", adapter_class="MockSupplierAdapter", is_active=True)
    db_session.add_all([first, second])
    db_session.commit()
    catalog = CatalogService(db_session)

    one, _, _ = catalog.upsert_supplier_product(first, _item("952003", "WilsonPro Plenum Cable", "Wilson"))
    two, _, _ = catalog.upsert_supplier_product(second, _item("952003", "Dell Wireless Mouse", "Dell"))
    again, _, _ = catalog.upsert_supplier_product(second, _item("952003", "Dell Wireless Mouse", "Dell"))

    assert one.id != two.id
    assert again.id == two.id


def test_shared_barcode_with_different_product_is_flagged_and_not_used(db_session):
    first = Supplier(name="Alpha", adapter_class="MockSupplierAdapter", is_active=True)
    second = Supplier(name="Beta", adapter_class="MockSupplierAdapter", is_active=True)
    db_session.add_all([first, second])
    db_session.commit()
    catalog = CatalogService(db_session)
    upc = "810005962698"

    product, _, _ = catalog.upsert_supplier_product(first, _item("A1", "Wilson Plenum Cable 500ft", "Wilson", upc=upc))
    _, wrong, _ = catalog.upsert_supplier_product(
        second, _item("B1", "Dell Wireless Mouse", "Dell", upc=upc, cost="5"))

    assert wrong.match_status == "conflict"
    assert match_review_service.list_conflicts(db_session)[0]["product_id"] == product.id
    from app.services.supplier_selection_service import SupplierSelectionService
    db_session.refresh(product)
    assert SupplierSelectionService(db_session).select_best_supplier(product).supplier_id == first.id

    split = match_review_service.split_off(db_session, wrong.id)
    assert split.id != product.id and split.title == "Dell Wireless Mouse"


def test_supplier_rejection_is_explained_in_plain_words():
    message = order_checks.explain_error(
        ValueError('D&H Order Submission Failed (HTTP 400): {"details":[{"field":"postalCode","issue":"is invalid"}]}'),
        "D&H", ordering=True)
    assert message.startswith("D&H rejected the request (error 400): postalCode: is invalid")
    timeout = order_checks.explain_error(ConnectionError("timed out"), "Ingram Micro", ordering=True)
    assert "check on their website before trying again" in timeout


def test_failed_tracking_push_is_reported_not_hidden(db_session, monkeypatch):
    from app.adapters.marketplaces.mock_ebay import MockEBayAdapter

    def boom(*args, **kwargs):
        raise ConnectionError("timed out")

    monkeypatch.setattr(MockEBayAdapter, "update_tracking", boom)
    order = _ingest(db_session, _marketplace(db_session), _ebay_order())
    result = OrderService(db_session).update_tracking(order.id, "1Z999", "UPS")
    assert "NOT sent to" in result.push_error


def test_failed_order_download_is_an_error_not_zero_orders(db_session, monkeypatch):
    from app.adapters.marketplaces.mock_ebay import MockEBayAdapter

    def boom(*args, **kwargs):
        raise ConnectionError("eBay Orders API error (401): expired")

    monkeypatch.setattr(MockEBayAdapter, "fetch_orders", boom)
    marketplace = _marketplace(db_session)
    with pytest.raises(ConnectionError, match="refused our login"):
        OrderService(db_session).ingest_marketplace_orders(marketplace.id)
    assert db_session.query(ErrorLog).count() == 1


def test_ebay_publish_failure_is_not_reported_as_listed(monkeypatch):
    adapter = LiveEBayAdapter(credentials={})

    def refuse(method, path, payload=None):
        if method == "GET":
            return {"offers": []}
        raise urllib.error.HTTPError(path, 400, "bad", {}, io.BytesIO(b'{"errors":[{"message":"bad category"}]}'))

    monkeypatch.setattr(adapter, "_api", refuse)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(RuntimeError, match="did not publish"):
        adapter._publish_offer_if_possible("SKU-1", Decimal("10"), 1)


def test_order_detail_shows_problems_and_details(client, db_session):
    raw = _ebay_order()
    order = _ingest(db_session, _marketplace(db_session), raw)

    body = client.get(f"/api/v1/orders/{order.id}").json()

    assert body["details"]["money"]["tax"] == "8.25"
    assert body["shipping_address"]["street2"] == "Apt 4"
    assert any(i["code"] == "item_not_linked" and i["fix"] for i in body["issues"])


def test_freight_and_mismatch_endpoints(client):
    saved = client.put("/api/v1/operations/freight", json={"per_lb": "0.75", "minimum": "20"})
    assert saved.status_code == 200 and saved.json()["per_lb"] == "0.75"
    assert client.get("/api/v1/operations/mismatches").json() == {"mismatches": []}
    bad = client.put("/api/v1/operations/freight", json={"per_lb": "-1"})
    assert bad.status_code == 422 and bad.json()["detail"].startswith("Please check what you entered")


def test_walmart_handling_time_applies_to_the_account(client, db_session, monkeypatch):
    sent = {}
    monkeypatch.setattr(LiveWalmartAdapter, "list_all_skus", lambda self: ["A", "B"])
    monkeypatch.setattr(LiveWalmartAdapter, "set_handling_days_bulk",
                        lambda self, skus, days: sent.update(skus=skus, days=days))
    marketplace = Marketplace(name="Walmart handling", adapter_class="LiveWalmartAdapter", is_active=True)
    db_session.add(marketplace)
    db_session.commit()

    response = client.put(f"/api/v1/operations/marketplaces/{marketplace.id}/handling",
                          json={"handling_days": 1, "apply_to_existing": True})

    assert response.status_code == 200 and response.json()["handling_days"] == 1
    assert sent == {"skus": ["A", "B"], "days": 1}


def test_suspiciously_cheap_offer_is_held_back_not_the_expensive_one(db_session):
    product, _, expensive = _offer(db_session, supplier_name="Alpha", cost="6678.60", title="HPE ML350 Server")
    other = Supplier(name="Beta", adapter_class="MockSupplierAdapter", is_active=True)
    db_session.add(other)
    db_session.commit()
    cheap = SupplierProduct(product_id=product.id, supplier_id=other.id, supplier_sku="B", cost=Decimal("689"),
                            qty_available=5)
    db_session.add(cheap)
    db_session.commit()

    match_review_service.scan_price_gaps(db_session)
    assert cheap.match_status == "conflict" and expensive.match_status != "conflict"

    cheap.cost = Decimal("6500")  # the supplier corrects the price
    db_session.commit()
    match_review_service.scan_price_gaps(db_session)
    assert cheap.match_status == "ok"


def test_offer_the_supplier_stopped_confirming_is_not_used(db_session):
    from datetime import datetime, timedelta
    from app.services import product_identity

    now = datetime.utcnow()
    product, _, offer = _offer(db_session, supplier_name="Gamma", cost="689", title="HP EliteBook")
    offer.supplier.last_synced_at = now
    offer.last_seen_at = now - timedelta(days=45)
    db_session.commit()
    assert not product_identity.is_usable(offer)

    # A paused sync must not expire everything: both dates are old together.
    offer.supplier.last_synced_at = offer.last_seen_at
    assert product_identity.is_usable(offer)


def test_publishing_warns_about_freight_and_heavy_flat_rate(db_session):
    product, _, offer = _offer(db_session, supplier_name="Delta", cost="200", title="42U Server Rack")
    offer.shipping_info = {"weight_lbs": 353}
    offer.base_shipping_charge = Decimal("9.99")
    offer.shipping_source = "default"
    db_session.commit()
    result = freight_service.publish_warnings(db_session, product)
    assert result["blocked"] is False and "353 lb" in result["warnings"][0]

    offer.free_freight_eligible = False
    offer.base_shipping_charge = None
    offer.shipping_source = "freight_unknown"
    db_session.commit()
    result = freight_service.publish_warnings(db_session, product)
    assert result["blocked"] is False and "not free freight" in result["warnings"][0]
    assert "leaves freight out" in result["advice"]


def test_saving_a_rule_again_replaces_the_old_one(db_session):
    from app.api.v1.endpoints.rules import create_pricing_rule
    from app.models.pricing_rule import PricingRule
    from app.schemas.rules import PricingRuleCreate
    from app.services.pricing_service import PricingService

    for percentage in ("10", "40"):
        create_pricing_rule(PricingRuleCreate(rule_type="PERCENTAGE_MARKUP", percentage=Decimal(percentage)), db=db_session)
    assert db_session.query(PricingRule).count() == 1
    assert PricingService(db_session).calculate_price(Decimal("100")) == Decimal("140.00")


def test_supplier_flat_rate_does_not_overwrite_typed_or_unknown_freight(db_session):
    from app.api.v1.endpoints.suppliers import update_supplier
    from app.models.user import User
    from app.schemas.supplier import SupplierUpdate

    _, supplier, typed = _offer(db_session, supplier_name="Echo", cost="50", title="Typed")
    typed.base_shipping_charge, typed.shipping_source = Decimal("75"), "manual"
    db_session.commit()
    update_supplier(supplier.id, SupplierUpdate(default_shipping_charge=Decimal("5")), db=db_session,
                    user=User(role="operator", is_superuser=False))
    db_session.refresh(typed)
    assert typed.base_shipping_charge == Decimal("75.00")


def test_tracking_is_refused_on_a_cancelled_order(db_session):
    from app.models.order import Order

    order = Order(marketplace_order_id="X-1", status="CANCELLED", order_total=Decimal("10"))
    db_session.add(order)
    db_session.commit()
    with pytest.raises(ValueError):
        OrderService(db_session).update_tracking(order.id, "1Z", "UPS")
