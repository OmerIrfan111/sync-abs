from sqlalchemy import Column, Integer, String, Numeric, DateTime, ForeignKey, Text
from sqlalchemy.orm import relationship
from app.core.database import Base
from app.models.base import TimestampMixin

class Listing(Base, TimestampMixin):
    __tablename__ = "listings"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    marketplace_id = Column(Integer, ForeignKey("marketplaces.id", ondelete="CASCADE"), nullable=False, index=True)
    external_listing_id = Column(String(100), nullable=True, index=True)
    status = Column(String(50), default="PENDING", nullable=False) # PENDING, ACTIVE, PAUSED, WITHDRAWN, ERROR
    selling_price = Column(Numeric(10, 2), nullable=False)
    listed_qty = Column(Integer, default=0, nullable=False)
    handling_days = Column(Integer, nullable=True)  # overrides the marketplace default
    # "MANUAL" = staff typed this price: it keeps their profit (after the store
    # fee) as the supplier cost moves, never below break-even. Anything else
    # (NULL/"RULE") = priced by the pricing rules.
    price_mode = Column(String(10), nullable=True)
    manual_profit = Column(Numeric(10, 2), nullable=True)
    last_updated_at = Column(DateTime, nullable=True)
    # What the store itself says, checked regularly: a store can stop showing
    # an item after it was listed (Walmart's pricing rule, for one).
    # store_status: "LIVE", "NOT_LIVE" or "NOT_FOUND"; store_problem: why, in words.
    store_status = Column(String(30), nullable=True)
    store_problem = Column(Text, nullable=True)
    store_checked_at = Column(DateTime, nullable=True)

    product = relationship("Product", back_populates="listings")
    marketplace = relationship("Marketplace", back_populates="listings")
