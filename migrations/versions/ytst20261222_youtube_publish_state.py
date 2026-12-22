"""Persist at-most-once YouTube publishing state.

Revision ID: ytst20261222
Revises: fyup20261222
"""
from alembic import op
import sqlalchemy as sa

revision = "ytst20261222"
down_revision = "fyup20261222"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("faceless_youtube_render_jobs")}
    if "youtube_publish_status" not in columns:
        op.add_column(
            "faceless_youtube_render_jobs",
            sa.Column("youtube_publish_status", sa.String(length=20), nullable=False, server_default="not_started"),
        )
    if "youtube_publish_started_at" not in columns:
        op.add_column(
            "faceless_youtube_render_jobs",
            sa.Column("youtube_publish_started_at", sa.DateTime(timezone=True), nullable=True),
        )
    if "youtube_publish_error" not in columns:
        op.add_column(
            "faceless_youtube_render_jobs",
            sa.Column("youtube_publish_error", sa.String(length=500), nullable=True),
        )


def downgrade():
    # Retain publish-attempt history so rollback cannot re-enable duplicate uploads.
    pass
