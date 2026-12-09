"""Add persistent Educational Video media generation jobs and AI usage logs.

Revision ID: c9d0e1f2a3b4
Revises: b7c8d9e0f1a2
"""
from alembic import op
import sqlalchemy as sa


revision = "c9d0e1f2a3b4"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None

NEW_TABLES = (
    "edu_media_generation_jobs",
    "edu_ai_usage_logs",
)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("edu_media_generation_jobs"):
        op.create_table(
            "edu_media_generation_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=True),
            sa.Column("scene_id", sa.Integer(), sa.ForeignKey("edu_scenes.id", ondelete="SET NULL"), nullable=True),
            sa.Column("user_content_id", sa.Integer(), sa.ForeignKey("user_contents.id", ondelete="SET NULL"), nullable=True),
            sa.Column("edu_production_job_id", sa.Integer(), sa.ForeignKey("edu_production_jobs.id", ondelete="SET NULL"), nullable=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("scene_number", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("media_category", sa.String(length=20), nullable=False, server_default="video"),
            sa.Column("generation_mode", sa.String(length=30), nullable=False, server_default="text_to_video"),
            sa.Column("idempotency_key", sa.String(length=180), nullable=False, unique=True),
            sa.Column("content_hash", sa.String(length=64), nullable=False),
            sa.Column("provider", sa.String(length=40), nullable=False, server_default="fal_ai"),
            sa.Column("model_id", sa.String(length=160), nullable=True),
            sa.Column("fallback_model_id", sa.String(length=160), nullable=True),
            sa.Column("provider_job_id", sa.String(length=200), nullable=True),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="pending"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("next_retry_at", sa.DateTime(), nullable=True),
            sa.Column("prompt", sa.Text(), nullable=True),
            sa.Column("source_image_url", sa.String(length=1000), nullable=True),
            sa.Column("duration_seconds", sa.Float(), nullable=True),
            sa.Column("aspect_ratio", sa.String(length=20), nullable=False, server_default="16:9"),
            sa.Column("provider_video_url", sa.String(length=1000), nullable=True),
            sa.Column("storage_url", sa.String(length=1000), nullable=True),
            sa.Column("validation_json", sa.Text(), nullable=True),
            sa.Column("estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
            sa.Column("credit_cost", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("credit_charged", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("credit_refunded", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("submitted_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_edu_media_gen_jobs_project_id", "edu_media_generation_jobs", ["project_id"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_scene_id", "edu_media_generation_jobs", ["scene_id"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_uc_id", "edu_media_generation_jobs", ["user_content_id"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_prod_job_id", "edu_media_generation_jobs", ["edu_production_job_id"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_user_id", "edu_media_generation_jobs", ["user_id"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_content_hash", "edu_media_generation_jobs", ["content_hash"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_provider_job_id", "edu_media_generation_jobs", ["provider_job_id"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_status", "edu_media_generation_jobs", ["status"], unique=False)
        op.create_index("ix_edu_media_gen_jobs_next_retry_at", "edu_media_generation_jobs", ["next_retry_at"], unique=False)

    if not inspector.has_table("edu_ai_usage_logs"):
        op.create_table(
            "edu_ai_usage_logs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("project_id", sa.Integer(), nullable=True),
            sa.Column("scene_id", sa.Integer(), nullable=True),
            sa.Column("task_type", sa.String(length=80), nullable=False),
            sa.Column("provider", sa.String(length=40), nullable=False),
            sa.Column("model_id", sa.String(length=160), nullable=False),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("estimated_cost_usd", sa.Float(), nullable=False, server_default="0"),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="success"),
            sa.Column("metadata_json", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_edu_ai_usage_logs_user_id", "edu_ai_usage_logs", ["user_id"], unique=False)
        op.create_index("ix_edu_ai_usage_logs_project_id", "edu_ai_usage_logs", ["project_id"], unique=False)
        op.create_index("ix_edu_ai_usage_logs_task_type", "edu_ai_usage_logs", ["task_type"], unique=False)

    if bind.dialect.name == "postgresql":
        for table_name in NEW_TABLES:
            op.execute(sa.text(f'ALTER TABLE public."{table_name}" ENABLE ROW LEVEL SECURITY'))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table_name in ("edu_ai_usage_logs", "edu_media_generation_jobs"):
        if inspector.has_table(table_name):
            op.drop_table(table_name)
