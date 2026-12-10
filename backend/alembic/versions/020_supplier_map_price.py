"""Manufacturer minimum advertised price (MAP) and unilateral price (UPP) per supplier offer

Revision ID: 020_supplier_map_price
Revises: 019_store_fixed_fee
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = '020_supplier_map_price'
down_revision = '019_store_fixed_fee'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("supplier_products", sa.Column("map_price", sa.Numeric(10, 2), nullable=True))
    op.add_column("supplier_products", sa.Column("upp_price", sa.Numeric(10, 2), nullable=True))


def downgrade():
    op.drop_column("supplier_products", "upp_price")
    op.drop_column("supplier_products", "map_price")
