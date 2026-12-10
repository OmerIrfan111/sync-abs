from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from app.models.pricing_rule import PricingRule

CENT = Decimal("0.01")
DEFAULT_MARKUP = Decimal("1.15")  # used only when no pricing rule exists at all


class PricingService:
    def __init__(self, db: Session, preload: bool = False):
        """preload=True reads every pricing rule and store fee once, for pricing
        many products in one go (e.g. a page of the catalog)."""
        self.db = db
        self._rules: Optional[List[PricingRule]] = None
        self._fees: Dict[int, Optional[Decimal]] = {}
        if preload:
            from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
            self._rules = self.db.query(PricingRule).order_by(PricingRule.id.desc()).all()
            for row in self.db.query(MarketplaceFeeSchedule).all():
                self._fees[row.marketplace_id] = Decimal(str(row.fee_percentage))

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

    def marketplace_fee(self, marketplace_id: Optional[int]) -> Optional[Decimal]:
        """The store's commission % from its fee schedule (Marketplaces page), if set."""
        if not marketplace_id:
            return None
        if marketplace_id not in self._fees:
            from app.models.marketplace_fee_schedule import MarketplaceFeeSchedule
            row = self.db.query(MarketplaceFeeSchedule).filter(
                MarketplaceFeeSchedule.marketplace_id == marketplace_id
            ).first()
            self._fees[marketplace_id] = Decimal(str(row.fee_percentage)) if row else None
        return self._fees[marketplace_id]

    def price_breakdown(
        self,
        cost: Decimal,
        product_id: Optional[int] = None,
        marketplace_id: Optional[int] = None,
        rule_override: Optional[PricingRule] = None,
        shipping_charge: Optional[Decimal] = None,
    ) -> Dict[str, Any]:
        """
        Works out the selling price and explains how (Spec Section 16).
        effective_cost = supplier cost + shipping charge
        - FIXED_PROFIT: effective_cost + fixed_profit
        - PERCENTAGE_MARKUP: effective_cost + effective_cost * percentage
        - FEE_MARGIN: effective_cost * (1 + margin) / (1 - fee); the fee comes
          from the rule, or from the store's fee schedule when the rule has none.
        - No rule: 15% markup.
        Safety floor: for a specific store with a known fee, the price never
        drops below break-even (what is left after the store's fee still
        covers cost + shipping), whatever the rule says.
        """
        effective_cost = Decimal(str(cost or 0)) + Decimal(str(shipping_charge or 0))
        result: Dict[str, Any] = {
            "effective_cost": effective_cost, "rule": None, "rule_type": "DEFAULT_15_PERCENT",
            "fee_percentage": None, "break_even": None, "floor_applied": False, "price": Decimal("0.00"),
        }
        if effective_cost <= 0:
            return result

        rule = rule_override or self.resolve_rule(product_id, marketplace_id)
        store_fee = self.marketplace_fee(marketplace_id)
        fee_pct = store_fee
        rule_type = (rule.rule_type or "").upper() if rule else "DEFAULT_15_PERCENT"

        if not rule:
            price = effective_cost * DEFAULT_MARKUP
        elif rule_type == "FIXED_PROFIT":
            price = effective_cost + Decimal(str(rule.fixed_amount or 0))
        elif rule_type == "PERCENTAGE_MARKUP":
            price = effective_cost * (1 + Decimal(str(rule.percentage or 0)) / 100)
        elif rule_type == "FEE_MARGIN":
            rule_fee = Decimal(str(rule.marketplace_fee or 0))
            if rule_fee > 0:
                fee_pct = rule_fee
            fee = (fee_pct or Decimal("0")) / 100
            margin = Decimal(str(rule.desired_margin or 0)) / 100
            denominator = 1 - fee
            if denominator <= Decimal("0.05"):
                denominator = Decimal("0.85")  # guard against a fee of ~100%
            price = effective_cost * (1 + margin) / denominator
        else:
            price = effective_cost * DEFAULT_MARKUP

        price = price.quantize(CENT, rounding=ROUND_HALF_UP)
        result.update(rule=rule, rule_type=rule_type, fee_percentage=fee_pct)

        # Never a loss: at least cost + shipping, plus the store's fee when known.
        floor_fee = fee_pct if marketplace_id else None
        break_even = self.break_even(effective_cost, floor_fee)
        result["break_even"] = break_even
        if price < break_even:
            price = break_even
            result["floor_applied"] = True

        result["price"] = price
        return result

    # ── Prices typed by staff ("your price") ──

    @staticmethod
    def _keep_share(fee_pct: Optional[Decimal]) -> Decimal:
        """Share of the selling price left after the store's fee."""
        if fee_pct is None or not (Decimal("0") <= fee_pct < Decimal("95")):
            return Decimal("1")
        return 1 - fee_pct / 100

    def break_even(self, effective_cost: Decimal, fee_pct: Optional[Decimal]) -> Decimal:
        """Lowest price that still covers cost + shipping after the store's fee."""
        return (Decimal(str(effective_cost)) / self._keep_share(fee_pct)).quantize(CENT, rounding=ROUND_CEILING)

    def profit_at(self, price: Decimal, effective_cost: Decimal, marketplace_id: Optional[int]) -> Decimal:
        """Profit in dollars after the store's fee, cost and shipping."""
        keep = self._keep_share(self.marketplace_fee(marketplace_id))
        return (Decimal(str(price)) * keep - Decimal(str(effective_cost))).quantize(CENT, rounding=ROUND_HALF_UP)

    def price_for_profit(self, effective_cost: Decimal, profit: Decimal, marketplace_id: Optional[int]) -> Decimal:
        """The price that earns the same dollar profit at today's cost. A
        negative profit is treated as zero: never list at a loss."""
        keep = self._keep_share(self.marketplace_fee(marketplace_id))
        target = Decimal(str(effective_cost)) + max(Decimal(str(profit or 0)), Decimal("0"))
        return (target / keep).quantize(CENT, rounding=ROUND_CEILING)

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
