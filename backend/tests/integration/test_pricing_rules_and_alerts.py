"""Pricing rules shown and applied consistently; supplier outage alerts in plain language."""
import itertools
from decimal import Decimal

import pytest

from app.adapters.suppliers.mock_supplier import MockSupplierAdapter
from app.models.error_log import ErrorLog
from app.models.marketplace import Marketplace
from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
from app.models.pricing_rule import PricingRule
from app.models.product import Product
from app.models.supplier import Supplier
from app.models.supplier_product import SupplierProduct
from app.services.alerts_service import actionable_alerts
from app.services.pricing_service import PricingService
from app.services.sync_service import SyncService


def _store(db, fee=None, name="Fee Store"):
    m = Marketplace(name=name, adapter_class="MockEBayAdapter", is_active=True)
    db.add(m)
    db.commit()
    if fee is not None:
        db.add(MarketplaceFeeSchedule(marketplace_id=m.id, fee_percentage=Decimal(fee)))
        db.commit()
    return m


def _product(db, cost="100.00", shipping="10.00"):
    supplier = Supplier(name="Price Supplier", adapter_class="MockSupplierAdapter", is_active=True)
    product = Product(sku="PR-1", title="Priced Thing", brand="Acme")
    db.add_all([supplier, product])
    db.commit()
    db.add(SupplierProduct(product_id=product.id, supplier_id=supplier.id, supplier_sku="PR-1",
                           cost=Decimal(cost), qty_available=5, base_shipping_charge=Decimal(shipping)))
    db.commit()
    return product


def test_percentage_rule_never_prices_below_break_even_after_the_store_fee(db_session):
    store = _store(db_session, fee="15")
    db_session.add(PricingRule(rule_type="PERCENTAGE_MARKUP", percentage=Decimal("10")))
    db_session.commit()
    pricing = PricingService(db_session)
    # 10% on $100 would be $110, but 15% of $110 goes to the store: a loss.
    breakdown = pricing.price_breakdown(Decimal("100"), marketplace_id=store.id)
    assert breakdown["floor_applied"] is True
    assert breakdown["price"] == Decimal("117.65")  # 117.65 * 0.85 >= 100
    # No store chosen: the rule applies as written.
    assert pricing.calculate_price(Decimal("100")) == Decimal("110.00")


def test_rule_above_break_even_is_left_alone(db_session):
    store = _store(db_session, fee="10")
    db_session.add(PricingRule(rule_type="PERCENTAGE_MARKUP", percentage=Decimal("30")))
    db_session.commit()
    breakdown = PricingService(db_session).price_breakdown(Decimal("100"), marketplace_id=store.id)
    assert breakdown["price"] == Decimal("130.00") and breakdown["floor_applied"] is False


def test_fee_margin_rule_without_its_own_fee_uses_the_store_fee(db_session):
    store = _store(db_session, fee="20")
    db_session.add(PricingRule(rule_type="FEE_MARGIN", marketplace_fee=Decimal("0"), desired_margin=Decimal("10")))
    db_session.commit()
    # 100 * 1.10 / 0.80
    assert PricingService(db_session).calculate_price(Decimal("100"), marketplace_id=store.id) == Decimal("137.50")


def test_preloaded_rules_resolve_exactly_like_database_lookups(db_session):
    store = _store(db_session)
    product = _product(db_session)
    db_session.add_all([
        PricingRule(rule_type="FIXED_PROFIT", fixed_amount=Decimal("5")),
        PricingRule(rule_type="FIXED_PROFIT", fixed_amount=Decimal("7"), marketplace_id=store.id),
        PricingRule(rule_type="FIXED_PROFIT", fixed_amount=Decimal("9"), product_id=product.id),
    ])
    db_session.commit()
    live, cached = PricingService(db_session), PricingService(db_session, preload=True)
    for pid, mid in itertools.product([None, product.id], [None, store.id]):
        assert live.resolve_rule(pid, mid).id == cached.resolve_rule(pid, mid).id


def test_products_page_shows_the_rule_price_not_a_flat_15_percent(client, db_session):
    product = _product(db_session, cost="100.00", shipping="10.00")
    db_session.add(PricingRule(rule_type="FIXED_PROFIT", fixed_amount=Decimal("25")))
    db_session.commit()
    items = client.get("/api/v1/products?q=PR-1").json()["items"]
    assert Decimal(str(items[0]["suggested_price"])) == Decimal("135.00")  # 100 + 10 shipping + 25
    detail = client.get(f"/api/v1/products/{product.id}").json()
    assert Decimal(str(detail["suggested_price"])) == Decimal("135.00")


def test_store_preview_reports_when_price_was_raised_to_break_even(client, db_session):
    store = _store(db_session, fee="15")
    product = _product(db_session, cost="100.00", shipping="0")
    db_session.add(PricingRule(rule_type="PERCENTAGE_MARKUP", percentage=Decimal("5")))
    db_session.commit()
    pricing = client.get(f"/api/v1/rules/preview/{product.id}?marketplace_id={store.id}").json()["pricing"]
    assert pricing["raised_to_break_even"] is True
    assert pricing["calculated_price"] == 117.65


def test_dh_outage_is_one_short_plain_alert_even_though_each_error_has_a_new_id(db_session, monkeypatch):
    supplier = Supplier(name="D&H", adapter_class="MockSupplierAdapter", is_active=True)
    db_session.add(supplier)
    db_session.commit()
    attempt = itertools.count()

    def down(self):
        raise ValueError(
            'D&H API Error (HTTP 500): { "errorName": "Unexpected Repository Error", '
            f'"debugId": "id-{next(attempt)}", "message": "Microsoft.Data.SqlClient.SqlException '
            '(0x80131904): Execution Timeout Expired. at System.Threading.Tasks..." }'
        )

    monkeypatch.setattr(MockSupplierAdapter, "test_connection", down)
    for _ in range(3):
        with pytest.raises(ValueError):
            SyncService(db_session).sync_supplier(supplier.id)

    rows = db_session.query(ErrorLog).filter(ErrorLog.supplier_id == supplier.id).all()
    assert len(rows) == 1 and rows[0].retry_count == 2
    assert actionable_alerts(db_session).count() == 1
    message = rows[0].message
    assert "error 500" in message and "Unexpected Repository Error" in message
    assert "SqlException" not in message and "debugId" not in message and len(message) < 400
