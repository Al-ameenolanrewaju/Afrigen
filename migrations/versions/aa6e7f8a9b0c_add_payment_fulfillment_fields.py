"""Add payment fulfilment metadata.

Revision ID: aa6e7f8a9b0c
Revises: z5e6f7a8b9c0
"""
from alembic import op
import sqlalchemy as sa

revision = "aa6e7f8a9b0c"
down_revision = "z5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("payments"):
        return

    columns = {column["name"] for column in inspector.get_columns("payments")}
    additions = (
        ("tier", sa.String(length=50)),
        ("billing_interval", sa.String(length=20)),
        ("subscription_id", sa.Integer()),
        ("verified_at", sa.DateTime()),
        ("status", sa.String(length=30)),
    )
    for name, column_type in additions:
        if name not in columns:
            op.add_column(
                "payments",
                sa.Column(name, column_type, nullable=True),
            )

    # Preserve legacy rows as successful records while new writes set status
    # explicitly after Paystack verification.
    op.execute("UPDATE payments SET status = 'success' WHERE status IS NULL")
    op.alter_column(
        "payments",
        "status",
        existing_type=sa.String(length=30),
        nullable=True,
        server_default="success",
    )


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("payments"):
        return
    columns = {column["name"] for column in inspector.get_columns("payments")}
    for name in ("status", "verified_at", "subscription_id", "billing_interval", "tier"):
        if name in columns:
            op.drop_column("payments", name)
