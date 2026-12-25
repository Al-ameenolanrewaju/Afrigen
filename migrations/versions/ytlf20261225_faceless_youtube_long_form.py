"""Persist Faceless YouTube video format for long-form production.

Revision ID: ytlf20261225
Revises: yttxt20261225
"""
from alembic import op
import sqlalchemy as sa

revision = "ytlf20261225"
down_revision = "yttxt20261225"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "faceless_youtube_render_jobs",
        sa.Column("video_format", sa.String(length=20), nullable=False, server_default="short"),
    )


def downgrade():
    op.drop_column("faceless_youtube_render_jobs", "video_format")
