"""Products 'Listed / Not listed' filter and the orders date filter."""
from datetime import datetime
from decimal import Decimal

from app.models.listing import Listing
from app.models.marketplace import Marketplace
from app.models.order import Order
from app.models.product import Product


def _store(db):
    m = Marketplace(name="Filter Store", adapter_class="MockEBayAdapter", is_active=True)
    db.add(m)
    db.commit()
    return m


def _skus(res):
    return {p["sku"] for p in res.json()["items"]}


def test_listed_filter_splits_products(client, db_session):
    store = _store(db_session)
    live = Product(sku="L-LIVE", title="Live")
    paused = Product(sku="L-PAUSED", title="Paused")
    withdrawn = Product(sku="L-WD", title="Withdrawn")
    never = Product(sku="L-NEVER", title="Never")
    db_session.add_all([live, paused, withdrawn, never])
    db_session.commit()
    for product, status in ((live, "ACTIVE"), (paused, "PAUSED"), (withdrawn, "WITHDRAWN")):
        db_session.add(Listing(product_id=product.id, marketplace_id=store.id, status=status,
                               selling_price=Decimal("10"), listed_qty=1))
    db_session.commit()

    listed = _skus(client.get("/api/v1/products?listed=true"))
    assert {"L-LIVE", "L-PAUSED"} <= listed
    assert not ({"L-WD", "L-NEVER"} & listed)

    not_listed = _skus(client.get("/api/v1/products?listed=false"))
    assert {"L-WD", "L-NEVER"} <= not_listed
    assert not ({"L-LIVE", "L-PAUSED"} & not_listed)

    assert {"L-LIVE", "L-NEVER"} <= _skus(client.get("/api/v1/products"))


def _order(db, mp_id, when):
    o = Order(marketplace_order_id=mp_id, status="PENDING_ROUTING", order_total=Decimal("10"), ordered_at=when)
    db.add(o)
    db.commit()
    return o


def _ids(res):
    return {o["marketplace_order_id"] for o in res.json()["orders"]}


def test_order_date_filter_is_inclusive_of_both_days(client, db_session):
    _order(db_session, "D-OLD", datetime(2026, 11, 1, 9, 0))
    _order(db_session, "D-START", datetime(2026, 12, 1, 0, 0))
    _order(db_session, "D-END", datetime(2026, 12, 5, 23, 59))
    _order(db_session, "D-NEW", datetime(2026, 12, 6, 0, 1))

    got = _ids(client.get("/api/v1/orders?date_from=2026-12-01&date_to=2026-12-05"))
    assert got == {"D-START", "D-END"}
    assert _ids(client.get("/api/v1/orders?date_from=2026-12-06")) == {"D-NEW"}
    assert _ids(client.get("/api/v1/orders?date_to=2026-11-01")) == {"D-OLD"}


def test_order_date_filter_rejects_backwards_range(client):
    res = client.get("/api/v1/orders?date_from=2026-12-05&date_to=2026-12-01")
    assert res.status_code == 400
    assert "swap" in res.json()["detail"]
