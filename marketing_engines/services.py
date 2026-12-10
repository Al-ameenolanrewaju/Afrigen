"""Application services for the isolated v2 marketing domains.

Functions flush but do not commit; transaction boundaries belong to the caller.
"""
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from models import db
from marketing_engines.v2_models import (
    V2Brand, V2BrandVersion, V2BrandAsset, V2Campaign, V2Workflow,
    V2WorkflowVersion, V2WorkflowRun, V2JobOutbox,
)


class DomainError(ValueError):
    """A safe, expected domain validation or authorization failure."""


def utcnow():
    return datetime.now(timezone.utc)


def _required_text(value, field, limit):
    if not isinstance(value, str) or not value.strip():
        raise DomainError(f"{field} is required.")
    value = value.strip()
    if len(value) > limit:
        raise DomainError(f"{field} must be {limit} characters or fewer.")
    return value


def _json_dict(value, field):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise DomainError(f"{field} must be a JSON object.")
    return deepcopy(value)


def create_brand(*, tenant_id, name, identity=None, voice=None,
                 audience=None, channels=None, guidelines=None):
    name = _required_text(name, "Brand name", 160)
    brand = V2Brand(tenant_id=tenant_id, name=name, status="active")
    db.session.add(brand)
    db.session.flush()

    version = V2BrandVersion(
        brand_id=brand.id,
        version=1,
        identity=_json_dict(identity, "Brand identity"),
        voice=_json_dict(voice, "Brand voice"),
        audience=_json_dict(audience, "Brand audience"),
        channels=_json_dict(channels, "Brand channels"),
        guidelines=_json_dict(guidelines, "Brand guidelines"),
        created_by=tenant_id,
    )
    db.session.add(version)
    db.session.flush()
    brand.current_version_id = version.id
    db.session.flush()
    return brand, version


def create_brand_version(*, tenant_id, brand_id, identity=None, voice=None,
                         audience=None, channels=None, guidelines=None):
    brand = db.session.execute(
        select(V2Brand).where(
            V2Brand.id == brand_id,
            V2Brand.tenant_id == tenant_id,
            V2Brand.status == "active",
        ).with_for_update()
    ).scalar_one_or_none()
    if brand is None:
        raise DomainError("Brand not found.")

    latest = db.session.execute(
        select(V2BrandVersion)
        .where(V2BrandVersion.brand_id == brand.id)
        .order_by(V2BrandVersion.version.desc())
        .limit(1)
    ).scalar_one_or_none()
    version_number = (latest.version if latest else 0) + 1
    version = V2BrandVersion(
        brand_id=brand.id,
        version=version_number,
        identity=_json_dict(identity if identity is not None else (latest.identity if latest else {}), "Brand identity"),
        voice=_json_dict(voice if voice is not None else (latest.voice if latest else {}), "Brand voice"),
        audience=_json_dict(audience if audience is not None else (latest.audience if latest else {}), "Brand audience"),
        channels=_json_dict(channels if channels is not None else (latest.channels if latest else {}), "Brand channels"),
        guidelines=_json_dict(guidelines if guidelines is not None else (latest.guidelines if latest else {}), "Brand guidelines"),
        created_by=tenant_id,
    )
    db.session.add(version)
    db.session.flush()
    brand.current_version_id = version.id
    db.session.flush()
    return brand, version


def create_campaign(*, tenant_id, title, objective, brand_id=None, brief=None):
    title = _required_text(title, "Campaign title", 200)
    objective = _required_text(objective, "Campaign objective", 10000)
    brand = None
    version = None
    snapshot = {}
    if brand_id:
        brand = db.session.execute(
            select(V2Brand).where(
                V2Brand.id == brand_id,
                V2Brand.tenant_id == tenant_id,
                V2Brand.status == "active",
            )
        ).scalar_one_or_none()
        if brand is None:
            raise DomainError("Brand not found.")
        if brand.current_version_id:
            version = db.session.get(V2BrandVersion, brand.current_version_id)
            if version is None or version.brand_id != brand.id:
                raise DomainError("Brand version is unavailable.")
            snapshot = {
                "brand_id": brand.id,
                "brand_version_id": version.id,
                "version": version.version,
                "identity": deepcopy(version.identity or {}),
                "voice": deepcopy(version.voice or {}),
                "audience": deepcopy(version.audience or {}),
                "channels": deepcopy(version.channels or {}),
                "guidelines": deepcopy(version.guidelines or {}),
            }

    campaign = V2Campaign(
        tenant_id=tenant_id,
        brand_id=brand.id if brand else None,
        brand_version_id=version.id if version else None,
        title=title,
        objective=objective,
        brief=_json_dict(brief, "Campaign brief"),
        brand_snapshot=snapshot,
        status="draft",
    )
    db.session.add(campaign)
    db.session.flush()
    return campaign


def approve_campaign(*, tenant_id, campaign_id):
    campaign = db.session.execute(
        select(V2Campaign).where(
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")
    if campaign.status not in ("draft", "pending_approval"):
        raise DomainError("Only draft campaigns can be approved.")
    campaign.status = "approved"
    campaign.approved_at = utcnow()
    db.session.flush()
    return campaign


def schedule_campaign(*, tenant_id, campaign_id, scheduled_at):
    if not isinstance(scheduled_at, datetime) or scheduled_at.tzinfo is None:
        raise DomainError("scheduled_at must be a timezone-aware datetime.")
    if scheduled_at <= utcnow():
        raise DomainError("Campaign schedule must be in the future.")
    campaign = db.session.execute(
        select(V2Campaign).where(
            V2Campaign.id == campaign_id,
            V2Campaign.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if campaign is None:
        raise DomainError("Campaign not found.")
    if (campaign.brief or {}).get("campaign_type") == "production":
        raise DomainError("Production task campaigns cannot use the social publishing scheduler.")
    if campaign.status != "approved":
        raise DomainError("Campaign must be approved before scheduling.")
    campaign.status = "scheduled"
    campaign.scheduled_at = scheduled_at.astimezone(timezone.utc)
    db.session.add(V2JobOutbox(
        tenant_id=tenant_id,
        topic="campaign.execute",
        payload={"campaign_id": campaign.id},
        dedupe_key=f"campaign.execute:{campaign.id}",
        status="pending",
        available_at=campaign.scheduled_at,
    ))
    db.session.flush()
    return campaign


def create_workflow(*, tenant_id, name, definition, description=None):
    name = _required_text(name, "Workflow name", 160)
    if not isinstance(definition, dict) or not isinstance(definition.get("steps"), list):
        raise DomainError("Workflow definition must contain a steps list.")
    workflow = V2Workflow(
        tenant_id=tenant_id,
        name=name,
        description=(description or "").strip() or None,
        status="draft",
        current_version=1,
    )
    db.session.add(workflow)
    db.session.flush()
    version = V2WorkflowVersion(
        workflow_id=workflow.id,
        version=1,
        definition=deepcopy(definition),
    )
    db.session.add(version)
    db.session.flush()
    return workflow, version


def enqueue_workflow_run(*, tenant_id, workflow_id, trigger_payload=None,
                         idempotency_key, available_at=None):
    idempotency_key = _required_text(idempotency_key, "Idempotency key", 200)
    trigger_payload = _json_dict(trigger_payload, "Workflow trigger payload")
    if available_at is None:
        available_at = utcnow()
    if not isinstance(available_at, datetime) or available_at.tzinfo is None:
        raise DomainError("available_at must be a timezone-aware datetime.")
    workflow = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.id == workflow_id,
            V2Workflow.tenant_id == tenant_id,
            V2Workflow.status == "active",
        )
    ).scalar_one_or_none()
    if workflow is None:
        raise DomainError("Active workflow not found.")
    version = db.session.execute(
        select(V2WorkflowVersion).where(
            V2WorkflowVersion.workflow_id == workflow.id,
            V2WorkflowVersion.version == workflow.current_version,
        )
    ).scalar_one_or_none()
    if version is None:
        raise DomainError("Workflow version is unavailable.")

    existing = db.session.execute(
        select(V2WorkflowRun).where(
            V2WorkflowRun.idempotency_key == idempotency_key
        )
    ).scalar_one_or_none()
    if existing:
        if existing.tenant_id != tenant_id or existing.workflow_id != workflow.id:
            raise DomainError("Idempotency key is already in use.")
        return existing, False

    run = V2WorkflowRun(
        workflow_id=workflow.id,
        workflow_version_id=version.id,
        tenant_id=tenant_id,
        trigger_payload=deepcopy(trigger_payload or {}),
        context={},
        status="queued",
        idempotency_key=idempotency_key,
        available_at=available_at.astimezone(timezone.utc),
    )
    db.session.add(run)
    # Materialize the generated UUID before embedding it in the outbox payload.
    db.session.flush()
    db.session.add(V2JobOutbox(
        tenant_id=tenant_id,
        topic="workflow.execute",
        payload={"run_id": run.id},
        dedupe_key=f"workflow.execute:{idempotency_key}",
        status="pending",
        available_at=available_at.astimezone(timezone.utc),
    ))
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        existing = db.session.execute(
            select(V2WorkflowRun).where(
                V2WorkflowRun.idempotency_key == idempotency_key
            )
        ).scalar_one_or_none()
        if existing and existing.tenant_id == tenant_id and existing.workflow_id == workflow.id:
            return existing, False
        raise
    return run, True


def create_brand_asset(*, tenant_id, brand_id, asset_kind, storage_url, metadata=None):
    from urllib.parse import urlparse
    allowed_kinds = {"logo", "cover", "product", "campaign_reference", "guideline", "other"}
    if asset_kind not in allowed_kinds:
        raise DomainError("Unsupported brand asset type.")
    storage_url = _required_text(storage_url, "Asset URL", 1200)
    parsed = urlparse(storage_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise DomainError("Brand assets must use an HTTPS storage URL.")
    brand = db.session.execute(
        select(V2Brand).where(
            V2Brand.id == brand_id,
            V2Brand.tenant_id == tenant_id,
            V2Brand.status == "active",
        )
    ).scalar_one_or_none()
    if brand is None:
        raise DomainError("Brand not found.")
    asset = V2BrandAsset(
        brand_id=brand.id, asset_kind=asset_kind,
        storage_url=storage_url, metadata_json=_json_dict(metadata, "Asset metadata"),
    )
    db.session.add(asset)
    db.session.flush()
    return asset


def list_brand_assets(*, tenant_id, brand_id):
    brand = db.session.execute(
        select(V2Brand).where(
            V2Brand.id == brand_id,
            V2Brand.tenant_id == tenant_id,
        )
    ).scalar_one_or_none()
    if brand is None:
        raise DomainError("Brand not found.")
    return db.session.execute(
        select(V2BrandAsset).where(V2BrandAsset.brand_id == brand.id)
        .order_by(V2BrandAsset.created_at.desc())
    ).scalars().all()
