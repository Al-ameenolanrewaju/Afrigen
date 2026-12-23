"""Create durable Faceless YouTube render jobs.

Revision ID: fcyt20261222
Revises: a1b2c3d4e5f7
"""
from alembic import op
import sqlalchemy as sa

revision = "fcyt20261222"
down_revision = "a1b2c3d4e5f7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "faceless_youtube_render_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("topic", sa.String(500), nullable=False),
        sa.Column("tone", sa.String(40), nullable=False, server_default="documentary"),
        sa.Column("script", sa.Text(), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="pending"),
        sa.Column("progress", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("completed_at", sa.DateTime(), nullable=True),
        sa.Column("output_video_url", sa.String(1000), nullable=True),
        sa.Column("title", sa.String(200), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_faceless_youtube_render_jobs_user_id", "faceless_youtube_render_jobs", ["user_id"])
    op.create_index("ix_faceless_youtube_render_jobs_status", "faceless_youtube_render_jobs", ["status"])
    op.create_index("ix_faceless_youtube_render_jobs_next_retry_at", "faceless_youtube_render_jobs", ["next_retry_at"])
    op.create_index("ix_faceless_youtube_render_jobs_created_at", "faceless_youtube_render_jobs", ["created_at"])

    # This table is created after the repository-wide RLS migration, so protect it here.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(
            'ALTER TABLE public.faceless_youtube_render_jobs ENABLE ROW LEVEL SECURITY'
        ))
        op.execute(sa.text("""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    EXECUTE 'CREATE POLICY faceless_youtube_render_jobs_service_role_all '
                            'ON public.faceless_youtube_render_jobs FOR ALL TO service_role '
                            'USING (true) WITH CHECK (true)';
                END IF;
            END $$;
        """))


def downgrade():
    op.drop_table("faceless_youtube_render_jobs")
