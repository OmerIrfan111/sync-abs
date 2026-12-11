"""Real store status per listing (e.g. Walmart unpublished it) + restart D&H catalog paging

Revision ID: 021_listing_store_status
Revises: 020_supplier_map_price
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa

revision = '021_listing_store_status'
down_revision = '020_supplier_map_price'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("listings", sa.Column("store_status", sa.String(30), nullable=True))
    op.add_column("listings", sa.Column("store_problem", sa.Text(), nullable=True))
    op.add_column("listings", sa.Column("store_checked_at", sa.DateTime(), nullable=True))
    # The D&H catalog request no longer filters to US-made items; a saved
    # scroll position belongs to the old filtered query, so start over.
    op.execute(
        "UPDATE suppliers SET catalog_sync_cursor = NULL "
        "WHERE adapter_class ILIKE '%dandh%' OR adapter_class ILIKE '%d_and_h%'"
    )


def downgrade():
    op.drop_column("listings", "store_checked_at")
    op.drop_column("listings", "store_problem")
    op.drop_column("listings", "store_status")
