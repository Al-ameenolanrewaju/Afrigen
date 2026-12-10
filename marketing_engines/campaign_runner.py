"""Campaign execution runner; provider adapters are injected and idempotent."""
from datetime import datetime, timedelta, timezone, time
from zoneinfo import ZoneInfo
from sqlalchemy import select, or_, func

from models import db
from marketing_engines.v2_models import V2Campaign, V2CampaignItem, V2JobOutbox, V2SocialAutomationSettings
from marketing_engines.v2_execution_models import V2CampaignDelivery, V2CampaignEvent


def _now():
    return datetime.now(timezone.utc)


def _as_utc(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def execute_campaign(*, campaign_id, publisher_handlers):
    campaign = db.session.execute(
        select(V2Campaign).where(V2Campaign.id == campaign_id).with_for_update()
    ).scalar_one_or_none()
    if campaign is None:
        raise ValueError("Campaign not found.")
    if (campaign.brief or {}).get("campaign_type") == "production":
        raise ValueError("Production task campaigns require their dedicated task executor; refusing to route them through social publishing.")
    if campaign.status in ("completed", "cancelled", "failed"):
        return campaign
    if campaign.status not in ("approved", "scheduled", "running"):
        raise ValueError("Campaign is not approved for execution.")
    if campaign.scheduled_at and _as_utc(campaign.scheduled_at) > _now():
        raise ValueError("Campaign is not due yet.")

    campaign.status = "running"
    campaign.started_at = campaign.started_at or _now()
    db.session.commit()

    items = db.session.execute(
        select(V2CampaignItem).where(
            V2CampaignItem.campaign_id == campaign.id,
            V2CampaignItem.status.in_(("approved", "scheduled", "failed", "publishing")),
            or_(V2CampaignItem.scheduled_at.is_(None), V2CampaignItem.scheduled_at <= _now()),
        ).order_by(V2CampaignItem.created_at.asc())
    ).scalars().all()

    failures = []
    for item in items:
        db.session.refresh(campaign)
        if campaign.status in ("paused", "cancelled"):
            return campaign
        social_settings = V2SocialAutomationSettings.query.filter_by(
            tenant_id=campaign.tenant_id
        ).with_for_update().first()
        if social_settings and (
            not social_settings.enabled
            or social_settings.emergency_paused
            or not (social_settings.channel_enabled or {}).get(item.channel, True)
        ):
            previous_status = campaign.status
            campaign.brief = {
                **(campaign.brief or {}),
                "_social_settings_paused": True,
                "_social_settings_previous_status": previous_status,
            }
            campaign.status = "paused"
            db.session.add(V2CampaignEvent(
                campaign_id=campaign.id, tenant_id=campaign.tenant_id,
                event_type="campaign.paused_by_social_settings",
                payload={"channel": item.channel},
            ))
            db.session.commit()
            return campaign
        posting_hours = sorted(set((social_settings.posting_hours or []) if social_settings else []))
        if posting_hours:
            now_utc = _now()
            if now_utc.hour not in posting_hours:
                next_slots = [
                    datetime.combine(now_utc.date() + timedelta(days=offset), time(hour=hour), tzinfo=timezone.utc)
                    for offset in (0, 1)
                    for hour in posting_hours
                ]
                next_allowed = next((slot for slot in sorted(next_slots) if slot > now_utc), None)
                if next_allowed is not None:
                    item.scheduled_at = next_allowed
                    item.status = "scheduled"
                    db.session.add(V2CampaignEvent(
                        campaign_id=campaign.id, tenant_id=campaign.tenant_id,
                        event_type="item.deferred_posting_hours",
                        payload={"item_id": item.id, "channel": item.channel,
                                 "available_at": next_allowed.isoformat(),
                                 "timezone": "UTC"},
                    ))
                    db.session.commit()
                    continue
        daily_limit = (social_settings.daily_limits or {}).get(item.channel) if social_settings else None
        if isinstance(daily_limit, int) and not isinstance(daily_limit, bool):
            zone = ZoneInfo((social_settings.timezone_name if social_settings else None) or "Africa/Lagos")
            local_now = _now().astimezone(zone)
            local_day_start = datetime.combine(local_now.date(), time.min, tzinfo=zone)
            next_local_day = datetime.combine(local_now.date() + timedelta(days=1), time.min, tzinfo=zone)
            published_today = db.session.query(func.count(V2CampaignDelivery.id)).join(
                V2CampaignItem, V2CampaignItem.id == V2CampaignDelivery.campaign_item_id
            ).join(
                V2Campaign, V2Campaign.id == V2CampaignItem.campaign_id
            ).filter(
                V2Campaign.tenant_id == campaign.tenant_id,
                V2CampaignDelivery.provider == item.channel,
                or_(
                    (V2CampaignDelivery.status == "published") &
                    (V2CampaignDelivery.published_at >= local_day_start.astimezone(timezone.utc)),
                    (V2CampaignDelivery.status.in_(("leased", "unknown"))) &
                    (V2CampaignDelivery.created_at >= local_day_start.astimezone(timezone.utc)),
                ),
            ).scalar() or 0
            if published_today >= daily_limit:
                next_dispatch = next_local_day.astimezone(timezone.utc)
                if item.scheduled_at is None or _as_utc(item.scheduled_at) < next_dispatch:
                    item.scheduled_at = next_dispatch
                item.status = "scheduled"
                db.session.add(V2CampaignEvent(
                    campaign_id=campaign.id, tenant_id=campaign.tenant_id,
                    event_type="item.deferred_daily_limit",
                    payload={"item_id": item.id, "channel": item.channel,
                             "available_at": item.scheduled_at.isoformat()},
                ))
                db.session.commit()
                continue
        handler = publisher_handlers.get(item.channel)
        if handler is None:
            failures.append(f"No publisher configured for {item.channel}")
            item.status = "failed"
            db.session.commit()
            continue

        delivery_key = f"campaign-item:{item.id}:publish"
        delivery = db.session.execute(
            select(V2CampaignDelivery).where(
                V2CampaignDelivery.idempotency_key == delivery_key
            ).with_for_update()
        ).scalar_one_or_none()
        if delivery and delivery.status == "published":
            item.status = "published"
            db.session.commit()
            continue
        if delivery and delivery.status == "unknown":
            item.status = "failed"
            failures.append("Previous publish outcome is unknown; reconcile with the provider before retrying.")
            db.session.commit()
            continue
        if delivery and delivery.status == "failed":
            item.status = "failed"
            failures.append(delivery.last_error or "Previous publish attempt failed; manual review is required.")
            db.session.commit()
            continue
        if delivery and delivery.status == "leased" and delivery.lease_expires_at:
            if _as_utc(delivery.lease_expires_at) > _now():
                raise RuntimeError("Campaign delivery is already leased by another worker.")
            delivery.status = "unknown"
            delivery.last_error = "Worker lease expired after publication began; provider outcome is unknown. Reconcile before retrying."
            delivery.lease_owner = None
            delivery.lease_expires_at = None
            item.status = "failed"
            failures.append(delivery.last_error)
            db.session.commit()
            continue
        if delivery is None:
            delivery = V2CampaignDelivery(
                tenant_id=campaign.tenant_id,
                campaign_item_id=item.id,
                provider=item.channel,
                status="pending",
                idempotency_key=delivery_key,
                scheduled_at=item.scheduled_at,
            )
            db.session.add(delivery)
            db.session.flush()

        delivery.status = "leased"
        delivery.lease_owner = "campaign-runner"
        delivery.lease_expires_at = _now() + timedelta(minutes=15)
        delivery.attempts += 1
        item.status = "publishing"
        db.session.commit()

        try:
            result = handler(
                campaign.tenant_id,
                deepcopy_safe(item.content),
                delivery.idempotency_key,
                campaign.brand_snapshot or {},
            )
            if not isinstance(result, dict):
                raise ValueError("Publisher must return a result object.")
            if result.get("ok") is not True:
                raise ValueError(str(result.get("error") or "Provider rejected publication."))
            delivery.status = "published"
            delivery.provider_reference = str(result.get("id") or result.get("reference") or result.get("post_id") or "")[:255] or None
            delivery.response_metadata = {
                key: result[key] for key in ("ok", "status", "id", "reference", "post_id", "url", "post_url")
                if key in result
            }
            delivery.published_at = _now()
            delivery.lease_owner = None
            delivery.lease_expires_at = None
            item.status = "published"
            db.session.add(V2CampaignEvent(
                campaign_id=campaign.id, tenant_id=campaign.tenant_id,
                event_type="item.published",
                payload={"item_id": item.id, "channel": item.channel},
            ))
            db.session.commit()
        except Exception as exc:
            delivery.status = "failed"
            delivery.last_error = str(exc)[:4000]
            delivery.lease_owner = None
            delivery.lease_expires_at = None
            item.status = "failed"
            failures.append(str(exc)[:500])
            db.session.commit()

    remaining = V2CampaignItem.query.filter(
        V2CampaignItem.campaign_id == campaign.id,
        V2CampaignItem.status.in_(("approved", "scheduled", "publishing")),
    ).count()
    future_items = V2CampaignItem.query.filter(
        V2CampaignItem.campaign_id == campaign.id,
        V2CampaignItem.status == "scheduled",
        V2CampaignItem.scheduled_at > _now(),
    ).order_by(V2CampaignItem.scheduled_at.asc()).all()
    failed = V2CampaignItem.query.filter_by(campaign_id=campaign.id, status="failed").count()
    campaign.status = "failed" if failed and not remaining else ("completed" if not remaining else ("scheduled" if future_items else "running"))
    if campaign.status in ("failed", "completed"):
        campaign.completed_at = _now()
    if future_items:
        next_time = _as_utc(future_items[0].scheduled_at)
        if campaign.scheduled_at and _as_utc(campaign.scheduled_at) > next_time:
            next_time = _as_utc(campaign.scheduled_at)
        dedupe = f"campaign.execute:{campaign.id}:item-schedule:{next_time.isoformat()}"
        existing = db.session.execute(select(V2JobOutbox).where(
            V2JobOutbox.dedupe_key == dedupe
        )).scalar_one_or_none()
        if existing is None:
            db.session.add(V2JobOutbox(
                tenant_id=campaign.tenant_id, topic="campaign.execute",
                payload={"campaign_id": campaign.id}, dedupe_key=dedupe,
                status="pending", available_at=next_time,
            ))
    event = V2CampaignEvent(
        campaign_id=campaign.id, tenant_id=campaign.tenant_id,
        event_type=f"campaign.{campaign.status}",
        payload={"failed_items": failed, "errors": failures[:20]},
    )
    db.session.add(event)
    db.session.flush()
    if campaign.status == "completed":
        from marketing_engines.automation import fire_event_workflows
        fire_event_workflows(
            tenant_id=campaign.tenant_id,
            event_type="campaign.completed",
            event_id=event.id,
            payload={"campaign_id": campaign.id},
        )
    db.session.commit()
    return campaign


def deepcopy_safe(value):
    import copy
    return copy.deepcopy(value or {})
