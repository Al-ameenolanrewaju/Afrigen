"""Controlled, tenant-scoped, idempotent import of legacy marketing data.

This importer never edits legacy rows, creates deliveries/outbox jobs, publishes
posts, activates workflows, or starts workflow runs. Each imported source row
gets a unique ledger entry and immutable source snapshot in the same transaction.
"""
from datetime import datetime, timezone
import hashlib
import json
import uuid

from sqlalchemy import select

from models import (
    db, User, Brand, Campaign, CampaignTask, CampaignAsset,
    SocialCampaign, SocialPost, Workflow, WorkflowTask, WorkflowRun, WorkflowAsset,
)
from marketing_engines.v2_models import (
    V2Brand, V2BrandVersion, V2BrandAsset, V2Campaign, V2CampaignItem,
    V2CampaignTask, V2CampaignAsset, V2Workflow, V2WorkflowVersion,
    V2LegacyImportMap,
)


SUPPORTED_ACTIONS = {
    "generate_text", "generate_image", "generate_video", "generate_voice",
    "ai_assistant", "prompt_refinement", "publish_social", "condition", "delay",
}
ACTION_ALIASES = {
    "content": "generate_text",
    "generate_content": "generate_text",
    "text_generation": "generate_text",
    "image_generation": "generate_image",
    "video_generation": "generate_video",
    "voice_generation": "generate_voice",
    "social_publish": "publish_social",
}


def _json_value(value, fallback=None):
    if value is None or value == "":
        return {} if fallback is None else fallback
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return {} if fallback is None else fallback


def _json_dict(value):
    parsed = _json_value(value, {})
    return parsed if isinstance(parsed, dict) else {}


def _snapshot(row):
    result = {}
    for attribute in row.__mapper__.column_attrs:
        value = getattr(row, attribute.key)
        if isinstance(value, datetime):
            value = value.isoformat()
        result[attribute.key] = value
    return result


def _fingerprint(snapshot):
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _ledger(tenant_id, source_table, source_id):
    return db.session.execute(
        select(V2LegacyImportMap).where(
            V2LegacyImportMap.tenant_id == tenant_id,
            V2LegacyImportMap.source_table == source_table,
            V2LegacyImportMap.source_id == str(source_id),
        )
    ).scalar_one_or_none()


def _record(tenant_id, source_table, source_id, snapshot, *,
            status, target_table=None, target_id=None, review_reason=None):
    existing = _ledger(tenant_id, source_table, source_id)
    fingerprint = _fingerprint(snapshot)
    if existing:
        # Never overwrite an imported snapshot or target mapping on a repeat run.
        return False
    db.session.add(V2LegacyImportMap(
        id=str(uuid.uuid4()), tenant_id=tenant_id,
        source_table=source_table, source_id=str(source_id),
        target_table=target_table, target_id=str(target_id) if target_id is not None else None,
        import_status=status, source_fingerprint=fingerprint,
        source_snapshot=snapshot, review_reason=review_reason,
        imported_at=datetime.now(timezone.utc) if status == "imported" else None,
    ))
    db.session.flush()
    return True


def _parse_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    return None


def _workflow_definition(workflow):
    nodes = sorted(workflow.tasks, key=lambda row: (row.node_index, row.id))
    trigger = (workflow.trigger or "manual").strip().lower()
    if trigger != "manual":
        return None, f"Legacy trigger '{trigger}' needs schedule/event review before it can be safely enabled."
    steps = []
    for index, node in enumerate(nodes):
        config = _json_dict(node.node_config)
        raw_type = str(config.get("type") or node.task_type or "").strip().lower()
        step_type = ACTION_ALIASES.get(raw_type, raw_type)
        if step_type not in SUPPORTED_ACTIONS:
            return None, f"Unsupported legacy node '{raw_type or 'unknown'}' at position {node.node_index}."
        # The v2 workflow runner expects explicit prompt inputs for generation actions.
        if step_type in {"generate_text", "generate_image", "generate_video", "generate_voice", "ai_assistant", "prompt_refinement"}:
            prompt = config.get("prompt") or config.get("text")
            if not isinstance(prompt, str) or not prompt.strip():
                return None, f"Legacy node '{raw_type}' at position {node.node_index} has no verified prompt input."
        key = str(node.internal_id or f"legacy_step_{index + 1}")[:120]
        steps.append({
            "key": key,
            "type": step_type,
            "config": config,
            "position": index,
            "legacy_node_id": node.id,
            "legacy_dependencies": _json_value(node.dependencies, []),
        })
    if not steps:
        return None, "Workflow has no nodes to import."
    return {"trigger": {"type": "manual"}, "steps": steps, "legacy_trigger": trigger}, None


def import_legacy_marketing_data(tenant_id):
    """Import one tenant's legacy marketing records in a single DB transaction."""
    # Serialize simultaneous imports for the same tenant.
    tenant = db.session.execute(
        select(User).where(User.id == tenant_id).with_for_update()
    ).scalar_one_or_none()
    if tenant is None:
        raise ValueError("Tenant not found.")

    counts = {
        "brands": 0, "production_campaigns": 0, "production_tasks": 0,
        "production_assets": 0, "social_campaigns": 0, "social_posts": 0,
        "workflows": 0, "workflow_history_snapshots": 0,
        "review_required": 0, "already_imported": 0,
    }
    brand_map, production_map, social_map, task_map = {}, {}, {}, {}

    # Brands: every legacy field is retained in guidelines.legacy_profile.
    for old in Brand.query.filter_by(user_id=tenant_id).order_by(Brand.id.asc()).all():
        source = _snapshot(old)
        existing = _ledger(tenant_id, "brands", old.id)
        if existing:
            counts["already_imported"] += 1
            brand_map[old.id] = existing.target_id
            continue
        legacy_profile = dict(source)
        identity = {
            "name": old.name, "website": old.website, "industry": old.industry,
            "country": old.country, "mission": old.mission, "vision": old.vision,
        }
        voice = {
            "voice": old.voice, "tone": old.tone,
            "typography": old.typography, "voice_preference": old.voice_preference,
        }
        audience = {
            "target_audience": old.target_audience, "languages": old.languages,
            "keywords": old.keywords, "negative_keywords": old.negative_keywords,
        }
        channels = {"social_links": _json_value(old.social_links, {})}
        guidelines = {
            "custom_instructions": old.custom_instructions,
            "preferred_art_style": old.preferred_art_style,
            "preferred_video_style": old.preferred_video_style,
            "default_ai_models": _json_value(old.default_ai_models, {}),
            "legacy_profile": legacy_profile,
        }
        brand = V2Brand(
            tenant_id=tenant_id, name=(old.name or "Imported brand")[:160],
            status="archived" if False else "active",
        )
        db.session.add(brand)
        db.session.flush()
        version = V2BrandVersion(
            brand_id=brand.id, version=1, identity=identity, voice=voice,
            audience=audience, channels=channels, guidelines=guidelines,
            created_by=tenant_id,
        )
        db.session.add(version)
        db.session.flush()
        brand.current_version_id = version.id
        db.session.flush()
        brand_map[old.id] = brand.id
        _record(tenant_id, "brands", old.id, source, status="imported",
                target_table="v2_brands", target_id=brand.id)
        counts["brands"] += 1
        for kind, url in (("logo", old.logo_url), ("cover", old.cover_image_url)):
            if isinstance(url, str) and url.startswith("https://"):
                db.session.add(V2BrandAsset(
                    brand_id=brand.id, asset_kind=kind, storage_url=url,
                    metadata_json={"legacy_brand_id": old.id},
                ))

    # Production campaigns and their tasks/assets are never sent to social publishing.
    for old in Campaign.query.filter_by(user_id=tenant_id).order_by(Campaign.id.asc()).all():
        source = _snapshot(old)
        existing = _ledger(tenant_id, "campaigns", old.id)
        if existing:
            counts["already_imported"] += 1
            production_map[old.id] = existing.target_id
            continue
        linked_brand_id = brand_map.get(old.brand_id) if old.brand_id else None
        campaign = V2Campaign(
            tenant_id=tenant_id, brand_id=linked_brand_id,
            title=(old.title or old.goal or "Imported production campaign")[:200],
            objective=old.goal or old.business_goal or "Legacy production campaign",
            brief={
                "campaign_type": "production",
                "legacy_campaign": source,
                "business_goal": old.business_goal,
                "target_audience": old.target_audience,
                "tone": old.tone, "industry": old.industry,
                "legacy_status": old.status, "legacy_progress": old.progress,
            },
            brand_snapshot={},
            status="draft",
        )
        if linked_brand_id:
            version = V2BrandVersion.query.filter_by(brand_id=linked_brand_id, version=1).first()
            if version:
                campaign.brand_version_id = version.id
                campaign.brand_snapshot = {
                    "brand_id": linked_brand_id, "brand_version_id": version.id,
                    "version": version.version, "identity": version.identity,
                    "voice": version.voice, "audience": version.audience,
                    "channels": version.channels, "guidelines": version.guidelines,
                }
        db.session.add(campaign)
        db.session.flush()
        production_map[old.id] = campaign.id
        _record(tenant_id, "campaigns", old.id, source, status="imported",
                target_table="v2_campaigns", target_id=campaign.id)
        counts["production_campaigns"] += 1

    old_campaign_ids = [row.id for row in Campaign.query.filter_by(user_id=tenant_id).all()]
    old_tasks = CampaignTask.query.filter(CampaignTask.campaign_id.in_(old_campaign_ids)).all() if old_campaign_ids else []
    for old in old_tasks:
        source = _snapshot(old)
        existing = _ledger(tenant_id, "campaign_tasks", old.id)
        if existing:
            counts["already_imported"] += 1
            task_map[old.id] = existing.target_id
            continue
        new_campaign_id = production_map.get(old.campaign_id)
        if not new_campaign_id:
            _record(tenant_id, "campaign_tasks", old.id, source, status="review_required",
                    review_reason="Parent production campaign was not imported.")
            counts["review_required"] += 1
            continue
        state = (old.status or "pending").lower()
        # Legacy work that was in-flight at cutover must not resume in v2.
        # Preserve the original state in result_payload, but park it for review.
        if state == "running":
            mapped_state = "paused"
        elif state in {"completed", "failed", "cancelled", "paused"}:
            mapped_state = state
        else:
            mapped_state = "pending"
        task = V2CampaignTask(
            campaign_id=new_campaign_id, name=old.name or "Imported task",
            task_type=old.task_type or "legacy_task", provider=old.provider,
            priority=old.priority or 0, status=mapped_state,
            progress=max(0, min(100, old.progress or 0)),
            input_payload={"legacy_task_id": old.id},
            result_payload={"legacy_status": old.status},
            error_message=old.error_message,
            started_at=_parse_datetime(old.started_at),
            completed_at=_parse_datetime(old.completed_at),
        )
        db.session.add(task)
        db.session.flush()
        task_map[old.id] = task.id
        _record(tenant_id, "campaign_tasks", old.id, source, status="imported",
                target_table="v2_campaign_tasks", target_id=task.id)
        counts["production_tasks"] += 1

    old_assets = CampaignAsset.query.filter(CampaignAsset.campaign_id.in_(old_campaign_ids)).all() if old_campaign_ids else []
    for old in old_assets:
        source = _snapshot(old)
        if _ledger(tenant_id, "campaign_assets", old.id):
            counts["already_imported"] += 1
            continue
        new_campaign_id = production_map.get(old.campaign_id)
        if not new_campaign_id:
            _record(tenant_id, "campaign_assets", old.id, source, status="review_required",
                    review_reason="Parent production campaign was not imported.")
            counts["review_required"] += 1
            continue
        asset = V2CampaignAsset(
            campaign_id=new_campaign_id,
            task_id=task_map.get(old.task_id) if old.task_id else None,
            asset_type=old.asset_type or "legacy_asset", title=old.title,
            content=old.content, file_url=old.file_url, thumbnail_url=old.thumbnail_url,
            metadata_json={"legacy_metadata": _json_value(old.meta_data, {}),
                           "legacy_task_id": old.task_id},
            provider=old.provider_used, generation_seconds=old.generation_time,
        )
        db.session.add(asset)
        db.session.flush()
        _record(tenant_id, "campaign_assets", old.id, source, status="imported",
                target_table="v2_campaign_assets", target_id=asset.id)
        counts["production_assets"] += 1

    # Social campaigns/posts are their own domain. Posts are always inert drafts
    # except already-published/cancelled/failed history; no delivery/outbox is made.
    for old in SocialCampaign.query.filter_by(user_id=tenant_id).order_by(SocialCampaign.id.asc()).all():
        source = _snapshot(old)
        existing = _ledger(tenant_id, "social_campaigns", old.id)
        if existing:
            counts["already_imported"] += 1
            social_map[old.id] = existing.target_id
            continue
        platforms = _json_value(old.platforms_json, [])
        channels = platforms if isinstance(platforms, list) else []
        campaign = V2Campaign(
            tenant_id=tenant_id,
            title=(old.name or "Imported social campaign")[:200],
            objective=old.objective or "Imported social campaign",
            brief={
                "campaign_type": "social", "target_audience": old.target_audience,
                "platforms": channels, "content_strategy": old.content_strategy,
                "creative_requirements": old.creative_requirements,
                "legacy_campaign": source, "legacy_status": old.status,
            },
            status="draft",
        )
        db.session.add(campaign)
        db.session.flush()
        social_map[old.id] = campaign.id
        _record(tenant_id, "social_campaigns", old.id, source, status="imported",
                target_table="v2_campaigns", target_id=campaign.id)
        counts["social_campaigns"] += 1

    for old in SocialPost.query.filter_by(user_id=tenant_id).order_by(SocialPost.id.asc()).all():
        source = _snapshot(old)
        if _ledger(tenant_id, "social_posts", old.id):
            counts["already_imported"] += 1
            continue
        new_campaign_id = social_map.get(old.campaign_id) if old.campaign_id else None
        if not new_campaign_id:
            # Preserve orphan/unlinked posts as a standalone social campaign.
            campaign = V2Campaign(
                tenant_id=tenant_id, title=(old.title or "Imported social posts")[:200],
                objective=old.marketing_objective or "Imported social content",
                brief={"campaign_type": "social", "legacy_orphan_post": True},
                status="draft",
            )
            db.session.add(campaign)
            db.session.flush()
            new_campaign_id = campaign.id
        legacy_status = (old.status or "planned").lower()
        if legacy_status == "published":
            safe_status = "published"
        elif legacy_status in {"cancelled", "failed"}:
            safe_status = legacy_status
        else:
            safe_status = "draft"
        item = V2CampaignItem(
            campaign_id=new_campaign_id,
            channel=(old.platform or "unknown")[:40],
            content_kind=(old.content_format or "post")[:40],
            content={
                "title": old.title, "caption": old.caption,
                "hashtags": old.hashtags, "content_pillar": old.content_pillar,
                "marketing_objective": old.marketing_objective,
                "target_audience": old.target_audience,
                "call_to_action": old.call_to_action,
                "creative_instructions": old.creative_instructions,
                "media_url": old.media_url, "media_type": old.media_type,
                "published_at": old.published_at.isoformat() if old.published_at else None,
                "remote_post_id": old.remote_post_id, "published_url": old.published_url,
                "legacy_post_id": old.id, "legacy_status": old.status,
                "legacy_scheduled_at": old.scheduled_at.isoformat() if old.scheduled_at else None,
                "legacy_idempotency_key": old.idempotency_key,
            },
            status=safe_status,
            scheduled_at=None,
        )
        db.session.add(item)
        db.session.flush()
        _record(tenant_id, "social_posts", old.id, source, status="imported",
                target_table="v2_campaign_items", target_id=item.id)
        counts["social_posts"] += 1

    # Workflow definitions are imported as drafts only when safely understood.
    for old in Workflow.query.filter_by(user_id=tenant_id).order_by(Workflow.id.asc()).all():
        source = _snapshot(old)
        existing = _ledger(tenant_id, "workflows", old.id)
        if existing:
            counts["already_imported"] += 1
            continue
        definition, review_reason = _workflow_definition(old)
        if review_reason:
            _record(tenant_id, "workflows", old.id, source, status="review_required",
                    review_reason=review_reason)
            counts["review_required"] += 1
            continue
        v2workflow = V2Workflow(
            tenant_id=tenant_id, name=(old.name or "Imported workflow")[:160],
            description="Imported from legacy automation. Review before activation.",
            status="draft", current_version=1,
        )
        db.session.add(v2workflow)
        db.session.flush()
        version = V2WorkflowVersion(
            workflow_id=v2workflow.id, version=1, definition=definition,
        )
        db.session.add(version)
        db.session.flush()
        _record(tenant_id, "workflows", old.id, source, status="imported",
                target_table="v2_workflows", target_id=v2workflow.id)
        counts["workflows"] += 1

    # Execution history and workflow assets are retained as inert source snapshots.
    old_workflow_ids = [row.id for row in Workflow.query.filter_by(user_id=tenant_id).all()]
    history_models = [
        ("workflow_tasks", WorkflowTask),
        ("workflow_runs", WorkflowRun),
        ("workflow_assets", WorkflowAsset),
    ]
    for table_name, model in history_models:
        if table_name == "workflow_tasks":
            rows = WorkflowTask.query.filter(WorkflowTask.workflow_id.in_(old_workflow_ids)).all() if old_workflow_ids else []
        else:
            rows = model.query.filter(model.workflow_id.in_(old_workflow_ids)).all() if old_workflow_ids else []
        for old in rows:
            source = _snapshot(old)
            if _ledger(tenant_id, table_name, old.id):
                counts["already_imported"] += 1
                continue
            _record(tenant_id, table_name, old.id, source, status="snapshot_only",
                    review_reason="Historical workflow execution data is preserved as an inert snapshot; it is never replayed.")
            counts["workflow_history_snapshots"] += 1

    return counts
