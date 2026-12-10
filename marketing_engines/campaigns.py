"""Campaign item authoring, approval and dispatch primitives."""
from copy import deepcopy
from datetime import datetime, timezone
from sqlalchemy import select

from models import db
from marketing_engines.services import DomainError, utcnow
from marketing_engines.v2_models import V2Campaign, V2CampaignItem, V2CampaignTask, V2CampaignAsset, V2JobOutbox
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
    if (campaign.brief or {}).get("campaign_type") == "production":
        raise DomainError("Production campaign task execution is not connected yet; tasks can be tracked, but this campaign cannot be queued for publishing.")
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


TASK_TYPES = {"strategy", "research", "blog", "social_copy", "image", "video", "voice", "review", "custom"}
TASK_STATUSES = {"pending", "running", "retrying", "completed", "failed", "cancelled", "paused"}


def _owned_campaign(tenant_id, campaign_id, lock=False):
    query = select(V2Campaign).where(
        V2Campaign.id == campaign_id, V2Campaign.tenant_id == tenant_id
    )
    if lock:
        query = query.with_for_update()
    campaign = db.session.execute(query).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")
    return campaign


def create_campaign_task(*, tenant_id, campaign_id, name, task_type, provider=None,
                         priority=0, input_payload=None):
    campaign = _owned_campaign(tenant_id, campaign_id, lock=True)
    if campaign.status not in ("draft", "approved", "paused"):
        raise DomainError("Tasks can only be added to a draft, approved or paused campaign.")
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 255:
        raise DomainError("Task name must be between 1 and 255 characters.")
    if task_type not in TASK_TYPES:
        raise DomainError("Unsupported campaign task type.")
    if isinstance(priority, bool) or not isinstance(priority, int) or priority < 0 or priority > 1000:
        raise DomainError("Task priority must be an integer between 0 and 1000.")
    if input_payload is not None and not isinstance(input_payload, dict):
        raise DomainError("Task input must be a JSON object.")
    task = V2CampaignTask(
        campaign_id=campaign.id, name=name.strip(), task_type=task_type,
        provider=(provider or "").strip()[:80] or None,
        priority=priority, input_payload=deepcopy(input_payload or {}),
        result_payload={}, status="pending", progress=0,
    )
    db.session.add(task)
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="task.created", payload={"task_type": task_type, "name": task.name},
        actor_id=tenant_id,
    ))
    db.session.flush()
    return task


def update_campaign_task(*, tenant_id, campaign_id, task_id, status=None,
                         progress=None, result_payload=None, error_message=None):
    campaign = _owned_campaign(tenant_id, campaign_id, lock=True)
    task = db.session.execute(select(V2CampaignTask).where(
        V2CampaignTask.id == task_id, V2CampaignTask.campaign_id == campaign.id
    ).with_for_update()).scalar_one_or_none()
    if task is None:
        raise DomainError("Campaign task not found.")
    allowed_transitions = {
        "pending": {"running", "cancelled"},
        "running": {"completed", "failed", "retrying", "paused", "cancelled"},
        "retrying": {"running", "failed", "cancelled"},
        "paused": {"running", "cancelled"},
        "failed": {"retrying", "cancelled"},
        "completed": set(),
        "cancelled": set(),
    }
    if status is not None:
        if status not in TASK_STATUSES:
            raise DomainError("Invalid campaign task status.")
        if status != task.status and status not in allowed_transitions[task.status]:
            raise DomainError(f"Cannot change task from {task.status} to {status}.")
        task.status = status
        if status == "running" and task.started_at is None:
            task.started_at = utcnow()
        if status == "completed":
            task.progress = 100
            task.completed_at = utcnow()
            task.error_message = None
        elif status in ("failed", "cancelled"):
            task.completed_at = utcnow()
    if progress is not None:
        if isinstance(progress, bool) or not isinstance(progress, int) or not 0 <= progress <= 100:
            raise DomainError("Task progress must be an integer from 0 to 100.")
        if task.status in ("completed", "cancelled"):
            raise DomainError("Completed or cancelled tasks cannot change progress.")
        task.progress = progress
    if task.status == "completed":
        task.progress = 100
    if result_payload is not None:
        if not isinstance(result_payload, dict):
            raise DomainError("Task result must be a JSON object.")
        task.result_payload = deepcopy(result_payload)
    if error_message is not None:
        task.error_message = str(error_message)[:4000] or None
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="task.updated",
        payload={"task_id": task.id, "status": task.status, "progress": task.progress},
        actor_id=tenant_id,
    ))
    if (campaign.brief or {}).get("campaign_type") == "production" and campaign.status in ("approved", "running", "paused"):
        all_tasks = V2CampaignTask.query.filter_by(campaign_id=campaign.id).all()
        if all_tasks and all(row.status == "completed" for row in all_tasks):
            campaign.status = "completed"
            campaign.completed_at = utcnow()
            db.session.add(V2CampaignEvent(
                campaign_id=campaign.id, tenant_id=tenant_id,
                event_type="campaign.completed", payload={"completed_tasks": len(all_tasks)},
                actor_id=tenant_id,
            ))
        elif all_tasks and all(row.status in ("completed", "failed", "cancelled") for row in all_tasks) and any(row.status == "failed" for row in all_tasks):
            campaign.status = "failed"
            campaign.completed_at = utcnow()
        elif any(row.status == "running" for row in all_tasks) and campaign.status != "paused":
            campaign.status = "running"
            campaign.started_at = campaign.started_at or utcnow()
    db.session.flush()
    return task


def create_campaign_asset(*, tenant_id, campaign_id, asset_type, title=None,
                          content=None, file_url=None, thumbnail_url=None,
                          metadata=None, provider=None, generation_seconds=None,
                          task_id=None, item_id=None):
    campaign = _owned_campaign(tenant_id, campaign_id)
    if not isinstance(asset_type, str) or asset_type not in {"text", "image", "video", "audio", "document", "social_post"}:
        raise DomainError("Unsupported campaign asset type.")
    if not any((content, file_url, thumbnail_url)):
        raise DomainError("Campaign asset must contain text or a media URL.")
    for value in (file_url, thumbnail_url):
        if value and (not isinstance(value, str) or not value.startswith("https://")):
            raise DomainError("Campaign asset URLs must use HTTPS.")
    if metadata is not None and not isinstance(metadata, dict):
        raise DomainError("Asset metadata must be a JSON object.")
    if title is not None and not isinstance(title, str):
        raise DomainError("Asset title must be text.")
    if content is not None and not isinstance(content, str):
        raise DomainError("Asset content must be text.")
    if provider is not None and not isinstance(provider, str):
        raise DomainError("Asset provider must be text.")
    if task_id:
        task = db.session.execute(select(V2CampaignTask).where(
            V2CampaignTask.id == task_id, V2CampaignTask.campaign_id == campaign.id
        )).scalar_one_or_none()
        if task is None:
            raise DomainError("Campaign task not found.")
    if item_id:
        item = db.session.execute(select(V2CampaignItem).where(
            V2CampaignItem.id == item_id, V2CampaignItem.campaign_id == campaign.id
        )).scalar_one_or_none()
        if item is None:
            raise DomainError("Campaign item not found.")
    if generation_seconds is not None and (isinstance(generation_seconds, bool) or not isinstance(generation_seconds, (int, float)) or generation_seconds < 0):
        raise DomainError("generation_seconds must be a non-negative number.")
    asset = V2CampaignAsset(
        campaign_id=campaign.id, task_id=task_id, item_id=item_id,
        asset_type=asset_type, title=(title or "")[:255] or None,
        content=content, file_url=file_url, thumbnail_url=thumbnail_url,
        metadata_json=deepcopy(metadata or {}), provider=(provider or "")[:100] or None,
        generation_seconds=generation_seconds,
    )
    db.session.add(asset)
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="asset.created", payload={"asset_type": asset_type, "task_id": task_id, "item_id": item_id},
        actor_id=tenant_id,
    ))
    db.session.flush()
    return asset


def set_campaign_execution_state(*, tenant_id, campaign_id, action):
    campaign = _owned_campaign(tenant_id, campaign_id, lock=True)
    transitions = {
        "pause": ("running", "paused"),
        "resume": ("paused", "running"),
        "cancel": (("draft", "pending_approval", "approved", "scheduled", "running", "paused"), "cancelled"),
    }
    if action not in transitions:
        raise DomainError("Unsupported campaign state action.")
    expected, target = transitions[action]
    if isinstance(expected, tuple):
        if campaign.status not in expected:
            raise DomainError(f"Cannot cancel a campaign in status {campaign.status}.")
    elif campaign.status != expected:
        raise DomainError(f"Cannot {action} a campaign in status {campaign.status}.")
    campaign.status = target
    if action == "pause":
        V2CampaignTask.query.filter_by(campaign_id=campaign.id, status="running").update(
            {"status": "paused"}, synchronize_session=False
        )
    if action == "resume":
        campaign.started_at = campaign.started_at or utcnow()
        V2CampaignTask.query.filter_by(campaign_id=campaign.id, status="paused").update(
            {"status": "running"}, synchronize_session=False
        )
        if (campaign.brief or {}).get("campaign_type") != "production":
            db.session.add(V2JobOutbox(
                tenant_id=tenant_id, topic="campaign.execute",
                payload={"campaign_id": campaign.id},
                dedupe_key=f"campaign.execute:{campaign.id}:resume:{utcnow().timestamp()}",
                status="pending", available_at=utcnow(),
            ))
    if action == "cancel":
        V2CampaignTask.query.filter(
            V2CampaignTask.campaign_id == campaign.id,
            V2CampaignTask.status.in_(("pending", "running", "retrying", "paused")),
        ).update({"status": "cancelled", "completed_at": utcnow()}, synchronize_session=False)
        V2CampaignItem.query.filter(
            V2CampaignItem.campaign_id == campaign.id,
            V2CampaignItem.status.in_(("draft", "pending_approval", "approved", "scheduled")),
        ).update({"status": "cancelled"}, synchronize_session=False)
        pending_jobs = V2JobOutbox.query.filter_by(
            tenant_id=tenant_id, topic="campaign.execute", status="pending"
        ).all()
        for job in pending_jobs:
            if (job.payload or {}).get("campaign_id") == campaign.id:
                job.status = "cancelled"
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type=f"campaign.{action}d" if action != "cancel" else "campaign.cancelled",
        payload={"status": target}, actor_id=tenant_id,
    ))
    db.session.flush()
    return campaign


def campaign_progress(tenant_id, campaign_id):
    campaign = _owned_campaign(tenant_id, campaign_id)
    tasks = V2CampaignTask.query.filter_by(campaign_id=campaign.id).all()
    if not tasks:
        return {"progress": 0, "total_tasks": 0, "completed_tasks": 0,
                "failed_tasks": 0, "remaining_tasks": 0, "current_task": None}
    completed = sum(1 for task in tasks if task.status == "completed")
    failed = sum(1 for task in tasks if task.status == "failed")
    progress = round(sum(task.progress for task in tasks) / len(tasks))
    active = next((task.name for task in sorted(tasks, key=lambda row: row.priority)
                   if task.status in ("running", "retrying")), None)
    return {"progress": progress, "total_tasks": len(tasks),
            "completed_tasks": completed, "failed_tasks": failed,
            "remaining_tasks": len(tasks) - completed - failed,
            "current_task": active}


def update_campaign_item(*, tenant_id, item_id, content):
    if not isinstance(content, dict):
        raise DomainError("Campaign item content must be an object.")
    item = db.session.execute(
        select(V2CampaignItem)
        .join(V2Campaign, V2Campaign.id == V2CampaignItem.campaign_id)
        .where(V2CampaignItem.id == item_id, V2Campaign.tenant_id == tenant_id)
        .with_for_update()
    ).scalar_one_or_none()
    if item is None:
        raise DomainError("Campaign item not found.")
    if item.status not in ("draft", "approved"):
        raise DomainError("Only draft or approved campaign items can be edited.")
    item.content = deepcopy(content)
    if item.status == "approved":
        item.status = "draft"
    db.session.add(V2CampaignEvent(
        campaign_id=item.campaign_id, tenant_id=tenant_id,
        event_type="item.updated", payload={"item_id": item.id}, actor_id=tenant_id,
    ))
    db.session.flush()
    return item


def cancel_campaign_item(*, tenant_id, item_id):
    item = db.session.execute(
        select(V2CampaignItem)
        .join(V2Campaign, V2Campaign.id == V2CampaignItem.campaign_id)
        .where(V2CampaignItem.id == item_id, V2Campaign.tenant_id == tenant_id)
        .with_for_update()
    ).scalar_one_or_none()
    if item is None:
        raise DomainError("Campaign item not found.")
    if item.status not in ("draft", "pending_approval", "approved", "scheduled"):
        raise DomainError("Only unpublished campaign items can be cancelled.")
    item.status = "cancelled"
    db.session.add(V2CampaignEvent(
        campaign_id=item.campaign_id, tenant_id=tenant_id,
        event_type="item.cancelled", payload={"item_id": item.id}, actor_id=tenant_id,
    ))
    db.session.flush()
    return item


def schedule_campaign_item(*, tenant_id, item_id, scheduled_at):
    if not isinstance(scheduled_at, datetime) or scheduled_at.tzinfo is None:
        raise DomainError("scheduled_at must be a timezone-aware datetime.")
    if scheduled_at <= utcnow():
        raise DomainError("Campaign item schedule must be in the future.")
    item = db.session.execute(
        select(V2CampaignItem)
        .join(V2Campaign, V2Campaign.id == V2CampaignItem.campaign_id)
        .where(V2CampaignItem.id == item_id, V2Campaign.tenant_id == tenant_id)
        .with_for_update()
    ).scalar_one_or_none()
    if item is None:
        raise DomainError("Campaign item not found.")
    if item.status != "approved":
        raise DomainError("Only approved campaign items can be scheduled.")
    campaign = _owned_campaign(tenant_id, item.campaign_id, lock=True)
    if campaign.status not in ("approved", "scheduled"):
        raise DomainError("Campaign must be approved before scheduling an item.")
    item.status = "scheduled"
    item.scheduled_at = scheduled_at.astimezone(timezone.utc)
    campaign.status = "scheduled"
    dispatch_at = item.scheduled_at
    if campaign.scheduled_at and campaign.scheduled_at > dispatch_at:
        dispatch_at = campaign.scheduled_at
    schedule_key = f"campaign.execute:{campaign.id}:item-schedule:{dispatch_at.isoformat()}"
    existing_schedule = db.session.execute(
        select(V2JobOutbox).where(V2JobOutbox.dedupe_key == schedule_key)
    ).scalar_one_or_none()
    if existing_schedule is None:
        db.session.add(V2JobOutbox(
            tenant_id=tenant_id, topic="campaign.execute",
            payload={"campaign_id": campaign.id},
            dedupe_key=schedule_key, status="pending", available_at=dispatch_at,
        ))
    db.session.add(V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=tenant_id,
        event_type="item.scheduled",
        payload={"item_id": item.id, "scheduled_at": item.scheduled_at.isoformat()},
        actor_id=tenant_id,
    ))
    db.session.flush()
    return campaign, item


def generate_social_campaign_batch(*, tenant_id, campaign_id, channels=None, posts_per_channel=1):
    campaign = _owned_campaign(tenant_id, campaign_id)
    if campaign.status not in ("draft", "pending_approval", "approved"):
        raise DomainError("Social campaign content can only be generated before execution.")
    if (campaign.brief or {}).get("campaign_type") not in ("social", "marketing"):
        raise DomainError("Batch social post generation requires a social or marketing campaign.")
    if isinstance(posts_per_channel, bool) or not isinstance(posts_per_channel, int) or not 1 <= posts_per_channel <= 10:
        raise DomainError("posts_per_channel must be between 1 and 10.")
    if channels is None:
        channels = (campaign.brief or {}).get("platforms") or ["facebook", "linkedin"]
    if not isinstance(channels, list) or not channels or len(channels) > 7:
        raise DomainError("Select between 1 and 7 social channels.")
    if any(channel not in {"facebook", "instagram", "linkedin", "x"} for channel in channels):
        raise DomainError("One or more selected social channels are unsupported.")
    brief = campaign.brief or {}
    creative_brief = "\\n".join(str(brief.get(key) or "") for key in (
        "business_goal", "target_audience", "content_strategy", "creative_requirements"
    )).strip()
    if not creative_brief:
        creative_brief = campaign.objective
    created = []
    for channel in channels:
        for index in range(posts_per_channel):
            item = generate_campaign_item_content(
                tenant_id=tenant_id, campaign_id=campaign.id, channel=channel,
                content_kind="post",
                creative_brief=f"{creative_brief}\\nCreate post {index + 1} of {posts_per_channel} for {channel}. Give it a distinct angle.",
            )
            created.append(item)
    return created
