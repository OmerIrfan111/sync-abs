"""Order details/tax, freight facts, handling time, supplier match review

Revision ID: 017_order_freight_match
Revises: 016_error_log_order_id
Create Date: 2026-12-08
"""
from alembic import op
import sqlalchemy as sa

revision = '017_order_freight_match'
down_revision = '016_error_log_order_id'
branch_labels = None
depends_on = None

COLUMNS = [
    ("orders", sa.Column("details", sa.JSON(), nullable=True)),
    ("orders", sa.Column("marketplace_state", sa.String(30), nullable=True)),
    ("orders", sa.Column("ship_by", sa.DateTime(), nullable=True)),
    ("orders", sa.Column("tax_total", sa.Numeric(10, 2), nullable=True)),
    ("purchase_orders", sa.Column("actual_freight", sa.Numeric(10, 2), nullable=True)),
    ("purchase_orders", sa.Column("actual_tax", sa.Numeric(10, 2), nullable=True)),
    ("supplier_products", sa.Column("free_freight_eligible", sa.Boolean(), nullable=True)),
    ("supplier_products", sa.Column("freight_checked_at", sa.DateTime(), nullable=True)),
    ("supplier_products", sa.Column("supplier_identity", sa.JSON(), nullable=True)),
    ("supplier_products", sa.Column("match_status", sa.String(20), nullable=True)),
    ("supplier_products", sa.Column("match_issue", sa.Text(), nullable=True)),
    ("marketplaces", sa.Column("handling_days", sa.Integer(), nullable=True)),
    ("marketplaces", sa.Column("fulfillment_policy_id", sa.String(60), nullable=True)),
    ("listings", sa.Column("handling_days", sa.Integer(), nullable=True)),
]


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    for table, column in COLUMNS:
        if column.name not in [c["name"] for c in insp.get_columns(table)]:
            op.add_column(table, column)


def downgrade() -> None:
    for table, column in reversed(COLUMNS):
        op.drop_column(table, column.name)
