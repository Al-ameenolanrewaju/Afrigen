"""Read-only inventory and compatibility analysis for legacy marketing records.

This module never writes to legacy tables or creates v2 records. It is safe to
run as a preview before a separately approved import operation.
"""
import json
import hashlib
from datetime import datetime
from collections import Counter

from models import (
    Brand, Campaign, CampaignTask, CampaignAsset, SocialCampaign, SocialPost,
    Workflow, WorkflowTask, WorkflowRun, WorkflowAsset, db,
)
from marketing_engines.v2_models import V2LegacyImportMap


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


def _json(value, fallback):
    if not value:
        return fallback
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
        return parsed if isinstance(parsed, (dict, list)) else fallback
    except (TypeError, ValueError):
        return fallback


def _workflow_compatibility(workflow):
    task_rows = sorted(workflow.tasks, key=lambda row: row.node_index)
    actions, unsupported = [], []
    for row in task_rows:
        config = _json(row.node_config, {})
        raw_type = str(config.get("type") or row.task_type or "").strip().lower()
        normalized = ACTION_ALIASES.get(raw_type, raw_type)
        if normalized in SUPPORTED_ACTIONS:
            actions.append(normalized)
        else:
            unsupported.append({
                "node_index": row.node_index,
                "legacy_type": raw_type or "unknown",
                "reason": "No verified v2 handler mapping exists for this legacy node.",
            })
    trigger = (workflow.trigger or "manual").strip().lower()
    trigger_supported = trigger in {"manual", "daily", "weekly", "monthly"}
    schedule_needs_input = trigger in {"daily", "weekly", "monthly"}
    return {
        "legacy_workflow_id": workflow.legacy_id,
        "name": workflow.name,
        "trigger": trigger,
        "trigger_supported": trigger_supported,
        "schedule_requires_explicit_time_and_timezone": schedule_needs_input,
        "supported_actions": actions,
        "unsupported_nodes": unsupported,
        "import_ready": trigger_supported and not schedule_needs_input and not unsupported and bool(task_rows),
        "status_will_import_as": "draft",
        "note": (
            "Recurring schedule import requires an explicit local time and IANA timezone; "
            "the legacy record does not store both."
            if schedule_needs_input else None
        ),
    }


def _source_snapshot(row):
    snapshot = {}
    for attribute in row.__mapper__.column_attrs:
        value = getattr(row, attribute.key)
        if isinstance(value, datetime):
            value = value.isoformat()
        snapshot[attribute.key] = value
    return snapshot


def _source_fingerprint(snapshot):
    raw = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_import_reconciliation(user_id, source_rows):
    """Compare current legacy rows with the import ledger without writing."""
    ledger_rows = V2LegacyImportMap.query.filter_by(tenant_id=user_id).all()
    by_source = {}
    for row in ledger_rows:
        by_source.setdefault((row.source_table, str(row.source_id)), row)

    tables = {}
    totals = Counter()
    for table_name, rows in source_rows.items():
        current = {str(row.id): row for row in rows}
        ledger = {source_id: item for (name, source_id), item in by_source.items()
                  if name == table_name}
        counts = Counter()
        counts["legacy_current"] = len(current)
        counts["ledger_imported"] = sum(1 for item in ledger.values() if item.import_status == "imported")
        counts["ledger_review_required"] = sum(1 for item in ledger.values() if item.import_status == "review_required")
        counts["ledger_snapshot_only"] = sum(1 for item in ledger.values() if item.import_status == "snapshot_only")
        counts["not_yet_imported"] = sum(1 for source_id in current if source_id not in ledger)
        counts["changed_since_import"] = sum(
            1 for source_id, row in current.items()
            if source_id in ledger and
            _source_fingerprint(_source_snapshot(row)) != ledger[source_id].source_fingerprint
        )
        counts["missing_from_legacy"] = sum(1 for source_id in ledger if source_id not in current)
        tables[table_name] = dict(counts)
        totals.update(counts)

    return {
        "read_only": True,
        "tables": tables,
        "totals": dict(totals),
        "ledger_entries": len(ledger_rows),
        "safe_to_cut_over": (
            totals["not_yet_imported"] == 0
            and totals["changed_since_import"] == 0
            and totals["missing_from_legacy"] == 0
            and totals["ledger_review_required"] == 0
        ),
        "note": "This compares current tenant-owned legacy rows with the v2 import ledger. It does not alter either system.",
    }


def build_legacy_marketing_inventory(user_id):
    """Return an ownership-scoped, read-only inventory for a single tenant."""
    brands = Brand.query.filter_by(user_id=user_id).order_by(Brand.id.asc()).all()
    campaigns = Campaign.query.filter_by(user_id=user_id).order_by(Campaign.id.asc()).all()
    social_campaigns = SocialCampaign.query.filter_by(user_id=user_id).order_by(SocialCampaign.id.asc()).all()
    workflows = Workflow.query.filter_by(user_id=user_id).order_by(Workflow.id.asc()).all()

    campaign_ids = [row.id for row in campaigns]
    social_campaign_ids = [row.id for row in social_campaigns]
    workflow_ids = [row.id for row in workflows]

    production_tasks = CampaignTask.query.filter(CampaignTask.campaign_id.in_(campaign_ids)).all() if campaign_ids else []
    production_assets = CampaignAsset.query.filter(CampaignAsset.campaign_id.in_(campaign_ids)).all() if campaign_ids else []
    social_posts = SocialPost.query.filter(
        SocialPost.user_id == user_id
    ).order_by(SocialPost.id.asc()).all()
    workflow_tasks = WorkflowTask.query.filter(WorkflowTask.workflow_id.in_(workflow_ids)).all() if workflow_ids else []
    workflow_runs = WorkflowRun.query.filter(WorkflowRun.workflow_id.in_(workflow_ids)).all() if workflow_ids else []
    workflow_assets = WorkflowAsset.query.filter(WorkflowAsset.workflow_id.in_(workflow_ids)).all() if workflow_ids else []

    workflow_reports = [_workflow_compatibility(row) for row in workflows]
    source_rows = {
        "brands": brands,
        "campaigns": campaigns,
        "campaign_tasks": production_tasks,
        "campaign_assets": production_assets,
        "social_campaigns": social_campaigns,
        "social_posts": social_posts,
        "workflows": workflows,
        "workflow_tasks": workflow_tasks,
        "workflow_runs": workflow_runs,
        "workflow_assets": workflow_assets,
    }
    reconciliation = _build_import_reconciliation(user_id, source_rows)
    return {
        "reconciliation": reconciliation,
        "read_only": True,
        "legacy_records": {
            "brands": len(brands),
            "production_campaigns": len(campaigns),
            "production_tasks": len(production_tasks),
            "production_assets": len(production_assets),
            "social_campaigns": len(social_campaigns),
            "social_posts": len(social_posts),
            "workflows": len(workflows),
            "workflow_nodes": len(workflow_tasks),
            "workflow_runs": len(workflow_runs),
            "workflow_assets": len(workflow_assets),
        },
        "brand_mapping": {
            "lossless_profile_snapshot": True,
            "fields_preserved": [
                "name", "logo_url", "cover_image_url", "primary_color",
                "secondary_color", "accent_color", "typography", "voice",
                "tone", "industry", "country", "target_audience", "languages",
                "website", "social_links", "mission", "vision", "keywords",
                "negative_keywords", "preferred_art_style", "preferred_video_style",
                "voice_preference", "default_ai_models", "custom_instructions",
            ],
        },
        "campaign_mapping": {
            "production_and_social_domains_separate": True,
            "production_task_count": len(production_tasks),
            "production_asset_count": len(production_assets),
            "social_post_count": len(social_posts),
            "social_campaigns_with_posts": sum(
                1 for row in social_campaigns if any(p.campaign_id == row.id for p in social_posts)
            ),
            "warning": "Legacy published posts remain historical records; import must not enqueue or republish them.",
        },
        "workflow_compatibility": workflow_reports,
        "workflow_summary": {
            "import_ready": sum(1 for row in workflow_reports if row["import_ready"]),
            "requires_review": sum(1 for row in workflow_reports if not row["import_ready"]),
            "unsupported_node_types": dict(Counter(
                node["legacy_type"]
                for report in workflow_reports
                for node in report["unsupported_nodes"]
            )),
        },
        "safety": [
            "This endpoint performs SELECT queries only.",
            "Legacy records are not updated or deleted.",
            "No v2 records are created by preview.",
            "Imported workflows must start as drafts and must never replay legacy run history.",
            "Legacy social posts must not be queued for publishing during import.",
        ],
    }
