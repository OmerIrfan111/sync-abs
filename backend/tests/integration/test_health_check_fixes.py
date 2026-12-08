"""Fixes found by the 2026-12-02 whole-system health check of the live app."""
from decimal import Decimal

import pytest
from sqlalchemy.exc import IntegrityError

from app.adapters.marketplaces import mock_ebay
from app.adapters.suppliers.mock_supplier import MockSupplierAdapter
from app.models.error_log import ErrorLog
from app.models.marketplace import Marketplace
from app.models.order import Order
from app.models.supplier import Supplier
from app.services.alerts_service import actionable_alerts
from app.services.order_service import OrderService
from app.services.sync_service import SyncService


def _raw_order(order_id: str) -> dict:
    return {
        "order_id": order_id, "buyer_username": "b", "buyer_name": "B", "shipping_address": {},
        "order_total": Decimal("10.00"), "marketplace_fees": Decimal("1.00"), "currency": "USD", "ordered_at": None,
        "items": [{"item_id": f"i-{order_id}", "sku": "NO-SUCH-SKU", "title": "Thing", "quantity": 1,
                   "unit_price": Decimal("10.00")}],
    }


def test_one_order_that_collides_does_not_lose_the_rest_of_the_batch(db_session, monkeypatch):
    """Live incident: a duplicate-key error on one order left the session broken ('PendingRollbackError')
    and every later order in that run was lost."""
    marketplace = Marketplace(name="eBay Race Test", adapter_class="MockEBayAdapter", is_active=True)
    db_session.add(marketplace)
    db_session.commit()
    monkeypatch.setattr(mock_ebay.MockEBayAdapter, "fetch_orders",
                        lambda self, since_datetime=None: [_raw_order("A-1"), _raw_order("B-2"), _raw_order("C-3")])

    service = OrderService(db_session)
    real_create = service._create_order_from_raw

    def flaky(mkt, raw, mkt_order_id):
        if mkt_order_id == "B-2":
            raise IntegrityError("insert", {}, Exception("duplicate key value violates unique constraint"))
        return real_create(mkt, raw, mkt_order_id)

    monkeypatch.setattr(service, "_create_order_from_raw", flaky)
    created = service.ingest_marketplace_orders(marketplace.id)

    assert {o.marketplace_order_id for o in created} == {"A-1", "C-3"}
    assert {o.marketplace_order_id for o in db_session.query(Order).all()} == {"A-1", "C-3"}


def _failing_supplier(db_session, monkeypatch):
    supplier = Supplier(name="Flaky Dist", adapter_class="MockSupplierAdapter", is_active=True)
    db_session.add(supplier)
    db_session.commit()

    def down(self):
        raise ConnectionError("API error: HTTP Error 503: Service Unavailable")

    monkeypatch.setattr(MockSupplierAdapter, "test_connection", down)
    return supplier


def test_a_supplier_that_keeps_failing_is_one_alert_not_one_per_retry(db_session, monkeypatch):
    """Live incident: 284 identical 'TD SYNNEX 503' alerts flooded the bell."""
    supplier = _failing_supplier(db_session, monkeypatch)
    for _ in range(5):
        with pytest.raises(ConnectionError):
            SyncService(db_session).sync_supplier(supplier.id)

    rows = db_session.query(ErrorLog).filter(ErrorLog.supplier_id == supplier.id).all()
    assert len(rows) == 1 and rows[0].retry_count == 4
    assert actionable_alerts(db_session).count() == 1


def test_old_duplicate_supplier_alerts_collapse_to_the_latest_in_the_bell(db_session):
    supplier = Supplier(name="Old Dups", adapter_class="MockSupplierAdapter", is_active=True)
    db_session.add(supplier)
    db_session.commit()
    for _ in range(6):
        db_session.add(ErrorLog(error_type="SUPPLIER_CONNECTION_ERROR", supplier_id=supplier.id,
                                message="API error: 503", status="FAILED"))
    db_session.commit()
    assert actionable_alerts(db_session).count() == 1


def test_supplier_alerts_clear_themselves_after_a_successful_sync(db_session, monkeypatch):
    supplier = _failing_supplier(db_session, monkeypatch)
    with pytest.raises(ConnectionError):
        SyncService(db_session).sync_supplier(supplier.id)
    assert actionable_alerts(db_session).count() == 1

    monkeypatch.undo()
    assert SyncService(db_session).sync_supplier(supplier.id)["status"] == "SUCCESSFULLY_SYNCHRONIZED"
    assert actionable_alerts(db_session).count() == 0


def test_supplier_test_button_does_not_refuse_when_credentials_live_in_the_environment(client, db_session, monkeypatch):
    """Live finding: the Test button said 'No account credentials' for suppliers that sync fine,
    because it only looked in the database and not at the credentials set in the server environment."""
    from app.adapters.suppliers.ingram_micro import IngramMicroAdapter
    supplier = Supplier(name="Ingram Micro", adapter_class="IngramMicroAdapter", is_active=True)  # no stored credentials
    db_session.add(supplier)
    db_session.commit()
    monkeypatch.setattr(IngramMicroAdapter, "test_connection", lambda self: True)
    res = client.post(f"/api/v1/suppliers/{supplier.id}/test")
    assert res.status_code == 200 and res.json()["success"] is True


def test_supplier_test_button_still_reports_honestly_when_there_are_truly_no_credentials(client, db_session, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "INGRAM_MICRO_CLIENT_ID", "")
    monkeypatch.setattr(settings, "INGRAM_MICRO_CLIENT_SECRET", "")
    supplier = Supplier(name="Ingram Micro", adapter_class="IngramMicroAdapter", is_active=True)
    db_session.add(supplier)
    db_session.commit()
    res = client.post(f"/api/v1/suppliers/{supplier.id}/test")
    assert res.status_code == 400 and "credentials" in res.json()["detail"].lower()
