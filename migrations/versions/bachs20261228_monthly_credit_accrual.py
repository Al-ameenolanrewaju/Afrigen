"""Create Bachs billing tables and monthly credit accrual ledger.

Revision ID: bachs20261228
Revises: ytlf20261225
"""
from alembic import op
import sqlalchemy as sa

revision = "bachs20261228"
down_revision = "ytlf20261225"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("bachs_subscriptions"):
        op.create_table(
            "bachs_subscriptions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("environment", sa.String(length=20), nullable=False, server_default="sandbox"),
            sa.Column("subscription_id", sa.String(length=160), nullable=False, unique=True),
            sa.Column("customer_id", sa.String(length=160), nullable=True),
            sa.Column("product_id", sa.String(length=160), nullable=True),
            sa.Column("plan", sa.String(length=20), nullable=False),
            sa.Column("interval", sa.String(length=10), nullable=False),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="incomplete"),
            sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cancel_at_period_end", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("next_credit_grant_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("provider_updated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        op.create_index("ix_bachs_subscriptions_user_id", "bachs_subscriptions", ["user_id"])
        op.create_index("ix_bachs_subscriptions_environment", "bachs_subscriptions", ["environment"])

    if not inspector.has_table("bachs_webhook_events"):
        op.create_table(
            "bachs_webhook_events",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("event_id", sa.String(length=160), nullable=False, unique=True),
            sa.Column("event_type", sa.String(length=100), nullable=False),
            sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    if not inspector.has_table("bachs_product_cache"):
        op.create_table(
            "bachs_product_cache",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("cache_key", sa.String(length=100), nullable=False, unique=True),
            sa.Column("product_id", sa.String(length=160), nullable=False),
            sa.Column("price_usd", sa.Numeric(12, 2), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )

    inspector = sa.inspect(bind)
    columns = {c["name"] for c in inspector.get_columns("bachs_subscriptions")}
    if "next_credit_grant_at" not in columns:
        op.add_column("bachs_subscriptions", sa.Column("next_credit_grant_at", sa.DateTime(timezone=True), nullable=True))

    if not inspector.has_table("bachs_credit_grants"):
        op.create_table(
            "bachs_credit_grants",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("subscription_id", sa.String(length=160), sa.ForeignKey("bachs_subscriptions.subscription_id"), nullable=False),
            sa.Column("grant_key", sa.String(length=200), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("amount", sa.Integer(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("subscription_id", "grant_key", name="uq_bachs_credit_grant_subscription_key"),
        )
        op.create_index("ix_bachs_credit_grants_subscription_id", "bachs_credit_grants", ["subscription_id"])
        op.create_index("ix_bachs_credit_grants_user_id", "bachs_credit_grants", ["user_id"])


def downgrade():
    op.drop_table("bachs_credit_grants")
    op.drop_table("bachs_product_cache")
    op.drop_table("bachs_webhook_events")
    op.drop_table("bachs_subscriptions")
