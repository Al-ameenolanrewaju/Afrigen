"""Add payment currency for international Paystack checkout.

Revision ID: aa1b2c3d4e5f
Revises: z5e6f7a8b9c0
"""
from alembic import op
import sqlalchemy as sa

revision = "aa1b2c3d4e5f"
down_revision = "z5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("payments"):
        columns = {column["name"] for column in inspector.get_columns("payments")}
        if "currency" not in columns:
            op.add_column(
                "payments",
                sa.Column("currency", sa.String(length=3), nullable=False, server_default="NGN"),
            )


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("payments"):
        columns = {column["name"] for column in inspector.get_columns("payments")}
        if "currency" in columns:
            op.drop_column("payments", "currency")
