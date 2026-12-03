"""Add bounded retry and stale recovery fields to Movie Studio renders.

Revision ID: a6b7c8d9e0f1
Revises: z5e6f7a8b9c0
"""
from alembic import op
import sqlalchemy as sa

revision = "a6b7c8d9e0f1"
down_revision = "z5e6f7a8b9c0"
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("movie_render_jobs"):
        return
    columns = {column["name"] for column in inspector.get_columns("movie_render_jobs")}
    if "last_error" not in columns:
        op.add_column("movie_render_jobs", sa.Column("last_error", sa.Text(), nullable=True))
    if "attempt_count" not in columns:
        op.add_column(
            "movie_render_jobs",
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        )
    if "started_at" not in columns:
        op.add_column("movie_render_jobs", sa.Column("started_at", sa.DateTime(), nullable=True))
    if "next_retry_at" not in columns:
        op.add_column("movie_render_jobs", sa.Column("next_retry_at", sa.DateTime(), nullable=True))
    inspector = sa.inspect(op.get_bind())
    indexes = {index["name"] for index in inspector.get_indexes("movie_render_jobs")}
    if "ix_movie_render_jobs_next_retry_at" not in indexes:
        op.create_index(
            "ix_movie_render_jobs_next_retry_at",
            "movie_render_jobs",
            ["next_retry_at"],
            unique=False,
        )


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("movie_render_jobs"):
        return
    indexes = {index["name"] for index in inspector.get_indexes("movie_render_jobs")}
    if "ix_movie_render_jobs_next_retry_at" in indexes:
        op.drop_index("ix_movie_render_jobs_next_retry_at", table_name="movie_render_jobs")
    columns = {column["name"] for column in inspector.get_columns("movie_render_jobs")}
    for name in ("next_retry_at", "started_at", "attempt_count", "last_error"):
        if name in columns:
            op.drop_column("movie_render_jobs", name)
