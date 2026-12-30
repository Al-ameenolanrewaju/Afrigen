"""Enable Supabase Row-Level Security (RLS) and policies on every table.

Revision ID: a1b2c3d4e5f7
Revises: z5e6f7a8b9c0
"""
from pathlib import Path

from alembic import op
import sqlalchemy as sa

revision = "a1b2c3d4e5f7"
down_revision = "z5e6f7a8b9c0"
branch_labels = None
depends_on = None

ALL_TABLES = (
    "alembic_version",
    "users",
    "credit_ledger",
    "website_visits",
    "pricing_config",
    "alert_states",
    "brands",
    "projects",
    "generations",
    "payments",
    "paystack_webhook_logs",
    "telegram_users",
    "saved_prompts",
    "subscribers",
    "newsletter_issues",
    "newsletter_deliveries",
    "user_contents",
    "connected_accounts",
    "service_credentials",
    "publishing_preferences",
    "publishing_logs",
    "publishing_retry_queue",
    "provider_health",
    "blog_posts",
    "email_opt_outs",
    "referrals",
    "distribution_runs",
    "distribution_results",
    "facebook_post_history",
    "provider_logs",
    "campaigns",
    "campaign_tasks",
    "workflows",
    "workflow_tasks",
    "workflow_runs",
    "workflow_assets",
    "campaign_assets",
    "campaign_analytics",
    "newsletter_campaigns",
    "notifications",
    "push_subscriptions",
    "notification_preferences",
    "push_delivery_outbox",
    "push_delivery_attempts",
    "drama_series",
    "drama_characters",
    "drama_episodes",
    "drama_episode_characters",
    "drama_shot_characters",
    "drama_monthly_usage",
    "drama_production_jobs",
    "drama_usage_ledger",
    "movie_projects",
    "movie_characters",
    "movie_scenes",
    "movie_shots",
    "storyboard_frames",
    "movie_audio_tracks",
    "movie_timelines",
    "movie_render_jobs",
    "social_campaigns",
    "social_posts",
    "social_media_assets",
    "social_publishing_jobs",
    "social_analytics",
    "social_automation_settings",
    "ai_content_history",
    "monitoring_snapshots",
    "monitoring_incidents",
    "monitoring_incident_events",
    "monitoring_daily_reports",
    "edu_projects",
    "edu_scenes",
    "edu_scene_assets",
    "edu_project_versions",
    "edu_production_jobs",
    "edu_media_generation_jobs",
    "edu_ai_usage_logs",
    "admin_telegram_outbox",
    "faceless_youtube_render_jobs",
    "founding_users_offer",
    "bachs_subscriptions",
    "bachs_webhook_events",
    "bachs_product_cache",
    "bachs_credit_grants",
    "bachs_invoice_payments",
    "retention_interventions",
)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    sql_path = Path(__file__).resolve().parents[2] / "supabase_rls_policies.sql"
    if sql_path.is_file():
        op.execute(sa.text(sql_path.read_text(encoding="utf-8")))
        return

    inspector = sa.inspect(bind)
    for table_name in ALL_TABLES:
        if inspector.has_table(table_name):
            op.execute(sa.text(f'ALTER TABLE public."{table_name}" ENABLE ROW LEVEL SECURITY'))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return

    inspector = sa.inspect(bind)
    for table_name in ALL_TABLES:
        if inspector.has_table(table_name):
            op.execute(sa.text(f'ALTER TABLE public."{table_name}" DISABLE ROW LEVEL SECURITY'))
