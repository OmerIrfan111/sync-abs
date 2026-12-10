"""Listing price mode: a typed price keeps its profit instead of reverting to rules

Revision ID: 018_listing_price_mode
Revises: 017_order_freight_match
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = '018_listing_price_mode'
down_revision = '017_order_freight_match'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("listings", sa.Column("price_mode", sa.String(10), nullable=True))
    op.add_column("listings", sa.Column("manual_profit", sa.Numeric(10, 2), nullable=True))


def downgrade():
    op.drop_column("listings", "manual_profit")
    op.drop_column("listings", "price_mode")
