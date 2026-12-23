"""Add Founding Users YouTube Studio access entitlement.

Revision ID: fnd20261222
Revises: fcyt20261222, z5e6f7a8b9c0, g5b6c7d8e9f0
"""
from alembic import op
import sqlalchemy as sa

revision = "fnd20261222"
down_revision = ("fcyt20261222", "z5e6f7a8b9c0", "g5b6c7d8e9f0", "mktv2_20261211_import_map")
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    user_columns = {column["name"] for column in inspector.get_columns("users")}
    if "youtube_studio_access" not in user_columns:
        op.add_column(
            "users",
            sa.Column("youtube_studio_access", sa.Boolean(), nullable=False, server_default=sa.false()),
        )
    if not inspector.has_table("founding_users_offer"):
        op.create_table(
            "founding_users_offer",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("remaining_slots", sa.Integer(), nullable=False, server_default="100"),
            sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        )
        # Keep the row lockable before the first admin activation so concurrent
        # registrations cannot race against creation of the singleton row.
        op.bulk_insert(
            sa.table(
                "founding_users_offer",
                sa.column("id", sa.Integer()),
                sa.column("active", sa.Boolean()),
                sa.column("remaining_slots", sa.Integer()),
            ),
            [{"id": 1, "active": False, "remaining_slots": 100}],
        )


def downgrade():
    # Keep entitlements and offer state intact on downgrade to avoid revoking access.
    pass
