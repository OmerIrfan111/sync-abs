"""Store fixed per-order fee (e.g. eBay's per-order charge) for break-even and profit

Revision ID: 019_store_fixed_fee
Revises: 018_listing_price_mode
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = '019_store_fixed_fee'
down_revision = '018_listing_price_mode'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("marketplace_fee_schedules", sa.Column("fixed_fee", sa.Numeric(10, 2), nullable=True))


def downgrade():
    op.drop_column("marketplace_fee_schedules", "fixed_fee")
