"""Isolated v2 persistence models for Brand, Campaign and Automation.

Import this module only after the legacy `models` module has initialized `db`.
No legacy table is altered or reused by these models.
"""
from datetime import datetime, timezone
import uuid

from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.types import JSON

from models import db

_JSON = JSON().with_variant(JSONB, "postgresql")


def _uuid():
    return str(uuid.uuid4())


def _utcnow():
    return datetime.now(timezone.utc)


class V2Brand(db.Model):
    __tablename__ = "v2_brands"
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = db.Column(db.String(160), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="active")
    current_version_id = db.Column(db.String(36), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        CheckConstraint("status IN ('active', 'archived')", name="ck_v2_brands_status"),
        Index("ix_v2_brands_tenant_status", "tenant_id", "status"),
    )


class V2BrandVersion(db.Model):
    __tablename__ = "v2_brand_versions"
    __table_args__ = (
        UniqueConstraint("brand_id", "version", name="uq_v2_brand_version"),
        Index("ix_v2_brand_versions_brand_created", "brand_id", "created_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    brand_id = db.Column(db.String(36), db.ForeignKey("v2_brands.id", ondelete="CASCADE"), nullable=False)
    version = db.Column(db.Integer, nullable=False)
    identity = db.Column(_JSON, nullable=False, default=dict)
    voice = db.Column(_JSON, nullable=False, default=dict)
    audience = db.Column(_JSON, nullable=False, default=dict)
    channels = db.Column(_JSON, nullable=False, default=dict)
    guidelines = db.Column(_JSON, nullable=False, default=dict)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2BrandAsset(db.Model):
    __tablename__ = "v2_brand_assets"
    __table_args__ = (
        Index("ix_v2_brand_assets_brand_kind", "brand_id", "asset_kind"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    brand_id = db.Column(db.String(36), db.ForeignKey("v2_brands.id", ondelete="CASCADE"), nullable=False)
    asset_kind = db.Column(db.String(40), nullable=False)
    storage_url = db.Column(db.String(1200), nullable=False)
    metadata_json = db.Column(_JSON, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2Campaign(db.Model):
    __tablename__ = "v2_campaigns"
    __table_args__ = (
        CheckConstraint("status IN ('draft','pending_approval','approved','scheduled','running','paused','completed','failed','cancelled')", name="ck_v2_campaign_status"),
        Index("ix_v2_campaigns_tenant_status", "tenant_id", "status"),
        Index("ix_v2_campaigns_schedule", "status", "scheduled_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    brand_id = db.Column(db.String(36), db.ForeignKey("v2_brands.id", ondelete="SET NULL"), nullable=True)
    brand_version_id = db.Column(db.String(36), db.ForeignKey("v2_brand_versions.id", ondelete="SET NULL"), nullable=True)
    title = db.Column(db.String(200), nullable=False)
    objective = db.Column(db.Text, nullable=False)
    brief = db.Column(_JSON, nullable=False, default=dict)
    brand_snapshot = db.Column(_JSON, nullable=False, default=dict)
    status = db.Column(db.String(30), nullable=False, default="draft")
    scheduled_at = db.Column(db.DateTime(timezone=True), nullable=True)
    approved_at = db.Column(db.DateTime(timezone=True), nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class V2CampaignItem(db.Model):
    __tablename__ = "v2_campaign_items"
    __table_args__ = (
        CheckConstraint("status IN ('draft','pending_approval','approved','scheduled','publishing','published','failed','cancelled')", name="ck_v2_campaign_item_status"),
        Index("ix_v2_campaign_items_campaign_status", "campaign_id", "status"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    campaign_id = db.Column(db.String(36), db.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False)
    channel = db.Column(db.String(40), nullable=False)
    content_kind = db.Column(db.String(40), nullable=False, default="post")
    content = db.Column(_JSON, nullable=False, default=dict)
    status = db.Column(db.String(30), nullable=False, default="draft")
    scheduled_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)



class V2CampaignTask(db.Model):
    """Durable production-planning task, separate from channel publishing items."""
    __tablename__ = "v2_campaign_tasks"
    __table_args__ = (
        CheckConstraint("status IN ('pending','running','retrying','completed','failed','cancelled','paused')", name="ck_v2_campaign_task_status"),
        CheckConstraint("progress >= 0 AND progress <= 100", name="ck_v2_campaign_task_progress"),
        Index("ix_v2_campaign_tasks_campaign_priority", "campaign_id", "priority"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    campaign_id = db.Column(db.String(36), db.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False)
    name = db.Column(db.String(255), nullable=False)
    task_type = db.Column(db.String(60), nullable=False)
    provider = db.Column(db.String(80), nullable=True)
    priority = db.Column(db.Integer, nullable=False, default=0)
    status = db.Column(db.String(20), nullable=False, default="pending")
    progress = db.Column(db.Integer, nullable=False, default=0)
    input_payload = db.Column(_JSON, nullable=False, default=dict)
    result_payload = db.Column(_JSON, nullable=False, default=dict)
    error_message = db.Column(db.Text, nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class V2CampaignAsset(db.Model):
    """Generated campaign output linked to a production task or social content item."""
    __tablename__ = "v2_campaign_assets"
    __table_args__ = (
        Index("ix_v2_campaign_assets_campaign_created", "campaign_id", "created_at"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    campaign_id = db.Column(db.String(36), db.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False)
    task_id = db.Column(db.String(36), db.ForeignKey("v2_campaign_tasks.id", ondelete="SET NULL"), nullable=True)
    item_id = db.Column(db.String(36), db.ForeignKey("v2_campaign_items.id", ondelete="SET NULL"), nullable=True)
    asset_type = db.Column(db.String(40), nullable=False)
    title = db.Column(db.String(255), nullable=True)
    content = db.Column(db.Text, nullable=True)
    file_url = db.Column(db.String(1200), nullable=True)
    thumbnail_url = db.Column(db.String(1200), nullable=True)
    metadata_json = db.Column(_JSON, nullable=False, default=dict)
    provider = db.Column(db.String(100), nullable=True)
    generation_seconds = db.Column(db.Float, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)



class V2SocialAutomationSettings(db.Model):
    """Tenant-owned controls for autonomous social content and publishing."""
    __tablename__ = "v2_social_automation_settings"
    __table_args__ = (
        UniqueConstraint("tenant_id", name="uq_v2_social_settings_tenant"),
        CheckConstraint("monthly_video_budget >= 0", name="ck_v2_social_video_budget"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    emergency_paused = db.Column(db.Boolean, nullable=False, default=False)
    channel_enabled = db.Column(_JSON, nullable=False, default=lambda: {"facebook": True, "linkedin": True})
    daily_limits = db.Column(_JSON, nullable=False, default=lambda: {"facebook": 1, "linkedin": 1})
    posting_hours = db.Column(_JSON, nullable=False, default=list)
    timezone_name = db.Column(db.String(80), nullable=False, default="Africa/Lagos")
    pillar_ratios = db.Column(_JSON, nullable=False, default=lambda: {
        "education": 25, "demo": 20, "industry_insights": 15,
        "product_updates": 15, "community": 10, "case_study": 10, "promotion": 5,
    })
    media_generation = db.Column(_JSON, nullable=False, default=lambda: {"image": True, "video": True})
    model_preferences = db.Column(_JSON, nullable=False, default=dict)
    monthly_video_budget = db.Column(db.Integer, nullable=False, default=20)
    notifications = db.Column(_JSON, nullable=False, default=lambda: {"on_publish": True, "on_failure": True})
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class V2Workflow(db.Model):
    __tablename__ = "v2_workflows"
    __table_args__ = (
        CheckConstraint("status IN ('draft','active','paused','archived')", name="ck_v2_workflows_status"),
        Index("ix_v2_workflows_tenant_status", "tenant_id", "status"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = db.Column(db.String(160), nullable=False)
    description = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="draft")
    current_version = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)


class V2WorkflowVersion(db.Model):
    __tablename__ = "v2_workflow_versions"
    __table_args__ = (
        UniqueConstraint("workflow_id", "version", name="uq_v2_workflow_version"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    workflow_id = db.Column(db.String(36), db.ForeignKey("v2_workflows.id", ondelete="CASCADE"), nullable=False)
    version = db.Column(db.Integer, nullable=False)
    definition = db.Column(_JSON, nullable=False, default=dict)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2WorkflowRun(db.Model):
    __tablename__ = "v2_workflow_runs"
    __table_args__ = (
        CheckConstraint("status IN ('queued','running','waiting','succeeded','failed','cancelled')", name="ck_v2_workflow_runs_status"),
        Index("ix_v2_workflow_runs_tenant_status", "tenant_id", "status"),
        Index("ix_v2_workflow_runs_lease", "status", "lease_expires_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    workflow_id = db.Column(db.String(36), db.ForeignKey("v2_workflows.id", ondelete="CASCADE"), nullable=False)
    workflow_version_id = db.Column(db.String(36), db.ForeignKey("v2_workflow_versions.id", ondelete="RESTRICT"), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    trigger_payload = db.Column(_JSON, nullable=False, default=dict)
    context = db.Column(_JSON, nullable=False, default=dict)
    status = db.Column(db.String(20), nullable=False, default="queued")
    idempotency_key = db.Column(db.String(200), nullable=False, unique=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    available_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    lease_owner = db.Column(db.String(120), nullable=True)
    lease_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error_code = db.Column(db.String(80), nullable=True)
    last_error_message = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2JobOutbox(db.Model):
    __tablename__ = "v2_job_outbox"
    __table_args__ = (
        UniqueConstraint("dedupe_key", name="uq_v2_job_outbox_dedupe"),
        Index("ix_v2_job_outbox_ready", "status", "available_at"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    topic = db.Column(db.String(120), nullable=False)
    payload = db.Column(_JSON, nullable=False, default=dict)
    dedupe_key = db.Column(db.String(220), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    attempts = db.Column(db.Integer, nullable=False, default=0)
    available_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    lease_owner = db.Column(db.String(120), nullable=True)
    lease_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)



class V2LegacyImportMap(db.Model):
    """Idempotency ledger and immutable source snapshot for legacy imports."""
    __tablename__ = "v2_legacy_import_map"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "source_table", "source_id",
            name="uq_v2_legacy_import_source",
        ),
        CheckConstraint(
            "import_status IN ('imported','review_required','snapshot_only')",
            name="ck_v2_legacy_import_status",
        ),
        Index("ix_v2_legacy_import_tenant_status", "tenant_id", "import_status"),
    )

    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_table = db.Column(db.String(80), nullable=False)
    source_id = db.Column(db.String(120), nullable=False)
    target_table = db.Column(db.String(80), nullable=True)
    target_id = db.Column(db.String(120), nullable=True)
    import_status = db.Column(db.String(24), nullable=False)
    source_fingerprint = db.Column(db.String(64), nullable=False)
    source_snapshot = db.Column(_JSON, nullable=False, default=dict)
    review_reason = db.Column(db.Text, nullable=True)
    imported_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
