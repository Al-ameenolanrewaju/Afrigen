"""Create isolated v2 Brand, Campaign and Automation tables.

Revision ID: mktv2_20261210
Revises: c9d0e1f2a3b4
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "mktv2_20261210"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
TS = sa.DateTime(timezone=True)


def _table(name):
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade():
    if not _table("v2_brands"):
        op.create_table(
            "v2_brands",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("current_version_id", sa.String(36), nullable=True),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('active','archived')", name="ck_v2_brands_status"),
        )
        op.create_index("ix_v2_brands_tenant_status", "v2_brands", ["tenant_id", "status"])

    if not _table("v2_brand_versions"):
        op.create_table(
            "v2_brand_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("brand_id", sa.String(36), sa.ForeignKey("v2_brands.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("identity", JSON_TYPE, nullable=False),
            sa.Column("voice", JSON_TYPE, nullable=False),
            sa.Column("audience", JSON_TYPE, nullable=False),
            sa.Column("channels", JSON_TYPE, nullable=False),
            sa.Column("guidelines", JSON_TYPE, nullable=False),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("created_at", TS, nullable=False),
            sa.UniqueConstraint("brand_id", "version", name="uq_v2_brand_version"),
        )
        op.create_index("ix_v2_brand_versions_brand_created", "v2_brand_versions", ["brand_id", "created_at"])

    if not _table("v2_brand_assets"):
        op.create_table(
            "v2_brand_assets",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("brand_id", sa.String(36), sa.ForeignKey("v2_brands.id", ondelete="CASCADE"), nullable=False),
            sa.Column("asset_kind", sa.String(40), nullable=False),
            sa.Column("storage_url", sa.String(1200), nullable=False),
            sa.Column("metadata_json", JSON_TYPE, nullable=False),
            sa.Column("created_at", TS, nullable=False),
        )
        op.create_index("ix_v2_brand_assets_brand_kind", "v2_brand_assets", ["brand_id", "asset_kind"])

    if not _table("v2_campaigns"):
        op.create_table(
            "v2_campaigns",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("brand_id", sa.String(36), sa.ForeignKey("v2_brands.id", ondelete="SET NULL")),
            sa.Column("brand_version_id", sa.String(36), sa.ForeignKey("v2_brand_versions.id", ondelete="SET NULL")),
            sa.Column("title", sa.String(200), nullable=False),
            sa.Column("objective", sa.Text(), nullable=False),
            sa.Column("brief", JSON_TYPE, nullable=False),
            sa.Column("brand_snapshot", JSON_TYPE, nullable=False),
            sa.Column("status", sa.String(30), nullable=False),
            sa.Column("scheduled_at", TS),
            sa.Column("approved_at", TS),
            sa.Column("started_at", TS),
            sa.Column("completed_at", TS),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('draft','pending_approval','approved','scheduled','running','paused','completed','failed','cancelled')", name="ck_v2_campaign_status"),
        )
        op.create_index("ix_v2_campaigns_tenant_status", "v2_campaigns", ["tenant_id", "status"])
        op.create_index("ix_v2_campaigns_schedule", "v2_campaigns", ["status", "scheduled_at"])

    if not _table("v2_campaign_items"):
        op.create_table(
            "v2_campaign_items",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("campaign_id", sa.String(36), sa.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False),
            sa.Column("channel", sa.String(40), nullable=False),
            sa.Column("content_kind", sa.String(40), nullable=False),
            sa.Column("content", JSON_TYPE, nullable=False),
            sa.Column("status", sa.String(30), nullable=False),
            sa.Column("scheduled_at", TS),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('draft','pending_approval','approved','scheduled','publishing','published','failed','cancelled')", name="ck_v2_campaign_item_status"),
        )
        op.create_index("ix_v2_campaign_items_campaign_status", "v2_campaign_items", ["campaign_id", "status"])

    if not _table("v2_campaign_approvals"):
        op.create_table(
            "v2_campaign_approvals",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("campaign_id", sa.String(36), sa.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("decision", sa.String(20), nullable=False),
            sa.Column("note", sa.Text()),
            sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("created_at", TS, nullable=False),
        )
        op.create_index("ix_v2_campaign_approvals_campaign", "v2_campaign_approvals", ["campaign_id", "created_at"])

    if not _table("v2_campaign_deliveries"):
        op.create_table(
            "v2_campaign_deliveries",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("campaign_item_id", sa.String(36), sa.ForeignKey("v2_campaign_items.id", ondelete="CASCADE"), nullable=False),
            sa.Column("provider", sa.String(40), nullable=False),
            sa.Column("connected_account_id", sa.Integer()),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("idempotency_key", sa.String(220), nullable=False, unique=True),
            sa.Column("scheduled_at", TS),
            sa.Column("provider_reference", sa.String(255)),
            sa.Column("response_metadata", JSON_TYPE, nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("lease_owner", sa.String(120)),
            sa.Column("lease_expires_at", TS),
            sa.Column("last_error", sa.Text()),
            sa.Column("published_at", TS),
            sa.Column("created_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('pending','leased','published','failed','cancelled','unknown')", name="ck_v2_campaign_delivery_status"),
        )
        op.create_index("ix_v2_campaign_deliveries_ready", "v2_campaign_deliveries", ["status", "scheduled_at"])

    if not _table("v2_campaign_events"):
        op.create_table(
            "v2_campaign_events",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("campaign_id", sa.String(36), sa.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("payload", JSON_TYPE, nullable=False),
            sa.Column("actor_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
            sa.Column("created_at", TS, nullable=False),
        )
        op.create_index("ix_v2_campaign_events_campaign_time", "v2_campaign_events", ["campaign_id", "created_at"])


    if not _table("v2_campaign_tasks"):
        op.create_table(
            "v2_campaign_tasks",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("campaign_id", sa.String(36), sa.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(255), nullable=False),
            sa.Column("task_type", sa.String(60), nullable=False),
            sa.Column("provider", sa.String(80)),
            sa.Column("priority", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("progress", sa.Integer(), nullable=False),
            sa.Column("input_payload", JSON_TYPE, nullable=False),
            sa.Column("result_payload", JSON_TYPE, nullable=False),
            sa.Column("error_message", sa.Text()),
            sa.Column("started_at", TS),
            sa.Column("completed_at", TS),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('pending','running','retrying','completed','failed','cancelled','paused')", name="ck_v2_campaign_task_status"),
            sa.CheckConstraint("progress >= 0 AND progress <= 100", name="ck_v2_campaign_task_progress"),
        )
        op.create_index("ix_v2_campaign_tasks_campaign_priority", "v2_campaign_tasks", ["campaign_id", "priority"])

    if not _table("v2_campaign_assets"):
        op.create_table(
            "v2_campaign_assets",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("campaign_id", sa.String(36), sa.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False),
            sa.Column("task_id", sa.String(36), sa.ForeignKey("v2_campaign_tasks.id", ondelete="SET NULL")),
            sa.Column("item_id", sa.String(36), sa.ForeignKey("v2_campaign_items.id", ondelete="SET NULL")),
            sa.Column("asset_type", sa.String(40), nullable=False),
            sa.Column("title", sa.String(255)),
            sa.Column("content", sa.Text()),
            sa.Column("file_url", sa.String(1200)),
            sa.Column("thumbnail_url", sa.String(1200)),
            sa.Column("metadata_json", JSON_TYPE, nullable=False),
            sa.Column("provider", sa.String(100)),
            sa.Column("generation_seconds", sa.Float()),
            sa.Column("created_at", TS, nullable=False),
        )
        op.create_index("ix_v2_campaign_assets_campaign_created", "v2_campaign_assets", ["campaign_id", "created_at"])


    if not _table("v2_social_automation_settings"):
        op.create_table(
            "v2_social_automation_settings",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("enabled", sa.Boolean(), nullable=False),
            sa.Column("emergency_paused", sa.Boolean(), nullable=False),
            sa.Column("channel_enabled", JSON_TYPE, nullable=False),
            sa.Column("daily_limits", JSON_TYPE, nullable=False),
            sa.Column("posting_hours", JSON_TYPE, nullable=False),
            sa.Column("timezone_name", sa.String(80), nullable=False),
            sa.Column("pillar_ratios", JSON_TYPE, nullable=False),
            sa.Column("media_generation", JSON_TYPE, nullable=False),
            sa.Column("model_preferences", JSON_TYPE, nullable=False),
            sa.Column("monthly_video_budget", sa.Integer(), nullable=False),
            sa.Column("notifications", JSON_TYPE, nullable=False),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
            sa.UniqueConstraint("tenant_id", name="uq_v2_social_settings_tenant"),
            sa.CheckConstraint("monthly_video_budget >= 0", name="ck_v2_social_video_budget"),
        )

    if not _table("v2_workflows"):
        op.create_table(
            "v2_workflows",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("description", sa.Text()),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("current_version", sa.Integer(), nullable=False),
            sa.Column("created_at", TS, nullable=False),
            sa.Column("updated_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('draft','active','paused','archived')", name="ck_v2_workflows_status"),
        )
        op.create_index("ix_v2_workflows_tenant_status", "v2_workflows", ["tenant_id", "status"])

    if not _table("v2_workflow_versions"):
        op.create_table(
            "v2_workflow_versions",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("workflow_id", sa.String(36), sa.ForeignKey("v2_workflows.id", ondelete="CASCADE"), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("definition", JSON_TYPE, nullable=False),
            sa.Column("created_at", TS, nullable=False),
            sa.UniqueConstraint("workflow_id", "version", name="uq_v2_workflow_version"),
        )

    if not _table("v2_workflow_runs"):
        op.create_table(
            "v2_workflow_runs",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("workflow_id", sa.String(36), sa.ForeignKey("v2_workflows.id", ondelete="CASCADE"), nullable=False),
            sa.Column("workflow_version_id", sa.String(36), sa.ForeignKey("v2_workflow_versions.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("trigger_payload", JSON_TYPE, nullable=False),
            sa.Column("context", JSON_TYPE, nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("idempotency_key", sa.String(200), nullable=False, unique=True),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("available_at", TS, nullable=False),
            sa.Column("lease_owner", sa.String(120)),
            sa.Column("lease_expires_at", TS),
            sa.Column("started_at", TS),
            sa.Column("finished_at", TS),
            sa.Column("last_error_code", sa.String(80)),
            sa.Column("last_error_message", sa.Text()),
            sa.Column("created_at", TS, nullable=False),
            sa.CheckConstraint("status IN ('queued','running','waiting','succeeded','failed','cancelled')", name="ck_v2_workflow_runs_status"),
        )
        op.create_index("ix_v2_workflow_runs_tenant_status", "v2_workflow_runs", ["tenant_id", "status"])
        op.create_index("ix_v2_workflow_runs_lease", "v2_workflow_runs", ["status", "lease_expires_at"])

    if not _table("v2_workflow_steps"):
        op.create_table(
            "v2_workflow_steps",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("run_id", sa.String(36), sa.ForeignKey("v2_workflow_runs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("step_key", sa.String(120), nullable=False),
            sa.Column("step_type", sa.String(60), nullable=False),
            sa.Column("position", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("input_payload", JSON_TYPE, nullable=False),
            sa.Column("output_payload", JSON_TYPE, nullable=False),
            sa.Column("idempotency_key", sa.String(220), nullable=False, unique=True),
            sa.Column("available_at", TS, nullable=False),
            sa.Column("started_at", TS),
            sa.Column("finished_at", TS),
            sa.Column("last_error", sa.Text()),
            sa.CheckConstraint("status IN ('pending','running','waiting','succeeded','failed','skipped','cancelled')", name="ck_v2_workflow_step_status"),
            sa.UniqueConstraint("run_id", "step_key", name="uq_v2_workflow_step_key"),
        )
        op.create_index("ix_v2_workflow_steps_run_status", "v2_workflow_steps", ["run_id", "status"])

    if not _table("v2_workflow_step_attempts"):
        op.create_table(
            "v2_workflow_step_attempts",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("step_id", sa.String(36), sa.ForeignKey("v2_workflow_steps.id", ondelete="CASCADE"), nullable=False),
            sa.Column("attempt_number", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("input_snapshot", JSON_TYPE, nullable=False),
            sa.Column("output_snapshot", JSON_TYPE, nullable=False),
            sa.Column("error_code", sa.String(80)),
            sa.Column("error_message", sa.Text()),
            sa.Column("started_at", TS),
            sa.Column("finished_at", TS),
            sa.Column("created_at", TS, nullable=False),
            sa.UniqueConstraint("step_id", "attempt_number", name="uq_v2_step_attempt_number"),
        )
        op.create_index("ix_v2_step_attempts_step", "v2_workflow_step_attempts", ["step_id", "created_at"])

    if not _table("v2_job_outbox"):
        op.create_table(
            "v2_job_outbox",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("tenant_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("topic", sa.String(120), nullable=False),
            sa.Column("payload", JSON_TYPE, nullable=False),
            sa.Column("dedupe_key", sa.String(220), nullable=False, unique=True),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("available_at", TS, nullable=False),
            sa.Column("lease_owner", sa.String(120)),
            sa.Column("lease_expires_at", TS),
            sa.Column("last_error", sa.Text()),
            sa.Column("created_at", TS, nullable=False),
        )
        op.create_index("ix_v2_job_outbox_ready", "v2_job_outbox", ["status", "available_at"])

    if op.get_bind().dialect.name == "postgresql":
        tables = [
            "v2_brands", "v2_brand_versions", "v2_brand_assets", "v2_campaigns",
            "v2_campaign_items", "v2_campaign_tasks", "v2_campaign_assets", "v2_campaign_approvals", "v2_campaign_deliveries",
            "v2_campaign_events", "v2_social_automation_settings", "v2_workflows", "v2_workflow_versions",
            "v2_workflow_runs", "v2_workflow_steps", "v2_workflow_step_attempts",
            "v2_job_outbox",
        ]
        for table in tables:
            op.execute(sa.text(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY'))
            op.execute(sa.text(f'REVOKE ALL ON TABLE public."{table}" FROM PUBLIC'))
            op.execute(sa.text(f"""
                DO $body$
                BEGIN
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                        EXECUTE 'REVOKE ALL ON TABLE public."{table}" FROM anon';
                    END IF;
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                        EXECUTE 'REVOKE ALL ON TABLE public."{table}" FROM authenticated';
                    END IF;
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                        EXECUTE 'CREATE POLICY "{table}_service_role_all" ON public."{table}" FOR ALL TO service_role USING (true) WITH CHECK (true)';
                    END IF;
                END
                $body$;
            """))


def downgrade():
    for table in (
        "v2_job_outbox", "v2_workflow_step_attempts", "v2_workflow_steps",
        "v2_workflow_runs", "v2_workflow_versions", "v2_workflows",
        "v2_campaign_events", "v2_campaign_deliveries", "v2_campaign_approvals",
        "v2_social_automation_settings", "v2_campaign_assets", "v2_campaign_tasks", "v2_campaign_items", "v2_campaigns", "v2_brand_assets",
        "v2_brand_versions", "v2_brands",
    ):
        if _table(table):
            op.drop_table(table)
