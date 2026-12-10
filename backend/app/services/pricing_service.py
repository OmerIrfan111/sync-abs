from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy.orm import Session

from app.models.pricing_rule import PricingRule

CENT = Decimal("0.01")
ZERO = Decimal("0")
DEFAULT_MARKUP = Decimal("1.15")  # used only when no pricing rule exists at all


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


class PricingService:
    """Every selling price in the app comes from here.

    Words used below:
    - landed cost = supplier cost + shipping from the supplier
    - store fee   = the store's % of the sale + its fixed per-order charge
                    (Rules page > Store Fees)
    - profit      = price - store fee - landed cost
    - break-even  = the lowest price with a profit of $0. No price, whether
                    from a rule or typed by staff, is ever below it.
    - MAP         = the manufacturer's minimum advertised price (D&H sends it,
                    plus a UPP price per item). No price is ever below it either.
    """

    def __init__(self, db: Session, preload: bool = False):
        """preload=True reads every pricing rule and store fee once, for pricing
        many products in one go (e.g. a page of the catalog)."""
        self.db = db
        self._rules: Optional[List[PricingRule]] = None
        self._fees: Dict[int, Tuple[Optional[Decimal], Decimal]] = {}
        self._maps: Dict[int, Optional[Decimal]] = {}
        if preload:
            from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
            self._rules = self.db.query(PricingRule).order_by(PricingRule.id.desc()).all()
            for row in self.db.query(MarketplaceFeeSchedule).all():
                self._fees[row.marketplace_id] = (_d(row.fee_percentage), _d(row.fixed_fee))

    # ── Rules ──

    def resolve_rule(
        self,
        product_id: Optional[int] = None,
        marketplace_id: Optional[int] = None
    ) -> Optional[PricingRule]:
        """
        Hierarchical Pricing Rule Resolution (Spec Section 7 & 16), newest first:
        1. Exact match (product_id AND marketplace_id)
        2. Product-specific (product_id only, marketplace_id is null)
        3. Marketplace-specific (marketplace_id only, product_id is null)
        4. Global rule (both product_id and marketplace_id are null)
        """
        levels = []
        if product_id and marketplace_id:
            levels.append((product_id, marketplace_id))
        if product_id:
            levels.append((product_id, None))
        if marketplace_id:
            levels.append((None, marketplace_id))
        levels.append((None, None))

        for pid, mid in levels:
            if self._rules is not None:
                rule = next((r for r in self._rules if r.product_id == pid and r.marketplace_id == mid), None)
            else:
                query = self.db.query(PricingRule)
                query = query.filter(PricingRule.product_id == pid) if pid else query.filter(PricingRule.product_id.is_(None))
                query = query.filter(PricingRule.marketplace_id == mid) if mid else query.filter(PricingRule.marketplace_id.is_(None))
                rule = query.order_by(PricingRule.id.desc()).first()
            if rule:
                return rule
        return None

    # ── Store fees ──

    def _fee_row(self, marketplace_id: Optional[int]) -> Tuple[Optional[Decimal], Decimal]:
        if not marketplace_id:
            return None, ZERO
        if marketplace_id not in self._fees:
            from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
            row = self.db.query(MarketplaceFeeSchedule).filter(
                MarketplaceFeeSchedule.marketplace_id == marketplace_id
            ).first()
            self._fees[marketplace_id] = (_d(row.fee_percentage), _d(row.fixed_fee)) if row else (None, ZERO)
        return self._fees[marketplace_id]

    def marketplace_fee(self, marketplace_id: Optional[int]) -> Optional[Decimal]:
        """The store's commission % (Rules page > Store Fees), or None if not set."""
        return self._fee_row(marketplace_id)[0]

    def fixed_fee(self, marketplace_id: Optional[int]) -> Decimal:
        """The store's fixed charge per order, $0 if not set."""
        return self._fee_row(marketplace_id)[1]

    @staticmethod
    def _keep_share(fee_pct: Optional[Decimal]) -> Decimal:
        """Share of the selling price left after the store's % fee."""
        if fee_pct is None or not (ZERO <= fee_pct < Decimal("95")):
            return Decimal("1")
        return 1 - fee_pct / 100

    def _floor_fee(self, marketplace_id: Optional[int], rule_fee: Optional[Decimal] = None) -> Optional[Decimal]:
        """The % used for the no-loss floor: the store's real fee, or a rule's
        fee if higher. A rule typed with a lower fee can never weaken the floor."""
        store = self.marketplace_fee(marketplace_id)
        candidates = [f for f in (store, rule_fee) if f is not None and f > 0]
        return max(candidates) if candidates else store

    def break_even(self, effective_cost: Decimal, fee_pct: Optional[Decimal], fixed: Decimal = ZERO) -> Decimal:
        """Lowest price that still covers landed cost after the store's fees."""
        return ((_d(effective_cost) + _d(fixed)) / self._keep_share(fee_pct)).quantize(CENT, rounding=ROUND_CEILING)

    def store_fee_amount(self, price: Decimal, marketplace_id: Optional[int]) -> Decimal:
        fee_pct = self.marketplace_fee(marketplace_id) or ZERO
        return (_d(price) * fee_pct / 100 + self.fixed_fee(marketplace_id)).quantize(CENT, rounding=ROUND_HALF_UP)

    def profit_at(self, price: Decimal, effective_cost: Decimal, marketplace_id: Optional[int]) -> Decimal:
        """Profit in dollars after the store's fees and landed cost."""
        return (_d(price) - self.store_fee_amount(price, marketplace_id) - _d(effective_cost)).quantize(CENT, rounding=ROUND_HALF_UP)

    def price_for_profit(self, effective_cost: Decimal, profit: Decimal, marketplace_id: Optional[int]) -> Decimal:
        """The price that earns the same dollar profit at today's cost. A
        negative profit is treated as zero: never list at a loss."""
        keep = self._keep_share(self.marketplace_fee(marketplace_id))
        target = _d(effective_cost) + self.fixed_fee(marketplace_id) + max(_d(profit), ZERO)
        return (target / keep).quantize(CENT, rounding=ROUND_CEILING)

    # ── Manufacturer minimum price (MAP / UPP) ──

    def minimum_advertised_price(self, product_id: Optional[int]) -> Optional[Decimal]:
        """The highest MAP or UPP any supplier reports for this product, or None.
        MAP is set by the manufacturer, so it applies whichever supplier we buy from."""
        if not product_id:
            return None
        if product_id not in self._maps:
            from sqlalchemy import func
            from app.models.supplier_product import SupplierProduct
            row = self.db.query(
                func.max(SupplierProduct.map_price), func.max(SupplierProduct.upp_price)
            ).filter(SupplierProduct.product_id == product_id).first()
            values = [_d(v) for v in (row or ()) if v is not None and _d(v) > 0]
            self._maps[product_id] = max(values) if values else None
        return self._maps[product_id]

    # ── Rule prices ──

    def price_breakdown(
        self,
        cost: Decimal,
        product_id: Optional[int] = None,
        marketplace_id: Optional[int] = None,
        rule_override: Optional[PricingRule] = None,
        shipping_charge: Optional[Decimal] = None,
    ) -> Dict[str, Any]:
        """
        Works out the rule price and explains it (Spec Section 16).
        - FIXED_PROFIT: landed cost + fixed profit
        - PERCENTAGE_MARKUP: landed cost + landed cost * percentage
        - FEE_MARGIN: (landed cost * (1 + margin) + fixed store fee) / (1 - fee %);
          the fee % comes from the rule, or from the store when the rule has none.
        - No rule: 15% markup.
        Then the no-loss floor: never below break-even.
        """
        effective_cost = _d(cost) + _d(shipping_charge)
        fixed = self.fixed_fee(marketplace_id)
        result: Dict[str, Any] = {
            "effective_cost": effective_cost, "rule": None, "rule_type": "DEFAULT_15_PERCENT",
            "rule_text": "No pricing rule: 15% above landed cost", "rule_price": ZERO,
            "fee_percentage": self.marketplace_fee(marketplace_id), "fixed_fee": fixed,
            "break_even": None, "floor_applied": False,
            "map_price": self.minimum_advertised_price(product_id), "map_applied": False, "price": ZERO,
        }
        if effective_cost <= 0:
            return result

        rule = rule_override or self.resolve_rule(product_id, marketplace_id)
        store_fee = self.marketplace_fee(marketplace_id)
        rule_type = (rule.rule_type or "").upper() if rule else "DEFAULT_15_PERCENT"
        rule_fee = None

        if not rule:
            price = effective_cost * DEFAULT_MARKUP
        elif rule_type == "FIXED_PROFIT":
            price = effective_cost + _d(rule.fixed_amount)
            result["rule_text"] = f"Fixed profit: landed cost + ${_d(rule.fixed_amount):.2f}"
        elif rule_type == "PERCENTAGE_MARKUP":
            price = effective_cost * (1 + _d(rule.percentage) / 100)
            result["rule_text"] = f"Markup: landed cost + {_d(rule.percentage).normalize():f}%"
        elif rule_type == "FEE_MARGIN":
            rule_fee = _d(rule.marketplace_fee) if _d(rule.marketplace_fee) > 0 else None
            fee_pct = rule_fee if rule_fee is not None else store_fee
            margin = _d(rule.desired_margin) / 100
            denominator = self._keep_share(fee_pct)
            if denominator <= Decimal("0.05"):
                denominator = Decimal("0.85")  # guard against a fee of ~100%
            price = (effective_cost * (1 + margin) + fixed) / denominator
            result["rule_text"] = (f"Margin: {_d(rule.desired_margin).normalize():f}% on landed cost, "
                                   f"after a {(fee_pct or ZERO).normalize():f}% store fee")
        else:
            price = effective_cost * DEFAULT_MARKUP

        price = price.quantize(CENT, rounding=ROUND_HALF_UP)
        result.update(rule=rule, rule_type=rule_type, rule_price=price)

        # Never a loss: at least landed cost, plus the store's fees when known.
        floor_fee = self._floor_fee(marketplace_id, rule_fee) if marketplace_id else None
        break_even = self.break_even(effective_cost, floor_fee, fixed if marketplace_id else ZERO)
        result["break_even"] = break_even
        if price < break_even:
            price = break_even
            result["floor_applied"] = True

        # Never below the manufacturer's minimum advertised price.
        map_price = result["map_price"]
        if map_price is not None and price < map_price:
            price = map_price
            result["map_applied"] = True

        result["price"] = price
        return result

    def calculate_price(
        self,
        cost: Decimal,
        product_id: Optional[int] = None,
        marketplace_id: Optional[int] = None,
        rule_override: Optional[PricingRule] = None,
        shipping_charge: Optional[Decimal] = None
    ) -> Decimal:
        """Selling price per the pricing rules (see price_breakdown)."""
        return self.price_breakdown(cost, product_id, marketplace_id, rule_override, shipping_charge)["price"]

    def suggest_for_product(self, product, marketplace_id: Optional[int] = None) -> Optional[Decimal]:
        """The price the app would list this product at: the supplier it would
        actually buy from (Spec Section 13), plus that supplier's shipping."""
        from app.services.supplier_selection_service import SupplierSelectionService
        best = SupplierSelectionService(self.db).select_best_supplier(product)
        if not best or not best.cost or best.cost <= 0:
            return None
        return self.calculate_price(best.cost, product.id, marketplace_id, shipping_charge=best.base_shipping_charge)

    def explain(self, price: Decimal, effective_cost: Decimal, marketplace_id: Optional[int],
                product_id: Optional[int] = None) -> Dict[str, Any]:
        """Every amount that makes up a price, for showing to staff."""
        fee_pct = self.marketplace_fee(marketplace_id)
        fixed = self.fixed_fee(marketplace_id)
        pct_amount = (_d(price) * (fee_pct or ZERO) / 100).quantize(CENT, rounding=ROUND_HALF_UP)
        profit = self.profit_at(price, effective_cost, marketplace_id)
        map_price = self.minimum_advertised_price(product_id)
        return {
            "selling_price": float(price),
            "store_fee_percentage": float(fee_pct) if fee_pct is not None else None,
            "store_fee_amount": float(pct_amount),
            "store_fixed_fee": float(fixed),
            "profit": float(profit),
            "profit_percent_of_price": float((profit / _d(price) * 100).quantize(Decimal("0.1"))) if _d(price) > 0 else None,
            "break_even_price": float(self.break_even(effective_cost, fee_pct, fixed)),
            "store_fee_not_set": fee_pct is None,
            "map_price": float(map_price) if map_price is not None else None,
            "below_map": map_price is not None and _d(price) < map_price,
        }
