"""Store Faceless YouTube topics without a fixed character limit.

Revision ID: yttxt20261225
Revises: ytst20261222
"""
from alembic import op
import sqlalchemy as sa

revision = "yttxt20261225"
down_revision = "ytst20261222"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "faceless_youtube_render_jobs",
        "topic",
        existing_type=sa.String(length=500),
        type_=sa.Text(),
        existing_nullable=False,
    )


def downgrade():
    # Downgrade can fail if saved topics exceed 500 characters.
    op.alter_column(
        "faceless_youtube_render_jobs",
        "topic",
        existing_type=sa.Text(),
        type_=sa.String(length=500),
        existing_nullable=False,
    )
