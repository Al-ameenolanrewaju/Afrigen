"""Add persistent Bachs monthly credit accrual ledger.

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
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("bachs_subscriptions"):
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
    with op.batch_alter_table("bachs_subscriptions") as batch:
        batch.drop_column("next_credit_grant_at")
