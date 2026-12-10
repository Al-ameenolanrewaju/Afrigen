"""Authenticated HTTP API for the new marketing engines.

This API is additive and namespaced; legacy routes remain available during parity work.
"""
from datetime import datetime
from copy import deepcopy
from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from marketing_engines.services import (
    DomainError, create_brand, create_campaign, approve_campaign, schedule_campaign,
    create_brand_asset, list_brand_assets, create_brand_version,
)
from marketing_engines.automation import (
    create_validated_workflow, activate_workflow, pause_workflow, fire_workflow,
)
from marketing_engines.campaigns import create_campaign_item, generate_campaign_item_content, approve_campaign_item, approve_campaign_with_event, queue_campaign_execution, retry_campaign_delivery
from marketing_engines.v2_execution_models import V2CampaignDelivery, V2CampaignEvent
from marketing_engines.v2_models import V2Brand, V2Campaign, V2Workflow, V2WorkflowRun, V2WorkflowVersion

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
        campaign = create_campaign(
            tenant_id=current_user.id,
            title=data.get("title"),
            objective=data.get("objective"),
            brand_id=data.get("brand_id"),
            brief=data.get("brief"),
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
    return jsonify({"ok": True, "campaign": {
        "id": campaign.id, "title": campaign.title, "objective": campaign.objective,
        "status": campaign.status, "brief": campaign.brief,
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
