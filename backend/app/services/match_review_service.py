from decimal import Decimal
from typing import Dict, List, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.product import Product
from app.models.supplier_product import SupplierProduct
from app.services import product_identity


def identity_of(item) -> Dict:
    return {"title": item.title, "brand": item.brand, "mpn": item.mpn, "upc": item.upc or item.ean}


PRICE_PREFIX = "Price check:"


def check_price_gap(db: Session, product_id: int) -> None:
    """
    Flags an offer that is wildly cheaper than another supplier's for the same
    product. Whether it is a wrong match or a wrong price, ordering or pricing
    from it would lose money, so the cheap one is the one held back.
    """
    offers = db.query(SupplierProduct).filter(SupplierProduct.product_id == product_id).all()
    # Offers already rejected on their description say nothing about price.
    comparable = [
        o for o in offers
        if o.cost and o.cost > 0
        and not (o.match_status == "conflict" and not (o.match_issue or "").startswith(PRICE_PREFIX))
    ]
    highest = max(comparable, key=lambda o: o.cost, default=None)
    for offer in comparable:
        gapped = (
            highest.cost / offer.cost > product_identity.COST_RATIO_LIMIT
            and highest.cost - offer.cost > Decimal("10")
        )
        if gapped and offer.match_status != "confirmed":
            other = highest.supplier.name if highest.supplier else "another supplier"
            offer.match_status = "conflict"
            offer.match_issue = (
                f"{PRICE_PREFIX} ${offer.cost:.2f} here against ${highest.cost:.2f} at {other} for the same "
                "product. One of them is a wrong match or a wrong price."
            )
        elif not gapped and offer.match_status == "conflict":
            offer.match_status = "ok"
            offer.match_issue = None


def scan_price_gaps(db: Session) -> int:
    """Re-checks every shared product with a large price gap, and every earlier price flag."""
    gapped = (
        db.query(SupplierProduct.product_id)
        .filter(SupplierProduct.cost > 0)
        .group_by(SupplierProduct.product_id)
        .having(func.count(func.distinct(SupplierProduct.supplier_id)) > 1)
        .having(func.max(SupplierProduct.cost) > func.min(SupplierProduct.cost) * product_identity.COST_RATIO_LIMIT)
    )
    flagged_before = db.query(SupplierProduct.product_id).filter(SupplierProduct.match_issue.like(f"{PRICE_PREFIX}%"))
    ids = {row[0] for row in gapped.all()} | {row[0] for row in flagged_before.all()}
    for product_id in ids:
        check_price_gap(db, product_id)
    db.commit()
    return len(ids)


def evaluate_link(db: Session, product: Product, supplier_product: SupplierProduct) -> None:
    """
    Compares what this supplier says about the item with what every other
    supplier of the same product says, and flags the newer link on a conflict.
    A person's "these are the same" decision is never overturned.
    """
    if supplier_product.match_status == "confirmed" or not supplier_product.supplier_identity:
        return
    mine = supplier_product.supplier_identity
    others = (
        db.query(SupplierProduct)
        .filter(SupplierProduct.product_id == product.id, SupplierProduct.id != supplier_product.id)
        .all()
    )
    # Only a link that arrived after another one can be "the odd one out".
    earlier = [o for o in others if o.id < supplier_product.id]
    problems: List[str] = []
    for other in earlier:
        if other.supplier_identity:
            theirs = other.supplier_identity
        else:
            theirs = {"title": product.title, "brand": product.brand, "mpn": product.mpn}
        for reason in product_identity.compare(theirs, mine):
            name = other.supplier.name if other.supplier else "another supplier"
            problems.append(f"Compared with {name}: {reason}")
    supplier_product.match_status = "conflict" if problems else "ok"
    supplier_product.match_issue = " ".join(problems)[:2000] or None
    db.flush()
    check_price_gap(db, product.id)


def list_conflicts(db: Session, limit: int = 200) -> List[Dict]:
    rows = (
        db.query(SupplierProduct)
        .filter(SupplierProduct.match_status == "conflict")
        .order_by(SupplierProduct.id.desc())
        .limit(limit)
        .all()
    )
    result = []
    for sp in rows:
        product = sp.product
        result.append({
            "supplier_product_id": sp.id,
            "product_id": product.id,
            "product_sku": product.sku,
            "product_title": product.title,
            "issue": sp.match_issue,
            "offers": [
                {
                    "supplier": o.supplier.name if o.supplier else None,
                    "supplier_sku": o.supplier_sku,
                    "title": (o.supplier_identity or {}).get("title") or product.title,
                    "brand": (o.supplier_identity or {}).get("brand") or product.brand,
                    "mpn": (o.supplier_identity or {}).get("mpn") or product.mpn,
                    "cost": str(o.cost),
                    "flagged": o.id == sp.id,
                }
                for o in product.supplier_products
            ],
        })
    return result


def confirm_same(db: Session, supplier_product_id: int) -> SupplierProduct:
    sp = _get(db, supplier_product_id)
    sp.match_status = "confirmed"
    sp.match_issue = None
    db.commit()
    return sp


def split_off(db: Session, supplier_product_id: int) -> Product:
    """These really are different products: give this supplier's item its own catalog entry."""
    sp = _get(db, supplier_product_id)
    old = sp.product
    identity = sp.supplier_identity or {}
    sku = f"{sp.supplier_sku}"
    if db.query(Product).filter(Product.sku == sku).first():
        sku = f"{sp.supplier_sku}-S{sp.supplier_id}"
    product = Product(
        sku=sku,
        # The shared barcode is what caused the wrong match, so it is not copied.
        upc=None,
        ean=None,
        mpn=identity.get("mpn"),
        title=identity.get("title") or old.title,
        brand=identity.get("brand") or old.brand,
        category=old.category,
        description=identity.get("title") or old.title,
        images=[],
        specs_json={"split_from_product_id": old.id},
        is_enabled=True,
    )
    db.add(product)
    db.flush()
    sp.product_id = product.id
    sp.match_status = "ok"
    sp.match_issue = None
    db.commit()
    return product


def _get(db: Session, supplier_product_id: int) -> SupplierProduct:
    sp: Optional[SupplierProduct] = db.query(SupplierProduct).filter(SupplierProduct.id == supplier_product_id).first()
    if not sp:
        raise ValueError(f"Supplier item {supplier_product_id} was not found.")
    return sp
