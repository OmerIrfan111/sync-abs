"""
Cross-checks that two suppliers (or a marketplace order and our catalog) are
really talking about the same physical product. Distributors reuse barcodes,
share part numbers across brands and sell different pack sizes under one UPC,
so a matching code alone is not proof.

The rules lean towards agreeing: a conflict is only reported on evidence a
person would also call a difference.
"""
import re
from decimal import Decimal
from typing import Dict, List, Optional

COST_RATIO_LIMIT = Decimal("2.5")

_BRAND_ALIASES = {
    "HEWLETTPACKARD": "HP", "HPE": "HPE", "HPI": "HP", "HPINC": "HP",
    "WD": "WESTERNDIGITAL", "MSFT": "MICROSOFT", "LG": "LG", "LGELECTRONICS": "LG",
}
_BRAND_NOISE = {
    "INC", "CORP", "CORPORATION", "LLC", "LTD", "CO", "COMPANY", "USA", "US", "AMERICA",
    "AMERICAS", "ELECTRONICS", "TECHNOLOGY", "TECHNOLOGIES", "SYSTEMS", "INTERNATIONAL",
    "NA", "GROUP", "SOLUTIONS", "COMPUTER", "COMPUTERS", "THE",
}
# Distributor names that appear in the brand field when the real brand is unknown.
_NOT_A_BRAND = {"", "DH", "DANDH", "INGRAMMICRO", "TDSYNNEX", "MALABS", "GENERIC", "UNKNOWN"}
_STOPWORDS = {"the", "and", "for", "with", "new", "of", "in", "a", "an", "to", "by"}
_PACK = re.compile(
    r"\b(?:pack|box|case|set|lot|bundle)\s+of\s+(\d{1,4})\b"
    r"|\b(\d{1,4})\s*[- ]?\s*(?:pack|pk|pcs|pieces|ct|count)\b",
    re.IGNORECASE,
)


def brand_key(brand: Optional[str]) -> str:
    words = [w for w in re.split(r"[^A-Za-z0-9]+", (brand or "").upper()) if w]
    kept = [w for w in words if w not in _BRAND_NOISE] or words
    key = "".join(kept)
    key = _BRAND_ALIASES.get(key, key)
    return "" if key in _NOT_A_BRAND else key


def brands_agree(a: Optional[str], b: Optional[str]) -> bool:
    ka, kb = brand_key(a), brand_key(b)
    if not ka or not kb:
        return True  # nothing to compare
    return ka == kb or ka.startswith(kb) or kb.startswith(ka)


def mpn_key(mpn: Optional[str]) -> str:
    # Drop region/option suffixes such as "#ABA" before comparing.
    return re.sub(r"[^A-Z0-9]", "", (mpn or "").upper().split("#")[0])


def mpns_agree(a: Optional[str], b: Optional[str]) -> Optional[bool]:
    ka, kb = mpn_key(a), mpn_key(b)
    if not ka or not kb:
        return None
    short, long_ = sorted((ka, kb), key=len)
    return short == long_ or (len(short) >= 6 and long_.startswith(short))


def pack_size(title: Optional[str]) -> int:
    match = _PACK.search(title or "")
    return int(match.group(1) or match.group(2)) if match else 1


def _tokens(title: Optional[str]) -> set:
    return {t for t in re.split(r"[^a-z0-9]+", (title or "").lower()) if len(t) > 1 and t not in _STOPWORDS}


def title_similarity(a: Optional[str], b: Optional[str]) -> Optional[float]:
    """Share of the shorter title's words that also appear in the other one."""
    ta, tb = _tokens(a), _tokens(b)
    if len(ta) < 2 or len(tb) < 2:
        return None
    return len(ta & tb) / min(len(ta), len(tb))


def compare(a: Dict, b: Dict) -> List[str]:
    """
    a / b: {"title", "brand", "mpn", "cost"} (any may be missing). Returns
    plain-language reasons the two look like different products; empty = same.
    """
    problems: List[str] = []
    similarity = title_similarity(a.get("title"), b.get("title"))
    same_mpn = mpns_agree(a.get("mpn"), b.get("mpn"))

    size_a, size_b = pack_size(a.get("title")), pack_size(b.get("title"))
    if a.get("title") and b.get("title") and size_a != size_b:
        problems.append(f"Pack size differs: {size_a} vs {size_b}.")

    if not same_mpn:
        unlike = similarity is not None and similarity < 0.34
        if not brands_agree(a.get("brand"), b.get("brand")) and (similarity is None or similarity < 0.6):
            problems.append(f"Brand differs: '{a.get('brand')}' vs '{b.get('brand')}'.")
        elif unlike:
            problems.append(f"Descriptions do not match: '{a.get('title')}' vs '{b.get('title')}'.")

    cost_a, cost_b = a.get("cost"), b.get("cost")
    if cost_a and cost_b:
        low, high = sorted((Decimal(str(cost_a)), Decimal(str(cost_b))))
        if low > 0 and high / low > COST_RATIO_LIMIT and high - low > Decimal("10"):
            problems.append(f"Price differs too much for one product: ${low:.2f} vs ${high:.2f}.")

    return problems


STALE_AFTER_DAYS = 30


def is_stale(supplier_product) -> bool:
    """
    True when the supplier has kept syncing but has not confirmed this item's
    price or stock for a long time. Measured against the supplier's own last
    sync, so a paused or broken sync does not expire everything at once.
    """
    seen = supplier_product.last_seen_at
    supplier = supplier_product.supplier
    synced = supplier.last_synced_at if supplier else None
    if not seen or not synced:
        return False
    return (synced.replace(tzinfo=None) - seen.replace(tzinfo=None)).days > STALE_AFTER_DAYS


def is_usable(supplier_product) -> bool:
    """False for an offer that is flagged as a possible mismatch, or is out of date."""
    return supplier_product.match_status != "conflict" and not is_stale(supplier_product)
