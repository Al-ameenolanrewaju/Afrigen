"""Additional v2 records for approvals, delivery, workflow steps and audit events."""
from datetime import datetime, timezone
import uuid

from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from models import db
from marketing_engines.v2_models import _JSON, _utcnow, _uuid


class V2CampaignApproval(db.Model):
    __tablename__ = "v2_campaign_approvals"
    __table_args__ = (
        Index("ix_v2_campaign_approvals_campaign", "campaign_id", "created_at"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    campaign_id = db.Column(db.String(36), db.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    decision = db.Column(db.String(20), nullable=False)
    note = db.Column(db.Text, nullable=True)
    decided_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2CampaignDelivery(db.Model):
    __tablename__ = "v2_campaign_deliveries"
    __table_args__ = (
        CheckConstraint("status IN ('pending','leased','published','failed','cancelled','unknown')", name="ck_v2_campaign_delivery_status"),
        UniqueConstraint("idempotency_key", name="uq_v2_campaign_delivery_idempotency"),
        Index("ix_v2_campaign_deliveries_ready", "status", "scheduled_at"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    campaign_item_id = db.Column(db.String(36), db.ForeignKey("v2_campaign_items.id", ondelete="CASCADE"), nullable=False)
    provider = db.Column(db.String(40), nullable=False)
    connected_account_id = db.Column(db.Integer, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="pending")
    idempotency_key = db.Column(db.String(220), nullable=False)
    scheduled_at = db.Column(db.DateTime(timezone=True), nullable=True)
    provider_reference = db.Column(db.String(255), nullable=True)
    response_metadata = db.Column(_JSON, nullable=False, default=dict)
    attempts = db.Column(db.Integer, nullable=False, default=0)
    lease_owner = db.Column(db.String(120), nullable=True)
    lease_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error = db.Column(db.Text, nullable=True)
    published_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2CampaignEvent(db.Model):
    __tablename__ = "v2_campaign_events"
    __table_args__ = (Index("ix_v2_campaign_events_campaign_time", "campaign_id", "created_at"),)
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    campaign_id = db.Column(db.String(36), db.ForeignKey("v2_campaigns.id", ondelete="CASCADE"), nullable=False)
    tenant_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    event_type = db.Column(db.String(80), nullable=False)
    payload = db.Column(_JSON, nullable=False, default=dict)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)


class V2WorkflowStep(db.Model):
    __tablename__ = "v2_workflow_steps"
    __table_args__ = (
        CheckConstraint("status IN ('pending','running','waiting','succeeded','failed','skipped','cancelled')", name="ck_v2_workflow_step_status"),
        UniqueConstraint("run_id", "step_key", name="uq_v2_workflow_step_key"),
        Index("ix_v2_workflow_steps_run_status", "run_id", "status"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    run_id = db.Column(db.String(36), db.ForeignKey("v2_workflow_runs.id", ondelete="CASCADE"), nullable=False)
    step_key = db.Column(db.String(120), nullable=False)
    step_type = db.Column(db.String(60), nullable=False)
    position = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="pending")
    input_payload = db.Column(_JSON, nullable=False, default=dict)
    output_payload = db.Column(_JSON, nullable=False, default=dict)
    idempotency_key = db.Column(db.String(220), nullable=False, unique=True)
    available_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    last_error = db.Column(db.Text, nullable=True)


class V2WorkflowStepAttempt(db.Model):
    __tablename__ = "v2_workflow_step_attempts"
    __table_args__ = (
        UniqueConstraint("step_id", "attempt_number", name="uq_v2_step_attempt_number"),
        Index("ix_v2_step_attempts_step", "step_id", "created_at"),
    )
    id = db.Column(db.String(36), primary_key=True, default=_uuid)
    step_id = db.Column(db.String(36), db.ForeignKey("v2_workflow_steps.id", ondelete="CASCADE"), nullable=False)
    attempt_number = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(20), nullable=False)
    input_snapshot = db.Column(_JSON, nullable=False, default=dict)
    output_snapshot = db.Column(_JSON, nullable=False, default=dict)
    error_code = db.Column(db.String(80), nullable=True)
    error_message = db.Column(db.Text, nullable=True)
    started_at = db.Column(db.DateTime(timezone=True), nullable=True)
    finished_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=_utcnow)
