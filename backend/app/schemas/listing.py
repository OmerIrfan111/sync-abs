from typing import Optional, List
from datetime import datetime
from decimal import Decimal
from pydantic import BaseModel, Field, ConfigDict

class ListingBase(BaseModel):
    product_id: int
    marketplace_id: int
    selling_price: Decimal = Field(..., ge=0)
    listed_qty: int = Field(0, ge=0)

class ListingCreate(ListingBase):
    pass

class ListingPublishRequest(BaseModel):
    product_id: int
    marketplace_id: int
    custom_price: Optional[Decimal] = Field(None, gt=0)
    custom_qty: Optional[int] = Field(None, ge=0)
    custom_title: Optional[str] = None
    custom_description: Optional[str] = None
    custom_image_url: Optional[str] = None
    custom_weight_lbs: Optional[Decimal] = Field(None, gt=0)
    allow_unknown_freight: bool = False  # staff accepted the "not free freight" warning

class ListingUpdate(BaseModel):
    selling_price: Optional[Decimal] = Field(None, gt=0)
    listed_qty: Optional[int] = Field(None, ge=0)
    status: Optional[str] = Field(None, pattern=r"^(ACTIVE|PAUSED|WITHDRAWN|UNAVAILABLE|OUT_OF_STOCK)$")

class ListingResponse(BaseModel):
    id: int
    product_id: int
    product_sku: Optional[str] = None
    product_title: Optional[str] = None
    marketplace_id: int
    marketplace_name: Optional[str] = None
    external_listing_id: Optional[str] = None
    status: str
    selling_price: Decimal
    price_mode: str = "RULE"  # "MANUAL" = a price staff typed, kept at the same profit
    manual_profit: Optional[Decimal] = None
    # What the store itself shows (checked regularly): LIVE, NOT_LIVE or NOT_FOUND.
    store_status: Optional[str] = None
    store_problem: Optional[str] = None
    store_checked_at: Optional[datetime] = None
    listed_qty: int
    handling_days: Optional[int] = None
    last_updated_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime
    model_config = ConfigDict(from_attributes=True)

class PaginatedListingsResponse(BaseModel):
    items: List[ListingResponse]
    total: int
    page: int
    page_size: int
    total_pages: int
