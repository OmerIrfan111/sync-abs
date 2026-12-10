from sqlalchemy import Column, Integer, String, Numeric, DateTime, JSON, ForeignKey, Boolean, Text
from sqlalchemy.orm import relationship
from app.core.database import Base
from app.models.base import TimestampMixin

class SupplierProduct(Base, TimestampMixin):
    __tablename__ = "supplier_products"

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True)
    supplier_id = Column(Integer, ForeignKey("suppliers.id", ondelete="CASCADE"), nullable=False, index=True)
    supplier_sku = Column(String(100), nullable=False, index=True)
    cost = Column(Numeric(10, 2), nullable=False)
    qty_available = Column(Integer, default=0, nullable=False)
    stock_status = Column(String(50), default="IN_STOCK", nullable=False) # IN_STOCK, OUT_OF_STOCK, BACKORDER
    availability_status = Column(String(50), default="ACTIVE", nullable=False) # ACTIVE, DISCONTINUED, UNAVAILABLE
    shipping_info = Column(JSON, default=dict, nullable=False)
    base_shipping_charge = Column(Numeric(10, 2), nullable=True)
    shipping_source = Column(String(50), nullable=True)  # "live", "history"
    shipping_status = Column(String(50), default="valid", nullable=False)  # "valid", "shipping_unknown"
    shipping_updated_at = Column(DateTime, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    # D&H: whether the item ships free (None = not checked / supplier doesn't say)
    free_freight_eligible = Column(Boolean, nullable=True)
    freight_checked_at = Column(DateTime, nullable=True)
    # What THIS supplier calls the item, to cross-check against the others.
    supplier_identity = Column(JSON, nullable=True)
    match_status = Column(String(20), nullable=True)  # None/ok, "conflict", "confirmed"
    match_issue = Column(Text, nullable=True)
    # Lowest price the manufacturer allows us to advertise (D&H sends it in the
    # catalog as minimumAdvertisedPrice; 0 there means no MAP). UPP is D&H's
    # unilateralPricingPolicy price from the item endpoint. None = no limit.
    map_price = Column(Numeric(10, 2), nullable=True)
    upp_price = Column(Numeric(10, 2), nullable=True)

    product = relationship("Product", back_populates="supplier_products")
    supplier = relationship("Supplier", back_populates="supplier_products")
    warehouse_stock = relationship("WarehouseStock", back_populates="supplier_product", cascade="all, delete-orphan")
