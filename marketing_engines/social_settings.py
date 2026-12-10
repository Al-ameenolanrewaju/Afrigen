"""Tenant-scoped social automation preferences with strict validation."""
from copy import deepcopy
from datetime import timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from models import db
from marketing_engines.services import DomainError, utcnow
from marketing_engines.v2_models import V2SocialAutomationSettings, V2Campaign, V2CampaignItem, V2JobOutbox
from marketing_engines.v2_execution_models import V2CampaignEvent


CHANNELS = {"facebook", "linkedin", "instagram", "x"}
PILLARS = {"education", "demo", "industry_insights", "product_updates", "community", "case_study", "promotion"}


def get_or_create_social_settings(tenant_id):
    settings = V2SocialAutomationSettings.query.filter_by(tenant_id=tenant_id).first()
    if settings is None:
        settings = V2SocialAutomationSettings(tenant_id=tenant_id)
        db.session.add(settings)
        db.session.flush()
    return settings


def update_social_settings(*, tenant_id, data):
    if not isinstance(data, dict):
        raise DomainError("Settings payload must be a JSON object.")
    settings = get_or_create_social_settings(tenant_id)

    for key in ("enabled", "emergency_paused"):
        if key in data:
            if not isinstance(data[key], bool):
                raise DomainError(f"{key} must be true or false.")
            setattr(settings, key, data[key])

    if "channel_enabled" in data:
        value = data["channel_enabled"]
        if not isinstance(value, dict) or set(value) - CHANNELS or any(not isinstance(v, bool) for v in value.values()):
            raise DomainError("channel_enabled must map supported channel names to booleans.")
        settings.channel_enabled = {**(settings.channel_enabled or {}), **value}

    if "daily_limits" in data:
        value = data["daily_limits"]
        if not isinstance(value, dict) or set(value) - CHANNELS:
            raise DomainError("daily_limits must map supported channels to limits.")
        for channel, limit in value.items():
            if isinstance(limit, bool) or not isinstance(limit, int) or not 0 <= limit <= 100:
                raise DomainError("Daily limits must be integers from 0 to 100.")
        settings.daily_limits = {**(settings.daily_limits or {}), **value}

    if "posting_hours" in data:
        value = data["posting_hours"]
        if not isinstance(value, list) or len(value) > 7:
            raise DomainError("posting_hours must be a list containing 0 to 7 UTC hour values; an empty list disables the posting window.")
        if any(isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23 for hour in value):
            raise DomainError("Posting hours must be integers from 0 to 23.")
        settings.posting_hours = list(value)

    if "timezone_name" in data:
        value = data["timezone_name"]
        if not isinstance(value, str) or len(value) > 80:
            raise DomainError("timezone_name must be a valid timezone.")
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError:
            raise DomainError("timezone_name must be a valid IANA timezone.")
        settings.timezone_name = value

    if "pillar_ratios" in data:
        value = data["pillar_ratios"]
        if not isinstance(value, dict) or set(value) - PILLARS or not value:
            raise DomainError("pillar_ratios contains unsupported content pillars.")
        if any(isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 100 for v in value.values()):
            raise DomainError("Pillar ratios must be integer percentages from 0 to 100.")
        if sum(value.values()) != 100:
            raise DomainError("Pillar ratios must total exactly 100.")
        settings.pillar_ratios = deepcopy(value)

    if "media_generation" in data:
        value = data["media_generation"]
        if not isinstance(value, dict) or set(value) - {"image", "video"} or any(not isinstance(v, bool) for v in value.values()):
            raise DomainError("media_generation supports image and video boolean settings.")
        settings.media_generation = {**(settings.media_generation or {}), **value}

    if "model_preferences" in data:
        value = data["model_preferences"]
        if not isinstance(value, dict) or any(not isinstance(k, str) or not isinstance(v, str) or len(v) > 150 for k, v in value.items()):
            raise DomainError("model_preferences must contain text keys and model names.")
        settings.model_preferences = {**(settings.model_preferences or {}), **value}

    if "monthly_video_budget" in data:
        value = data["monthly_video_budget"]
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 1000:
            raise DomainError("monthly_video_budget must be an integer from 0 to 1000.")
        settings.monthly_video_budget = value

    if "notifications" in data:
        value = data["notifications"]
        if not isinstance(value, dict) or set(value) - {"on_publish", "on_failure"} or any(not isinstance(v, bool) for v in value.values()):
            raise DomainError("notifications supports on_publish and on_failure booleans.")
        settings.notifications = {**(settings.notifications or {}), **value}

    settings.updated_at = utcnow()
    db.session.flush()

    # Resume only campaigns that this settings guard itself paused. A manual
    # campaign pause is never overridden by changing account preferences.
    if settings.enabled and not settings.emergency_paused:
        paused_campaigns = V2Campaign.query.filter_by(
            tenant_id=tenant_id, status="paused"
        ).all()
        for campaign in paused_campaigns:
            brief = campaign.brief or {}
            if brief.get("_social_settings_paused") is not True:
                continue
            pending_items = V2CampaignItem.query.filter(
                V2CampaignItem.campaign_id == campaign.id,
                V2CampaignItem.status.in_(("approved", "scheduled")),
            ).all()
            if any(not (settings.channel_enabled or {}).get(item.channel, True) for item in pending_items):
                continue
            previous = brief.get("_social_settings_previous_status")
            campaign.status = previous if previous in ("approved", "scheduled", "running") else "approved"
            clean_brief = dict(brief)
            clean_brief.pop("_social_settings_paused", None)
            clean_brief.pop("_social_settings_previous_status", None)
            campaign.brief = clean_brief
            dispatch_at = utcnow()
            campaign_schedule = campaign.scheduled_at
            if campaign_schedule and campaign_schedule.tzinfo is None:
                campaign_schedule = campaign_schedule.replace(tzinfo=timezone.utc)
            if campaign_schedule and campaign_schedule > dispatch_at:
                dispatch_at = campaign_schedule
            db.session.add(V2JobOutbox(
                tenant_id=tenant_id, topic="campaign.execute",
                payload={"campaign_id": campaign.id},
                dedupe_key=f"campaign.execute:{campaign.id}:settings-resume:{utcnow().timestamp()}",
                status="pending", available_at=dispatch_at,
            ))
            db.session.add(V2CampaignEvent(
                campaign_id=campaign.id, tenant_id=tenant_id,
                event_type="campaign.resumed_by_social_settings",
                payload={"status": campaign.status}, actor_id=tenant_id,
            ))
    db.session.flush()
    return settings


def serialize_social_settings(settings):
    return {
        "enabled": settings.enabled,
        "emergency_paused": settings.emergency_paused,
        "channel_enabled": settings.channel_enabled or {},
        "daily_limits": settings.daily_limits or {},
        "posting_hours": settings.posting_hours or [],
        "timezone_name": settings.timezone_name,
        "pillar_ratios": settings.pillar_ratios or {},
        "media_generation": settings.media_generation or {},
        "model_preferences": settings.model_preferences or {},
        "monthly_video_budget": settings.monthly_video_budget,
        "notifications": settings.notifications or {},
        "updated_at": settings.updated_at.isoformat() if settings.updated_at else None,
    }
