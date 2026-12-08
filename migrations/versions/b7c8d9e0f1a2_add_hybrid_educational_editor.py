"""Add Hybrid Educational Video Editor tables and merge Alembic heads.

Revision ID: b7c8d9e0f1a2
Revises: a1b2c3d4e5f7, a6b7c8d9e0f1
"""
from alembic import op
import sqlalchemy as sa


revision = "b7c8d9e0f1a2"
down_revision = ("a1b2c3d4e5f7", "a6b7c8d9e0f1")
branch_labels = None
depends_on = None

NEW_TABLES = (
    "edu_projects",
    "edu_scenes",
    "edu_scene_assets",
    "edu_project_versions",
    "edu_production_jobs",
)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if not inspector.has_table("edu_projects"):
        op.create_table(
            "edu_projects",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_uid", sa.String(length=36), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("title", sa.String(length=300), nullable=False),
            sa.Column("course", sa.String(length=255), nullable=True),
            sa.Column("lesson", sa.String(length=300), nullable=True),
            sa.Column("prompt", sa.Text(), nullable=True),
            sa.Column("sop_text", sa.Text(), nullable=True),
            sa.Column("language_mode", sa.String(length=20), nullable=False, server_default="en"),
            sa.Column("visual_mode", sa.String(length=30), nullable=False, server_default="hybrid"),
            sa.Column("voice_id", sa.String(length=100), nullable=False, server_default="en-NG-AbeoNeural"),
            sa.Column("target_duration_minutes", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("aspect_ratio", sa.String(length=20), nullable=False, server_default="16:9"),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="storyboard_ready"),
            sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("current_version_number", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("approved_version_id", sa.Integer(), nullable=True),
            sa.Column("approved_at", sa.DateTime(), nullable=True),
            sa.Column("timeline_data", sa.Text(), nullable=True),
            sa.Column("latest_user_content_id", sa.Integer(), sa.ForeignKey("user_contents.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_edu_projects_project_uid", "edu_projects", ["project_uid"], unique=True)
        op.create_index("ix_edu_projects_user_id", "edu_projects", ["user_id"], unique=False)
        op.create_index("ix_edu_projects_status", "edu_projects", ["status"], unique=False)

    if not inspector.has_table("edu_scenes"):
        op.create_table(
            "edu_scenes",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("scene_uid", sa.String(length=36), nullable=False),
            sa.Column("order_index", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("scene_number", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("section_type", sa.String(length=20), nullable=False, server_default="scene"),
            sa.Column("title", sa.String(length=255), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("visual_direction", sa.Text(), nullable=True),
            sa.Column("callout", sa.String(length=500), nullable=True),
            sa.Column("vo_en", sa.Text(), nullable=True),
            sa.Column("vo_pcm", sa.Text(), nullable=True),
            sa.Column("voice_id", sa.String(length=100), nullable=True),
            sa.Column("duration_seconds", sa.Float(), nullable=False, server_default="10"),
            sa.Column("transition_type", sa.String(length=30), nullable=False, server_default="crossfade"),
            sa.Column("transition_duration", sa.Float(), nullable=False, server_default="0.5"),
            sa.Column("active_asset_id", sa.Integer(), nullable=True),
            sa.Column("overlay_asset_id", sa.Integer(), nullable=True),
            sa.Column("overlay_settings_json", sa.Text(), nullable=True),
            sa.Column("narration_en_url", sa.String(length=1000), nullable=True),
            sa.Column("narration_en_duration", sa.Float(), nullable=True),
            sa.Column("narration_en_hash", sa.String(length=64), nullable=True),
            sa.Column("narration_pcm_url", sa.String(length=1000), nullable=True),
            sa.Column("narration_pcm_duration", sa.Float(), nullable=True),
            sa.Column("narration_pcm_hash", sa.String(length=64), nullable=True),
            sa.Column("audio_offset_seconds", sa.Float(), nullable=False, server_default="0"),
            sa.Column("subtitles_json", sa.Text(), nullable=True),
            sa.Column("asset_status", sa.String(length=30), nullable=False, server_default="ready"),
            sa.Column("subtitle_status", sa.String(length=30), nullable=False, server_default="synced"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_edu_scenes_project_id", "edu_scenes", ["project_id"], unique=False)
        op.create_index("ix_edu_scenes_scene_uid", "edu_scenes", ["scene_uid"], unique=False)

    if not inspector.has_table("edu_scene_assets"):
        op.create_table(
            "edu_scene_assets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("scene_id", sa.Integer(), nullable=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("asset_kind", sa.String(length=20), nullable=False, server_default="video"),
            sa.Column("source_type", sa.String(length=40), nullable=False, server_default="generated_demo"),
            sa.Column("url", sa.String(length=1000), nullable=False),
            sa.Column("thumbnail_url", sa.String(length=1000), nullable=True),
            sa.Column("provider", sa.String(length=60), nullable=True),
            sa.Column("title", sa.String(length=255), nullable=True),
            sa.Column("attribution_json", sa.Text(), nullable=True),
            sa.Column("duration_seconds", sa.Float(), nullable=True),
            sa.Column("credit_cost", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("is_ai_generated", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_edu_scene_assets_project_id", "edu_scene_assets", ["project_id"], unique=False)
        op.create_index("ix_edu_scene_assets_scene_id", "edu_scene_assets", ["scene_id"], unique=False)
        op.create_index("ix_edu_scene_assets_user_id", "edu_scene_assets", ["user_id"], unique=False)

    if not inspector.has_table("edu_project_versions"):
        op.create_table(
            "edu_project_versions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version_number", sa.Integer(), nullable=False),
            sa.Column("save_type", sa.String(length=30), nullable=False, server_default="manual"),
            sa.Column("change_summary", sa.String(length=500), nullable=True),
            sa.Column("snapshot_json", sa.Text(), nullable=False),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.UniqueConstraint("project_id", "version_number", name="uq_edu_project_version_num"),
        )
        op.create_index("ix_edu_project_versions_project_id", "edu_project_versions", ["project_id"], unique=False)

    if not inspector.has_table("edu_production_jobs"):
        op.create_table(
            "edu_production_jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("edu_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("version_id", sa.Integer(), sa.ForeignKey("edu_project_versions.id"), nullable=True),
            sa.Column("user_content_id", sa.Integer(), sa.ForeignKey("user_contents.id", ondelete="SET NULL"), nullable=True),
            sa.Column("idempotency_key", sa.String(length=160), nullable=False, unique=True),
            sa.Column("approved_snapshot_json", sa.Text(), nullable=False),
            sa.Column("status", sa.String(length=30), nullable=False, server_default="queued"),
            sa.Column("total_duration_seconds", sa.Float(), nullable=False, server_default="0"),
            sa.Column("credit_cost", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("credit_charged", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("credit_refunded", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("outputs_json", sa.Text(), nullable=True),
            sa.Column("error_message", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_edu_production_jobs_project_id", "edu_production_jobs", ["project_id"], unique=False)
        op.create_index("ix_edu_production_jobs_user_id", "edu_production_jobs", ["user_id"], unique=False)
        op.create_index("ix_edu_production_jobs_user_content_id", "edu_production_jobs", ["user_content_id"], unique=False)
        op.create_index("ix_edu_production_jobs_status", "edu_production_jobs", ["status"], unique=False)

    if bind.dialect.name == "postgresql":
        for table_name in NEW_TABLES:
            op.execute(sa.text(f'ALTER TABLE public."{table_name}" ENABLE ROW LEVEL SECURITY'))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table_name in (
        "edu_production_jobs",
        "edu_project_versions",
        "edu_scene_assets",
        "edu_scenes",
        "edu_projects",
    ):
        if inspector.has_table(table_name):
            op.drop_table(table_name)
