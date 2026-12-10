"""Authenticated HTTP API for the new marketing engines.

This API is additive and namespaced; legacy routes remain available during parity work.
"""
from datetime import datetime, timezone
from copy import deepcopy
from flask import Blueprint, jsonify, request, render_template
from flask_login import current_user, login_required

from marketing_engines.services import (
    DomainError, create_brand, create_campaign, approve_campaign, schedule_campaign,
    create_brand_asset, list_brand_assets, create_brand_version,
)
from marketing_engines.social_settings import get_or_create_social_settings, update_social_settings, serialize_social_settings
from marketing_engines.automation import (
    create_validated_workflow, update_validated_workflow, archive_workflow, activate_workflow, pause_workflow, fire_workflow,
)
from marketing_engines.campaigns import (create_campaign_item, generate_campaign_item_content, approve_campaign_item, approve_campaign_with_event, queue_campaign_execution, retry_campaign_delivery, create_campaign_task, update_campaign_task, create_campaign_asset, set_campaign_execution_state, campaign_progress, update_campaign_item, cancel_campaign_item, schedule_campaign_item, generate_social_campaign_batch)
from marketing_engines.v2_execution_models import V2CampaignDelivery, V2CampaignEvent, V2WorkflowStep
from marketing_engines.v2_models import V2Brand, V2BrandVersion, V2Campaign, V2CampaignItem, V2CampaignTask, V2CampaignAsset, V2Workflow, V2WorkflowRun, V2WorkflowVersion

marketing_v2_bp = Blueprint("marketing_v2", __name__)


def _error(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def _json_object():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


@marketing_v2_bp.route("/brands", methods=["GET"])
@login_required
def list_brands():
    rows = V2Brand.query.filter_by(tenant_id=current_user.id).order_by(V2Brand.created_at.desc()).all()
    return jsonify({"ok": True, "brands": [
        {"id": row.id, "name": row.name, "status": row.status,
         "current_version_id": row.current_version_id,
         "created_at": row.created_at.isoformat() if row.created_at else None}
        for row in rows
    ]})


@marketing_v2_bp.route("/brands", methods=["POST"])
@login_required
def post_brand():
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        brand, version = create_brand(
            tenant_id=current_user.id,
            name=data.get("name"),
            identity=data.get("identity"),
            voice=data.get("voice"),
            audience=data.get("audience"),
            channels=data.get("channels"),
            guidelines=data.get("guidelines"),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "brand": {
            "id": brand.id, "name": brand.name,
            "version_id": version.id, "version": version.version,
        }}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc))
    except Exception:
        from models import db
        db.session.rollback()
        raise




@marketing_v2_bp.route("/brands/<brand_id>/versions", methods=["POST"])
@login_required
def post_brand_version(brand_id):
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        brand, version = create_brand_version(
            tenant_id=current_user.id, brand_id=brand_id,
            identity=data.get("identity"), voice=data.get("voice"),
            audience=data.get("audience"), channels=data.get("channels"),
            guidelines=data.get("guidelines"),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "brand_id": brand.id,
                        "version_id": version.id, "version": version.version}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404)


@marketing_v2_bp.route("/brands/<brand_id>/assets", methods=["GET"])
@login_required
def get_brand_assets(brand_id):
    try:
        assets = list_brand_assets(tenant_id=current_user.id, brand_id=brand_id)
        return jsonify({"ok": True, "assets": [
            {"id": asset.id, "kind": asset.asset_kind, "url": asset.storage_url,
             "metadata": asset.metadata_json,
             "created_at": asset.created_at.isoformat() if asset.created_at else None}
            for asset in assets
        ]})
    except DomainError as exc:
        return _error(str(exc), 404)


@marketing_v2_bp.route("/brands/<brand_id>/assets", methods=["POST"])
@login_required
def post_brand_asset(brand_id):
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        asset = create_brand_asset(
            tenant_id=current_user.id, brand_id=brand_id,
            asset_kind=data.get("kind"), storage_url=data.get("url"),
            metadata=data.get("metadata"),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "asset": {
            "id": asset.id, "kind": asset.asset_kind, "url": asset.storage_url,
        }}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Brand not found." else 400)

@marketing_v2_bp.route("/campaigns", methods=["GET"])
@login_required
def list_campaigns():
    rows = V2Campaign.query.filter_by(tenant_id=current_user.id).order_by(V2Campaign.created_at.desc()).limit(100).all()
    return jsonify({"ok": True, "campaigns": [
        {"id": row.id, "title": row.title, "objective": row.objective,
         "campaign_type": (row.brief or {}).get("campaign_type", "marketing"),
         "brand_id": row.brand_id, "status": row.status,
         "scheduled_at": row.scheduled_at.isoformat() if row.scheduled_at else None,
         "created_at": row.created_at.isoformat() if row.created_at else None}
        for row in rows
    ]})


@marketing_v2_bp.route("/campaigns", methods=["POST"])
@login_required
def post_campaign():
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        campaign_kind = data.get("campaign_type", "marketing")
        if campaign_kind not in ("production", "social", "marketing"):
            return _error("campaign_type must be production, social or marketing.")
        platforms = data.get("platforms")
        if isinstance(platforms, str):
            import json
            try:
                platforms = json.loads(platforms)
            except ValueError:
                platforms = [value.strip().lower() for value in platforms.split(",") if value.strip()]
        if platforms is not None and not isinstance(platforms, list):
            return _error("platforms must be a list of channel names.")
        if platforms is not None and any(not isinstance(value, str) for value in platforms):
            return _error("platforms must contain only channel names.")
        if campaign_kind == "social" and platforms is not None:
            if not platforms or len(platforms) > 7 or any(value not in ("facebook", "instagram", "linkedin", "x") for value in platforms):
                return _error("Social campaigns support Facebook, Instagram, LinkedIn and X.")
        parsed_dates = {}
        for date_key in ("start_date", "end_date"):
            raw_date = data.get(date_key)
            if raw_date:
                if not isinstance(raw_date, str):
                    return _error(f"{date_key} must be an ISO-8601 date.")
                try:
                    parsed_value = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    if parsed_value.tzinfo is None:
                        parsed_value = parsed_value.replace(tzinfo=timezone.utc)
                    parsed_dates[date_key] = parsed_value.astimezone(timezone.utc).isoformat()
                except ValueError:
                    return _error(f"{date_key} must be an ISO-8601 date.")
        if parsed_dates.get("start_date") and parsed_dates.get("end_date"):
            if datetime.fromisoformat(parsed_dates["end_date"]) < datetime.fromisoformat(parsed_dates["start_date"]):
                return _error("end_date cannot be earlier than start_date.")
        brief = data.get("brief") if isinstance(data.get("brief"), dict) else {}
        compatibility = {
            "campaign_type": campaign_kind,
            "business_goal": data.get("business_goal") or data.get("objective"),
            "target_audience": data.get("target_audience"),
            "tone": data.get("tone"), "industry": data.get("industry"),
            "project_reference": data.get("project_reference"),
            "objective": data.get("objective") or data.get("business_goal"),
            "platforms": data.get("platforms", []),
            "start_date": data.get("start_date"), "end_date": data.get("end_date"),
            "content_strategy": data.get("content_strategy"),
            "creative_requirements": data.get("creative_requirements"),
        }
        brief = {**brief, **{key: value for key, value in compatibility.items() if value is not None}}
        campaign = create_campaign(
            tenant_id=current_user.id,
            title=data.get("title") or "New Campaign",
            objective=data.get("objective") or data.get("business_goal"),
            brand_id=data.get("brand_id"), brief=brief,
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign": {
            "id": campaign.id, "title": campaign.title,
            "status": campaign.status, "brand_snapshot": campaign.brand_snapshot,
        }}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc))
    except Exception:
        from models import db
        db.session.rollback()
        raise




@marketing_v2_bp.route("/campaigns/<campaign_id>", methods=["GET"])
@login_required
def get_campaign_detail(campaign_id):
    campaign = V2Campaign.query.filter_by(id=campaign_id, tenant_id=current_user.id).first()
    if campaign is None:
        return _error("Campaign not found.", 404)
    from marketing_engines.v2_models import V2CampaignItem
    items = V2CampaignItem.query.filter_by(campaign_id=campaign.id).order_by(V2CampaignItem.created_at.asc()).all()
    events = V2CampaignEvent.query.filter_by(campaign_id=campaign.id).order_by(V2CampaignEvent.created_at.desc()).limit(100).all()
    deliveries = V2CampaignDelivery.query.join(
        V2CampaignItem, V2CampaignItem.id == V2CampaignDelivery.campaign_item_id
    ).filter(V2CampaignItem.campaign_id == campaign.id).all()
    tasks = V2CampaignTask.query.filter_by(campaign_id=campaign.id).order_by(V2CampaignTask.priority.asc()).all()
    assets = V2CampaignAsset.query.filter_by(campaign_id=campaign.id).order_by(V2CampaignAsset.created_at.desc()).all()
    progress = campaign_progress(current_user.id, campaign.id)
    return jsonify({"ok": True, "campaign": {
        "id": campaign.id, "title": campaign.title, "objective": campaign.objective,
        "campaign_type": (campaign.brief or {}).get("campaign_type", "marketing"),
        "status": campaign.status, "brief": campaign.brief, **progress,
        "brand_snapshot": campaign.brand_snapshot,
        "scheduled_at": campaign.scheduled_at.isoformat() if campaign.scheduled_at else None,
        "created_at": campaign.created_at.isoformat() if campaign.created_at else None,
        "items": [{
            "id": item.id, "channel": item.channel, "content_kind": item.content_kind,
            "content": item.content, "status": item.status,
            "scheduled_at": item.scheduled_at.isoformat() if item.scheduled_at else None,
        } for item in items],
        "deliveries": [{
            "id": delivery.id, "item_id": delivery.campaign_item_id,
            "provider": delivery.provider, "status": delivery.status,
            "provider_reference": delivery.provider_reference,
            "attempts": delivery.attempts, "last_error": delivery.last_error,
            "published_at": delivery.published_at.isoformat() if delivery.published_at else None,
        } for delivery in deliveries],
        "events": [{
            "type": event.event_type, "payload": event.payload,
            "created_at": event.created_at.isoformat() if event.created_at else None,
        } for event in events],
        "tasks": [{
            "id": task.id, "name": task.name, "task_type": task.task_type,
            "provider": task.provider, "priority": task.priority,
            "status": task.status, "progress": task.progress,
            "input": task.input_payload, "result": task.result_payload,
            "error_message": task.error_message,
        } for task in tasks],
        "assets": [{
            "id": asset.id, "task_id": asset.task_id, "item_id": asset.item_id,
            "asset_type": asset.asset_type, "title": asset.title,
            "content": asset.content, "file_url": asset.file_url,
            "thumbnail_url": asset.thumbnail_url, "metadata": asset.metadata_json,
            "provider": asset.provider,
            "created_at": asset.created_at.isoformat() if asset.created_at else None,
        } for asset in assets],
    }})


@marketing_v2_bp.route("/workflows/<workflow_id>/runs", methods=["GET"])
@login_required
def get_workflow_runs(workflow_id):
    workflow = V2Workflow.query.filter_by(id=workflow_id, tenant_id=current_user.id).first()
    if workflow is None:
        return _error("Workflow not found.", 404)
    runs = V2WorkflowRun.query.filter_by(
        workflow_id=workflow.id, tenant_id=current_user.id
    ).order_by(V2WorkflowRun.created_at.desc()).limit(100).all()
    return jsonify({"ok": True, "runs": [{
        "id": run.id, "status": run.status, "attempts": run.attempts,
        "trigger": run.trigger_payload, "context": run.context,
        "last_error": run.last_error_message,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    } for run in runs]})

@marketing_v2_bp.route("/campaigns/<campaign_id>/approve", methods=["POST"])
@login_required
def post_campaign_approval(campaign_id):
    try:
        campaign = approve_campaign_with_event(tenant_id=current_user.id, campaign_id=campaign_id, actor_id=current_user.id, note=(_json_object() or {}).get("note"))
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign_id": campaign.id, "status": campaign.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Campaign not found." else 409)


@marketing_v2_bp.route("/campaigns/<campaign_id>/schedule", methods=["POST"])
@login_required
def post_campaign_schedule(campaign_id):
    data = _json_object()
    if not data or not isinstance(data.get("scheduled_at"), str):
        return _error("scheduled_at ISO-8601 timestamp is required.")
    try:
        scheduled_at = datetime.fromisoformat(data["scheduled_at"].replace("Z", "+00:00"))
        campaign = schedule_campaign(
            tenant_id=current_user.id,
            campaign_id=campaign_id,
            scheduled_at=scheduled_at,
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign_id": campaign.id,
                        "status": campaign.status, "scheduled_at": campaign.scheduled_at.isoformat()})
    except (ValueError, DomainError) as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc))
    except Exception:
        from models import db
        db.session.rollback()
        raise




@marketing_v2_bp.route("/campaigns/<campaign_id>/items", methods=["POST"])
@login_required
def post_campaign_item(campaign_id):
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        if data.get("generate") is True:
            item = generate_campaign_item_content(
                tenant_id=current_user.id, campaign_id=campaign_id,
                channel=data.get("channel"), content_kind=data.get("content_kind", "post"),
                creative_brief=data.get("creative_brief"),
            )
        else:
            item = create_campaign_item(
                tenant_id=current_user.id, campaign_id=campaign_id,
                channel=data.get("channel"), content_kind=data.get("content_kind", "post"),
                content=data.get("content"),
            )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "item": {
            "id": item.id, "channel": item.channel,
            "content_kind": item.content_kind, "status": item.status,
        }}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Campaign not found." else 400)




@marketing_v2_bp.route("/campaigns/<campaign_id>/items/<item_id>/retry", methods=["POST"])
@login_required
def post_campaign_delivery_retry(campaign_id, item_id):
    data = _json_object() or {}
    try:
        campaign, item, delivery = retry_campaign_delivery(
            tenant_id=current_user.id,
            campaign_id=campaign_id,
            item_id=item_id,
            confirmed_not_published=data.get("confirmed_not_published"),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign_id": campaign.id,
                        "item_id": item.id, "delivery_id": delivery.id,
                        "status": "queued_for_retry"}), 202
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)

@marketing_v2_bp.route("/campaign-items/<item_id>/approve", methods=["POST"])
@login_required
def post_campaign_item_approval(item_id):
    try:
        item = approve_campaign_item(tenant_id=current_user.id, item_id=item_id)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "item_id": item.id, "status": item.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Campaign item not found." else 409)


@marketing_v2_bp.route("/campaigns/<campaign_id>/execute", methods=["POST"])
@login_required
def post_campaign_execution(campaign_id):
    try:
        campaign = queue_campaign_execution(tenant_id=current_user.id, campaign_id=campaign_id)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign_id": campaign.id, "status": campaign.status}), 202
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Campaign not found." else 409)

@marketing_v2_bp.route("/workflows", methods=["GET"])
@login_required
def list_workflows():
    rows = V2Workflow.query.filter_by(tenant_id=current_user.id).order_by(V2Workflow.created_at.desc()).limit(100).all()
    return jsonify({"ok": True, "workflows": [
        {"id": row.id, "name": row.name, "status": row.status,
         "current_version": row.current_version,
         "created_at": row.created_at.isoformat() if row.created_at else None}
        for row in rows
    ]})


@marketing_v2_bp.route("/workflows", methods=["POST"])
@login_required
def post_workflow():
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        workflow, version = create_validated_workflow(
            tenant_id=current_user.id, name=data.get("name"),
            description=data.get("description"), definition=data.get("definition"),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "workflow": {
            "id": workflow.id, "name": workflow.name,
            "status": workflow.status, "version_id": version.id,
        }}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc))
    except Exception:
        from models import db
        db.session.rollback()
        raise


@marketing_v2_bp.route("/workflows/<workflow_id>/activate", methods=["POST"])
@login_required
def post_workflow_activation(workflow_id):
    try:
        workflow = activate_workflow(tenant_id=current_user.id, workflow_id=workflow_id)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "workflow_id": workflow.id, "status": workflow.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Workflow not found." else 409)




@marketing_v2_bp.route("/workflows/<workflow_id>/pause", methods=["POST"])
@login_required
def post_workflow_pause(workflow_id):
    try:
        workflow = pause_workflow(tenant_id=current_user.id, workflow_id=workflow_id)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "workflow_id": workflow.id, "status": workflow.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Workflow not found." else 409)

@marketing_v2_bp.route("/workflows/<workflow_id>/runs", methods=["POST"])
@login_required
def post_workflow_run(workflow_id):
    data = _json_object() or {}
    try:
        run, created = fire_workflow(
            tenant_id=current_user.id, workflow_id=workflow_id,
            trigger_payload=data.get("payload") or {},
            idempotency_key=request.headers.get("Idempotency-Key") or data.get("idempotency_key"),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "run_id": run.id, "status": run.status,
                        "created": created}), 202 if created else 200
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if str(exc) == "Active workflow not found." else 409)
    except Exception:
        from models import db
        db.session.rollback()
        raise


@marketing_v2_bp.route("/brands/<brand_id>", methods=["GET", "PATCH"])
@login_required
def brand_detail_or_update(brand_id):
    """Read a complete versioned brand profile or create a new immutable version."""
    brand = V2Brand.query.filter_by(
        id=brand_id, tenant_id=current_user.id, status="active"
    ).first()
    if brand is None:
        return _error("Brand not found.", 404)

    version = V2BrandVersion.query.filter_by(
        id=brand.current_version_id, brand_id=brand.id
    ).first() if brand.current_version_id else None

    if request.method == "GET":
        return jsonify({"ok": True, "brand": {
            "id": brand.id, "name": brand.name, "status": brand.status,
            "current_version_id": version.id if version else None,
            "version": version.version if version else None,
            "identity": version.identity if version else {},
            "voice": version.voice if version else {},
            "audience": version.audience if version else {},
            "channels": version.channels if version else {},
            "guidelines": version.guidelines if version else {},
        }})

    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    allowed = ("identity", "voice", "audience", "channels", "guidelines")
    current = {
        "identity": deepcopy((version.identity if version else {}) or {}),
        "voice": deepcopy((version.voice if version else {}) or {}),
        "audience": deepcopy((version.audience if version else {}) or {}),
        "channels": deepcopy((version.channels if version else {}) or {}),
        "guidelines": deepcopy((version.guidelines if version else {}) or {}),
    }
    for group in allowed:
        if group in data:
            if not isinstance(data[group], dict):
                return _error(f"{group} must be a JSON object.")
            current[group].update(data[group])

    try:
        updated_brand, updated_version = create_brand_version(
            tenant_id=current_user.id, brand_id=brand.id,
            identity=current["identity"], voice=current["voice"],
            audience=current["audience"], channels=current["channels"],
            guidelines=current["guidelines"],
        )
        if "name" in data:
            name = data["name"]
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
                raise DomainError("Brand name must be between 1 and 160 characters.")
            updated_brand.name = name.strip()
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "brand": {
            "id": updated_brand.id, "name": updated_brand.name,
            "version_id": updated_version.id, "version": updated_version.version,
        }})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 400)
    except Exception:
        from models import db
        db.session.rollback()
        raise


@marketing_v2_bp.route("/brands/<brand_id>/archive", methods=["POST"])
@login_required
def archive_brand(brand_id):
    """Archive an owned brand without deleting its versions or campaign snapshots."""
    brand = V2Brand.query.filter_by(
        id=brand_id, tenant_id=current_user.id, status="active"
    ).first()
    if brand is None:
        return _error("Brand not found.", 404)
    brand.status = "archived"
    from models import db
    db.session.commit()
    return jsonify({"ok": True, "brand_id": brand.id, "status": brand.status})


@marketing_v2_bp.route("/campaigns/<campaign_id>/tasks", methods=["POST"])
@login_required
def post_campaign_task(campaign_id):
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        task = create_campaign_task(tenant_id=current_user.id, campaign_id=campaign_id,
            name=data.get("name"), task_type=data.get("task_type"),
            provider=data.get("provider"), priority=data.get("priority", 0),
            input_payload=data.get("input"))
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "task": {"id": task.id, "name": task.name,
            "task_type": task.task_type, "status": task.status, "progress": task.progress}}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 400)


@marketing_v2_bp.route("/campaigns/<campaign_id>/tasks/<task_id>", methods=["PATCH"])
@login_required
def patch_campaign_task(campaign_id, task_id):
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        task = update_campaign_task(tenant_id=current_user.id, campaign_id=campaign_id,
            task_id=task_id, status=data.get("status"), progress=data.get("progress"),
            result_payload=data.get("result"), error_message=data.get("error_message"))
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "task": {"id": task.id, "status": task.status,
            "progress": task.progress, "completed_at": task.completed_at.isoformat() if task.completed_at else None}})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)


@marketing_v2_bp.route("/campaigns/<campaign_id>/assets", methods=["POST"])
@login_required
def post_campaign_asset(campaign_id):
    data = _json_object()
    if data is None:
        return _error("A JSON object is required.")
    try:
        asset = create_campaign_asset(tenant_id=current_user.id, campaign_id=campaign_id,
            asset_type=data.get("asset_type"), title=data.get("title"), content=data.get("content"),
            file_url=data.get("file_url"), thumbnail_url=data.get("thumbnail_url"),
            metadata=data.get("metadata"), provider=data.get("provider"),
            generation_seconds=data.get("generation_seconds"), task_id=data.get("task_id"),
            item_id=data.get("item_id"))
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "asset": {"id": asset.id, "asset_type": asset.asset_type}}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 400)


@marketing_v2_bp.route("/campaigns/<campaign_id>/<action>", methods=["POST"])
@login_required
def campaign_lifecycle_action(campaign_id, action):
    if action not in ("pause", "resume", "cancel"):
        return _error("Unsupported campaign action.", 404)
    try:
        campaign = set_campaign_execution_state(tenant_id=current_user.id,
            campaign_id=campaign_id, action=action)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign_id": campaign.id, "status": campaign.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)



@marketing_v2_bp.route("/campaigns/<campaign_id>/generate-social-posts", methods=["POST"])
@login_required
def post_social_campaign_batch(campaign_id):
    data = _json_object() or {}
    try:
        items = generate_social_campaign_batch(
            tenant_id=current_user.id, campaign_id=campaign_id,
            channels=data.get("channels"),
            posts_per_channel=data.get("posts_per_channel", 1),
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "created": len(items), "items": [
            {"id": item.id, "channel": item.channel, "content": item.content,
             "status": item.status} for item in items
        ]}), 201
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 400)


@marketing_v2_bp.route("/campaign-items/<item_id>", methods=["PATCH"])
@login_required
def patch_social_campaign_item(item_id):
    data = _json_object()
    if data is None or not isinstance(data.get("content"), dict):
        return _error("A content JSON object is required.")
    try:
        item = update_campaign_item(tenant_id=current_user.id, item_id=item_id, content=data["content"])
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "item_id": item.id, "status": item.status, "content": item.content})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)


@marketing_v2_bp.route("/campaign-items/<item_id>/cancel", methods=["POST"])
@login_required
def post_campaign_item_cancel(item_id):
    try:
        item = cancel_campaign_item(tenant_id=current_user.id, item_id=item_id)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "item_id": item.id, "status": item.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)


@marketing_v2_bp.route("/campaign-items/<item_id>/schedule", methods=["POST"])
@login_required
def post_campaign_item_schedule(item_id):
    data = _json_object() or {}
    if not isinstance(data.get("scheduled_at"), str):
        return _error("scheduled_at ISO-8601 timestamp is required.")
    try:
        scheduled_at = datetime.fromisoformat(data["scheduled_at"].replace("Z", "+00:00"))
        campaign, item = schedule_campaign_item(
            tenant_id=current_user.id, item_id=item_id, scheduled_at=scheduled_at,
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "campaign_id": campaign.id, "item_id": item.id,
                        "status": item.status, "scheduled_at": item.scheduled_at.isoformat()}), 202
    except (ValueError, DomainError) as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)



@marketing_v2_bp.route("/social-settings", methods=["GET", "PATCH"])
@login_required
def social_settings_api():
    from models import db
    try:
        if request.method == "GET":
            settings = get_or_create_social_settings(current_user.id)
        else:
            data = _json_object()
            if data is None:
                return _error("A JSON object is required.")
            settings = update_social_settings(tenant_id=current_user.id, data=data)
        db.session.commit()
        return jsonify({"ok": True, "settings": serialize_social_settings(settings)})
    except DomainError as exc:
        db.session.rollback()
        return _error(str(exc), 400)


@marketing_v2_bp.route("/social-settings/emergency-pause", methods=["POST"])
@login_required
def social_settings_emergency_pause():
    data = _json_object()
    if data is None or not isinstance(data.get("paused"), bool):
        return _error("paused must be true or false.")
    from models import db
    try:
        settings = update_social_settings(
            tenant_id=current_user.id, data={"emergency_paused": data["paused"]}
        )
        db.session.commit()
        return jsonify({"ok": True, "emergency_paused": settings.emergency_paused})
    except DomainError as exc:
        db.session.rollback()
        return _error(str(exc), 400)



@marketing_v2_bp.route("/workflows/<workflow_id>/runs/<run_id>", methods=["GET"])
@login_required
def get_workflow_run_detail(workflow_id, run_id):
    workflow = V2Workflow.query.filter_by(
        id=workflow_id, tenant_id=current_user.id
    ).first()
    if workflow is None:
        return _error("Workflow not found.", 404)
    run = V2WorkflowRun.query.filter_by(
        id=run_id, workflow_id=workflow.id, tenant_id=current_user.id
    ).first()
    if run is None:
        return _error("Workflow run not found.", 404)
    steps = V2WorkflowStep.query.filter_by(run_id=run.id).order_by(
        V2WorkflowStep.position.asc()
    ).all()
    return jsonify({"ok": True, "run": {
        "id": run.id, "status": run.status, "attempts": run.attempts,
        "trigger": run.trigger_payload, "context": run.context,
        "last_error_code": run.last_error_code,
        "last_error": run.last_error_message,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "steps": [{
            "id": step.id, "key": step.step_key, "type": step.step_type,
            "status": step.status, "input": step.input_payload,
            "output": step.output_payload, "last_error": step.last_error,
            "available_at": step.available_at.isoformat() if step.available_at else None,
            "finished_at": step.finished_at.isoformat() if step.finished_at else None,
        } for step in steps],
    }})



@marketing_v2_bp.route("/workflows/<workflow_id>", methods=["GET", "PATCH"])
@login_required
def workflow_detail_or_update(workflow_id):
    workflow = V2Workflow.query.filter_by(
        id=workflow_id, tenant_id=current_user.id
    ).first()
    if workflow is None:
        return _error("Workflow not found.", 404)
    if request.method == "GET":
        version = V2WorkflowVersion.query.filter_by(
            workflow_id=workflow.id, version=workflow.current_version
        ).first()
        return jsonify({"ok": True, "workflow": {
            "id": workflow.id, "name": workflow.name,
            "description": workflow.description, "status": workflow.status,
            "current_version": workflow.current_version,
            "definition": version.definition if version else None,
        }})
    data = _json_object()
    if data is None or not isinstance(data.get("definition"), dict):
        return _error("An updated workflow definition object is required.")
    try:
        updated, version = update_validated_workflow(
            tenant_id=current_user.id, workflow_id=workflow.id,
            name=data.get("name"), description=data.get("description"),
            definition=data["definition"],
        )
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "workflow": {
            "id": updated.id, "name": updated.name,
            "status": updated.status, "current_version": updated.current_version,
            "version_id": version.id,
        }})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 409)


@marketing_v2_bp.route("/workflows/<workflow_id>/archive", methods=["POST"])
@login_required
def workflow_archive_api(workflow_id):
    try:
        workflow = archive_workflow(tenant_id=current_user.id, workflow_id=workflow_id)
        from models import db
        db.session.commit()
        return jsonify({"ok": True, "workflow_id": workflow.id, "status": workflow.status})
    except DomainError as exc:
        from models import db
        db.session.rollback()
        return _error(str(exc), 404 if "not found" in str(exc).lower() else 400)



# Isolated v2 workspace pages. Legacy pages remain available during parity testing.
@marketing_v2_bp.route("/workspace", methods=["GET"])
@login_required
def marketing_v2_workspace():
    return render_template("main/marketing_v2_workspace.html")


@marketing_v2_bp.route("/legacy-import/preview", methods=["GET"])
@login_required
def preview_legacy_marketing_import():
    """Read-only, tenant-scoped inventory; never writes or queues imported work."""
    try:
        from marketing_engines.legacy_compat import build_legacy_marketing_inventory
        return jsonify({
            "ok": True,
            "inventory": build_legacy_marketing_inventory(current_user.id),
        })
    except Exception:
        # Keep database/schema details out of customer-facing responses.
        import logging
        logging.getLogger(__name__).exception("Legacy marketing import preview failed")
        return _error("Legacy marketing inventory is temporarily unavailable.", 503)



@marketing_v2_bp.route("/legacy-import/import", methods=["POST"])
@login_required
def import_legacy_marketing():
    """Explicitly import the signed-in tenant's legacy marketing data once."""
    data = _json_object()
    if data is None or data.get("confirm") is not True:
        return _error("Explicit confirmation is required: send confirm=true.", 400)
    from models import db
    try:
        from marketing_engines.legacy_importer import import_legacy_marketing_data
        result = import_legacy_marketing_data(current_user.id)
        db.session.commit()
        return jsonify({
            "ok": True,
            "message": "Legacy marketing data imported safely. No posts were published and no workflows were started.",
            "import": result,
        }), 200
    except ValueError as exc:
        db.session.rollback()
        return _error(str(exc), 400)
    except Exception:
        db.session.rollback()
        import logging
        logging.getLogger(__name__).exception("Legacy marketing import failed")
        return _error("Legacy marketing import failed; no changes were committed.", 500)
