"""Campaign item authoring, approval and dispatch primitives."""
from copy import deepcopy
from datetime import datetime, timezone
from sqlalchemy import select

from models import db
from marketing_engines.services import DomainError, utcnow
from marketing_engines.v2_models import V2Campaign, V2CampaignItem, V2JobOutbox
from marketing_engines.v2_execution_models import V2CampaignEvent, V2CampaignApproval


ALLOWED_CHANNELS = {"facebook", "instagram", "linkedin", "x", "whatsapp", "email", "website"}
ALLOWED_CONTENT_KINDS = {"post", "story", "reel", "video", "image", "email", "article"}


def create_campaign_item(*, tenant_id, campaign_id, channel, content_kind, content):
    campaign = db.session.execute(
        select(V2Campaign).where(
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")
    if campaign.status not in ("draft", "pending_approval", "approved"):
        raise DomainError("Campaign items cannot be changed after scheduling or execution starts.")
    if channel not in ALLOWED_CHANNELS:
        raise DomainError("Unsupported campaign channel.")
    if content_kind not in ALLOWED_CONTENT_KINDS:
        raise DomainError("Unsupported campaign content kind.")
    if not isinstance(content, dict):
        raise DomainError("Campaign item content must be an object.")
    item = V2CampaignItem(
        campaign_id=campaign.id, channel=channel, content_kind=content_kind,
        content=deepcopy(content), status="draft",
    )
    db.session.add(item)
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="item.created", payload={"channel": channel, "content_kind": content_kind},
        actor_id=tenant_id,
    ))
    db.session.flush()
    return item


def approve_campaign_item(*, tenant_id, item_id):
    item = db.session.execute(
        select(V2CampaignItem)
        .join(V2Campaign, V2Campaign.id == V2CampaignItem.campaign_id)
        .where(V2CampaignItem.id == item_id, V2Campaign.tenant_id == tenant_id)
        .with_for_update()
    ).scalar_one_or_none()
    if item is None:
        raise DomainError("Campaign item not found.")
    if item.status != "draft":
        raise DomainError("Only draft campaign items can be approved.")
    item.status = "approved"
    db.session.flush()
    return item


def queue_campaign_execution(*, tenant_id, campaign_id):
    campaign = db.session.execute(
        select(V2Campaign).where(
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")
    if campaign.status not in ("approved", "scheduled"):
        raise DomainError("Campaign must be approved or scheduled before execution.")
    if campaign.status == "scheduled" and campaign.scheduled_at and campaign.scheduled_at > utcnow():
        raise DomainError("Campaign execution time has not arrived.")
    campaign.status = "running"
    campaign.started_at = campaign.started_at or utcnow()
    db.session.add(V2JobOutbox(
        tenant_id=tenant_id,
        topic="campaign.execute",
        payload={"campaign_id": campaign.id},
        dedupe_key=f"campaign.execute:{campaign.id}",
        status="pending",
        available_at=utcnow(),
    ))
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="campaign.queued", payload={}, actor_id=tenant_id,
    ))
    db.session.flush()
    return campaign


def approve_campaign_with_event(*, tenant_id, campaign_id, actor_id, note=None):
    from marketing_engines.services import approve_campaign
    campaign = approve_campaign(tenant_id=tenant_id, campaign_id=campaign_id)
    db.session.add(V2CampaignApproval(
        campaign_id=campaign.id, tenant_id=tenant_id, decision="approved",
        note=(note or "")[:2000] or None, decided_by=actor_id,
    ))
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="campaign.approved", payload={}, actor_id=actor_id,
    ))
    db.session.flush()
    return campaign
