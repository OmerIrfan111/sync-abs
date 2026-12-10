"""
Everything that can stop an order reaching a supplier, said in plain words with
what to do about it. Used by the order page, manual ordering and automatic
ordering, so all three give the same answer.

Each problem is {"code", "level": "stop"|"warning", "problem", "fix"}.
"""
import json
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from app.models.order import Order
from app.models.supplier_product import SupplierProduct
from app.services import freight_service, product_identity

STOP = "stop"
WARNING = "warning"
# Warnings a person may judge, but automatic ordering must not.
AUTO_HOLD_WARNINGS = {"po_box", "title_mismatch", "freight_unknown", "old_order"}
OLD_ORDER_DAYS = 3

_PO_BOX = re.compile(r"\b(p\.?\s*o\.?\s*box|post office box)\b", re.IGNORECASE)
_US_ZIP = re.compile(r"^\d{5}(-?\d{4})?$")

_STATE_PROBLEMS = {
    "CANCELLED": "This order was cancelled on the marketplace.",
    "REFUNDED": "The buyer has been fully refunded.",
    "CANCEL_REQUESTED": "The buyer has asked to cancel this order.",
    "UNPAID": "The buyer's payment has not gone through yet.",
    "SHIPPED": "The marketplace says this order has already been shipped.",
}


def _issue(code: str, level: str, problem: str, fix: str) -> Dict[str, str]:
    return {"code": code, "level": level, "problem": problem, "fix": fix}


def address_issues(address: Optional[Dict]) -> List[Dict[str, str]]:
    address = address or {}
    issues: List[Dict[str, str]] = []
    fix = "Open the order and use 'Edit address' (check the marketplace order or message the buyer)."
    zip_code = str(address.get("zip") or address.get("postalCode") or "").strip()
    country = str(address.get("country") or "US").strip().upper()
    required = [("name", "recipient name"), ("street", "street address"), ("city", "city")]
    missing = [label for key, label in required if not str(address.get(key) or "").strip()]
    if not str(address.get("state") or address.get("region") or "").strip():
        missing.append("state")
    if not zip_code:
        missing.append("ZIP code")
    if missing:
        issues.append(_issue("address_incomplete", STOP,
                             f"The delivery address is missing: {', '.join(missing)}.", fix))
    if country not in ("US", "USA"):
        issues.append(_issue("address_not_us", STOP,
                             f"The delivery country is {country}. The supplier accounts only ship within the US.",
                             "Cancel the order on the marketplace, or arrange this shipment yourself."))
    elif zip_code and not _US_ZIP.match(zip_code):
        issues.append(_issue("address_bad_zip", STOP, f"'{zip_code}' is not a valid US ZIP code.", fix))
    street = f"{address.get('street') or ''} {address.get('street2') or ''}"
    if _PO_BOX.search(street):
        issues.append(_issue("po_box", WARNING,
                             "The address is a PO Box. UPS and FedEx often cannot deliver to PO Boxes.",
                             "Ask the buyer for a street address before ordering."))
    if not str(address.get("phone") or "").strip():
        issues.append(_issue("no_phone", WARNING, "There is no phone number for the recipient.",
                             "Add one with 'Edit address' if the carrier or supplier asks for it."))
    return issues


def check_order(db: Session, order: Order) -> List[Dict[str, str]]:
    issues: List[Dict[str, str]] = []

    state_problem = _STATE_PROBLEMS.get(order.marketplace_state or "")
    if state_problem:
        issues.append(_issue(f"marketplace_{order.marketplace_state.lower()}", STOP, state_problem,
                             "Do not order it from a supplier. Check the order on the marketplace."))

    issues.extend(address_issues(order.shipping_address))

    if order.ordered_at:
        age = datetime.now(timezone.utc).replace(tzinfo=None) - order.ordered_at.replace(tzinfo=None)
        if age > timedelta(days=OLD_ORDER_DAYS):
            issues.append(_issue("old_order", WARNING, f"This order is {age.days} days old.",
                                 "Check it was not already sent some other way before ordering."))
    if order.ship_by and order.ship_by.replace(tzinfo=None) < datetime.now(timezone.utc).replace(tzinfo=None):
        issues.append(_issue("late", WARNING,
                             f"The ship-by date ({order.ship_by:%d %b}) has passed.",
                             "Ship it today or message the buyer."))

    if not order.items:
        issues.append(_issue("no_items", STOP, "The marketplace sent this order with no items.",
                             "Check the order on the marketplace."))

    cost = Decimal("0")
    all_costed = bool(order.items)
    for item in order.items:
        name = (item.title or item.sku or f"item {item.id}")[:80]
        if item.quantity < 1:
            issues.append(_issue("bad_quantity", STOP, f"'{name}' has a quantity of {item.quantity}.",
                                 "Check the order on the marketplace."))
        if not item.product_id or not item.product:
            issues.append(_issue("item_not_linked", STOP,
                                 f"'{name}' (SKU {item.sku or 'none'}) is not linked to a catalog product, "
                                 "so no supplier can be chosen.",
                                 "Open the order and use 'Link product' to pick the matching catalog item."))
            all_costed = False
            continue

        similarity = product_identity.title_similarity(item.title, item.product.title)
        if similarity is not None and similarity < 0.2:
            issues.append(_issue("title_mismatch", WARNING,
                                 f"The buyer ordered '{name}' but SKU {item.sku} in the catalog is "
                                 f"'{item.product.title[:80]}'.",
                                 "Confirm these are the same product, or link the correct one."))

        offers = [sp for sp in item.product.supplier_products if sp.availability_status == "ACTIVE"]
        if offers and all(product_identity.is_stale(sp) for sp in offers):
            issues.append(_issue("supplier_stale", STOP,
                                 f"No supplier has confirmed a price or stock for '{name}' in over "
                                 f"{product_identity.STALE_AFTER_DAYS} days.",
                                 "Check availability with the supplier, or cancel the order on the marketplace."))
        elif offers and not any(product_identity.is_usable(sp) for sp in offers):
            issues.append(_issue("supplier_mismatch", STOP,
                                 f"Every supplier listing for '{name}' is flagged as possibly a different product.",
                                 "Review it under Suppliers > Product mismatches."))

        if item.supplier_id:
            sp = db.query(SupplierProduct).filter(
                SupplierProduct.product_id == item.product_id,
                SupplierProduct.supplier_id == item.supplier_id,
            ).first()
            if sp and sp.free_freight_eligible is False:
                freight = freight_service.freight_for(db, sp)
                if freight.source != freight_service.MANUAL:
                    # Only a missing figure holds automatic ordering; an estimate is just flagged.
                    code = "freight_unknown" if freight.amount is None else "freight_not_free"
                    issues.append(_issue(code, WARNING, f"'{name}': {freight.note}",
                                         "Check the freight on D&H's website before ordering."))

        if item.supplier_cost is None:
            all_costed = False
        else:
            cost += item.supplier_cost * item.quantity + (item.shipping_cost or Decimal("0"))

    if all_costed and order.order_total:
        profit = order.order_total - (order.marketplace_fees or Decimal("0")) - cost
        if profit < 0:
            issues.append(_issue("loss", WARNING, f"This order would lose ${-profit:.2f}.",
                                 "Check the supplier cost and your listing price."))
    return issues


def blockers(issues: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [i for i in issues if i["level"] == STOP]


def auto_blockers(issues: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [i for i in issues if i["level"] == STOP or i["code"] in AUTO_HOLD_WARNINGS]


def sentence(issues: List[Dict[str, str]]) -> str:
    return " ".join(f"{i['problem']} What to do: {i['fix']}" for i in issues)


# ── Plain-language supplier / marketplace errors ──

def _reasons_from_body(text: str) -> str:
    start = text.find("{")
    if start < 0:
        return ""
    try:
        body, _ = json.JSONDecoder().raw_decode(text[start:])
    except ValueError:
        return ""
    found: List[str] = []

    def walk(node):
        if isinstance(node, dict):
            field = node.get("field") or node.get("fieldName")
            message = node.get("issue") or node.get("message") or node.get("errorMessage") or node.get("longMessage")
            if isinstance(message, str) and message.strip():
                found.append(f"{field}: {message}" if field else message)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(body)
    return "; ".join(dict.fromkeys(found))[:600]


def explain_error(exc: Exception, who: str, ordering: bool = False) -> str:
    """Turns a raw API failure into something a non-programmer can act on."""
    text = str(exc)
    match = re.search(r"(?:HTTP(?: Error)?\s*|\()([45]\d\d)\b", text)
    code = int(match.group(1)) if match else None
    reasons = _reasons_from_body(text)
    check_first = (f" The order may or may not have reached {who}: check on their website before trying again."
                   if ordering else "")

    if code in (401, 403):
        message = f"{who} refused our login. An administrator needs to check or renew the {who} connection."
    elif code == 429:
        message = f"{who} is receiving too many requests. Wait a few minutes and try again."
    elif code and code >= 500:
        message = f"{who}'s system is having problems (error {code}). Try again later.{check_first}"
    elif code:
        message = f"{who} rejected the request (error {code}): {reasons or text[:400]}"
    elif re.search(r"timed? ?out|connection|unreachable|refused|reset|getaddrinfo|urlopen", text, re.IGNORECASE):
        message = f"Could not reach {who}.{check_first or ' Check again in a few minutes.'}"
    else:
        return text[:600]
    return f"{message} (Technical detail: {text[:300]})"


def describe_sync_failure(exc: Exception, supplier_name: str) -> str:
    """Short, plain-language alert text for a failed catalog sync. Never
    includes the supplier's raw response (D&H returns whole server stack
    traces, each with a different id)."""
    text = str(exc)
    match = re.search(r"(?:HTTP(?: Error)?\s*|\()([45]\d\d)\b", text)
    code = int(match.group(1)) if match else None
    name_match = re.search(r'"errorName"\s*:\s*"([^"]{1,80})"', text)
    detail = f" ({supplier_name} said: {name_match.group(1)})" if name_match else ""
    retry = " The sync tries again every 5 minutes by itself, so nothing needs doing unless this keeps happening for several hours."
    if code in (401, 403):
        return (f"{supplier_name} refused our login, so its prices and stock are not updating. "
                f"An administrator needs to check or renew the {supplier_name} connection on the Suppliers page.")
    if code == 429:
        return f"{supplier_name} is limiting how often we can ask for data.{retry}"
    if code and code >= 500:
        return f"{supplier_name}'s own system had a problem (error {code}){detail}, so prices and stock were not updated this time.{retry}"
    if code:
        return f"{supplier_name} rejected our request (error {code}){detail}, so prices and stock were not updated.{retry}"
    if re.search(r"timed? ?out|connection|unreachable|refused|reset|getaddrinfo|urlopen", text, re.IGNORECASE):
        return f"Could not reach {supplier_name}, so prices and stock were not updated this time.{retry}"
    return f"Updating prices and stock from {supplier_name} failed: {text[:200]}"
