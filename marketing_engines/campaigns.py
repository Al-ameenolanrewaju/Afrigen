"""Campaign item authoring, approval and dispatch primitives."""
from copy import deepcopy
from datetime import datetime, timezone
from sqlalchemy import select

from models import db
from marketing_engines.services import DomainError, utcnow
from marketing_engines.v2_models import V2Campaign, V2CampaignItem, V2JobOutbox
from marketing_engines.v2_execution_models import V2CampaignEvent, V2CampaignApproval, V2CampaignDelivery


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
    if campaign.status == "scheduled" and campaign.scheduled_at and (campaign.scheduled_at.replace(tzinfo=timezone.utc) if campaign.scheduled_at.tzinfo is None else campaign.scheduled_at) > utcnow():
        raise DomainError("Campaign execution time has not arrived.")
    approved_items = db.session.query(V2CampaignItem).filter(
        V2CampaignItem.campaign_id == campaign.id,
        V2CampaignItem.status.in_(("approved", "scheduled")),
    ).count()
    if approved_items == 0:
        raise DomainError("Approve at least one campaign item before execution.")
    existing_job = db.session.execute(
        select(V2JobOutbox).where(
            V2JobOutbox.dedupe_key == f"campaign.execute:{campaign.id}"
        )
    ).scalar_one_or_none()
    if campaign.status == "scheduled" and existing_job is not None:
        return campaign
    campaign.status = "running"
    campaign.started_at = campaign.started_at or utcnow()
    if existing_job is None:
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
    event = V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="campaign.approved", payload={}, actor_id=actor_id,
    )
    db.session.add(event)
    db.session.flush()
    from marketing_engines.automation import fire_event_workflows
    fire_event_workflows(
        tenant_id=tenant_id, event_type="campaign.approved",
        event_id=event.id, payload={"campaign_id": campaign.id},
    )
    db.session.flush()
    return campaign


def generate_campaign_item_content(*, tenant_id, campaign_id, channel, content_kind, creative_brief):
    campaign = db.session.execute(
        select(V2Campaign).where(
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")
    if campaign.status not in ("draft", "pending_approval", "approved"):
        raise DomainError("Campaign content cannot be generated after execution starts.")
    if channel not in ALLOWED_CHANNELS:
        raise DomainError("Unsupported campaign channel.")
    if content_kind not in ALLOWED_CONTENT_KINDS:
        raise DomainError("Unsupported campaign content kind.")
    if not isinstance(creative_brief, str) or not creative_brief.strip():
        raise DomainError("A creative brief is required for content generation.")
    if len(creative_brief) > 8000:
        raise DomainError("Creative brief must be 8000 characters or fewer.")
    from services.provider_manager import provider_manager
    brand = campaign.brand_snapshot or {}
    prompt = (
        "Create one publication-ready marketing asset. Return only valid JSON with "
        "keys caption, hashtags, call_to_action, and title. Do not invent factual "
        "claims, prices, testimonials, or guarantees.\n"
        f"Channel: {channel}\nFormat: {content_kind}\n"
        f"Campaign title: {campaign.title}\nObjective: {campaign.objective}\n"
        f"Brand identity and voice: {brand}\n"
        f"Creative brief: {creative_brief.strip()}"
    )
    raw = provider_manager.generate_text("Campaign creative", [
        {"role": "system", "content": "You are a careful marketing copywriter. Output valid JSON only."},
        {"role": "user", "content": prompt},
    ])
    import json
    try:
        generated = json.loads(raw)
    except (TypeError, ValueError):
        raise DomainError("Content generation returned invalid structured content.")
    if not isinstance(generated, dict) or not isinstance(generated.get("caption"), str) or not generated["caption"].strip():
        raise DomainError("Content generation did not return a usable caption.")
    generated["caption"] = generated["caption"].strip()
    return create_campaign_item(
        tenant_id=tenant_id, campaign_id=campaign_id,
        channel=channel, content_kind=content_kind, content=generated,
    )



def retry_campaign_delivery(*, tenant_id, campaign_id, item_id, confirmed_not_published):
    if confirmed_not_published is not True:
        raise DomainError("Explicit confirmation that the post is not published is required.")
    item = db.session.execute(
        select(V2CampaignItem)
        .join(V2Campaign, V2Campaign.id == V2CampaignItem.campaign_id)
        .where(
            V2CampaignItem.id == item_id,
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if item is None:
        raise DomainError("Campaign item not found.")
    delivery = db.session.execute(
        select(V2CampaignDelivery).where(
            V2CampaignDelivery.campaign_item_id == item.id
        ).with_for_update()
    ).scalar_one_or_none()
    if delivery is None or delivery.status not in ("failed", "unknown"):
        raise DomainError("Only failed or uncertain deliveries can be manually retried.")
    campaign = db.session.execute(
        select(V2Campaign).where(
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")

    delivery.status = "pending"
    delivery.last_error = None
    delivery.lease_owner = None
    delivery.lease_expires_at = None
    item.status = "approved"
    campaign.status = "approved"
    campaign.completed_at = None
    retry_key = f"campaign.execute:{campaign.id}:manual-retry:{delivery.id}:{delivery.attempts + 1}"
    db.session.add(V2JobOutbox(
        tenant_id=tenant_id,
        topic="campaign.execute",
        payload={"campaign_id": campaign.id},
        dedupe_key=retry_key,
        status="pending",
        available_at=utcnow(),
    ))
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="delivery.manual_retry_requested",
        payload={"item_id": item.id, "delivery_id": delivery.id},
        actor_id=tenant_id,
    ))
    db.session.flush()
    return campaign, item, delivery
