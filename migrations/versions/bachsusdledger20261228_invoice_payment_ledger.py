"""Add a dedicated Bachs USD invoice/payment ledger.

Revision ID: bachsusdledger20261228
Revises: bchpnh20261228
"""
from alembic import op
import sqlalchemy as sa


revision = "bachsusdledger20261228"
down_revision = "bchpnh20261228"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bachs_invoice_payments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("subscription_id", sa.String(length=160), nullable=True),
        sa.Column("environment", sa.String(length=20), nullable=False, server_default="sandbox"),
        sa.Column("invoice_id", sa.String(length=160), nullable=False),
        sa.Column("payment_id", sa.String(length=160), nullable=True),
        sa.Column("event_id", sa.String(length=160), nullable=True),
        sa.Column("customer_id", sa.String(length=160), nullable=True),
        sa.Column("plan", sa.String(length=20), nullable=True),
        sa.Column("interval", sa.String(length=10), nullable=True),
        sa.Column("currency", sa.String(length=3), nullable=False, server_default="USD"),
        sa.Column("amount", sa.Numeric(12, 2), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="paid"),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("environment", "invoice_id", name="uq_bachs_invoice_environment_invoice"),
    )
    op.create_index("ix_bachs_invoice_payments_user_id", "bachs_invoice_payments", ["user_id"])
    op.create_index("ix_bachs_invoice_payments_subscription_id", "bachs_invoice_payments", ["subscription_id"])
    op.create_index("ix_bachs_invoice_payments_payment_id", "bachs_invoice_payments", ["payment_id"])
    op.create_index("ix_bachs_invoice_payments_event_id", "bachs_invoice_payments", ["event_id"])
    op.create_index("ix_bachs_invoice_payments_environment", "bachs_invoice_payments", ["environment"])


def downgrade():
    op.drop_index("ix_bachs_invoice_payments_environment", table_name="bachs_invoice_payments")
    op.drop_index("ix_bachs_invoice_payments_event_id", table_name="bachs_invoice_payments")
    op.drop_index("ix_bachs_invoice_payments_payment_id", table_name="bachs_invoice_payments")
    op.drop_index("ix_bachs_invoice_payments_subscription_id", table_name="bachs_invoice_payments")
    op.drop_index("ix_bachs_invoice_payments_user_id", table_name="bachs_invoice_payments")
    op.drop_table("bachs_invoice_payments")
