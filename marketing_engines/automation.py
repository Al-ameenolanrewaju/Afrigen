"""Versioned workflow definition validation and durable run creation."""
from copy import deepcopy
from datetime import datetime, timezone
from marketing_engines.services import DomainError, create_workflow, enqueue_workflow_run
from marketing_engines.v2_models import V2Workflow, V2WorkflowVersion


ALLOWED_TRIGGERS = {"manual", "campaign.approved", "campaign.completed", "schedule"}
ALLOWED_STEP_TYPES = {"condition", "delay", "generate_text", "generate_image", "generate_video", "generate_voice", "ai_assistant", "prompt_refinement", "publish_social"}


def validate_definition(definition):
    if not isinstance(definition, dict):
        raise DomainError("Workflow definition must be an object.")
    trigger = definition.get("trigger")
    if not isinstance(trigger, dict) or trigger.get("type") not in ALLOWED_TRIGGERS:
        raise DomainError("Workflow trigger is not supported.")
    if trigger.get("type") == "schedule":
        at = trigger.get("at")
        if not isinstance(at, str):
            raise DomainError("Scheduled workflows require an ISO-8601 trigger.at timestamp.")
        try:
            parsed_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
        except ValueError:
            raise DomainError("Workflow schedule timestamp is invalid.")
        if parsed_at.tzinfo is None:
            raise DomainError("Workflow schedule timestamp must include a timezone.")
        if parsed_at <= datetime.now(timezone.utc):
            raise DomainError("Workflow schedule must be in the future.")
    steps = definition.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > 100:
        raise DomainError("Workflow must contain between 1 and 100 steps.")
    seen = set()
    normalized = []
    for position, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise DomainError(f"Step {position + 1} must be an object.")
        key = raw.get("key")
        kind = raw.get("type")
        if not isinstance(key, str) or not key.strip() or len(key) > 120:
            raise DomainError(f"Step {position + 1} requires a valid key.")
        if key in seen:
            raise DomainError(f"Duplicate workflow step key: {key}.")
        if kind not in ALLOWED_STEP_TYPES:
            raise DomainError(f"Unsupported workflow step type: {kind}.")
        seen.add(key)
        config = raw.get("config") or {}
        if not isinstance(config, dict):
            raise DomainError(f"Step {key} config must be an object.")
        if "when" in config and not isinstance(config["when"], dict):
            raise DomainError(f"Step {key} when condition must be an object.")
        if kind in {"generate_text", "generate_image", "generate_video", "generate_voice", "ai_assistant", "prompt_refinement"}:
            prompt = config.get("prompt") or config.get("text")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 8000:
                raise DomainError(f"Step {key} requires a prompt of 1 to 8000 characters.")
        normalized.append({"key": key, "type": kind, "config": deepcopy(config), "position": position})
    return {"trigger": deepcopy(trigger), "steps": normalized, "version": 1}


def create_validated_workflow(*, tenant_id, name, definition, description=None):
    normalized = validate_definition(definition)
    return create_workflow(
        tenant_id=tenant_id, name=name, description=description, definition=normalized
    )


def activate_workflow(*, tenant_id, workflow_id):
    from sqlalchemy import select
    from models import db
    workflow = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.id == workflow_id,
            V2Workflow.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if workflow is None:
        raise DomainError("Workflow not found.")
    if workflow.status not in ("draft", "paused"):
        raise DomainError("Only draft or paused workflows can be activated.")
    workflow.status = "active"
    db.session.flush()
    version = db.session.execute(
        select(V2WorkflowVersion).where(
            V2WorkflowVersion.workflow_id == workflow.id,
            V2WorkflowVersion.version == workflow.current_version,
        )
    ).scalar_one_or_none()
    if version is not None:
        trigger = (version.definition or {}).get("trigger") or {}
        if trigger.get("type") == "schedule":
            scheduled_at = datetime.fromisoformat(trigger["at"].replace("Z", "+00:00"))
            if scheduled_at <= datetime.now(timezone.utc):
                raise DomainError("Workflow schedule must still be in the future when activated.")
            enqueue_workflow_run(
                tenant_id=tenant_id,
                workflow_id=workflow.id,
                trigger_payload={"event_type": "schedule", "scheduled_at": scheduled_at.isoformat()},
                idempotency_key=f"schedule:{workflow.id}:{version.id}:{int(scheduled_at.timestamp())}",
                available_at=scheduled_at,
            )
    db.session.flush()
    return workflow


def fire_workflow(*, tenant_id, workflow_id, trigger_payload, idempotency_key):
    if not isinstance(trigger_payload or {}, dict):
        raise DomainError("Trigger payload must be an object.")
    return enqueue_workflow_run(
        tenant_id=tenant_id,
        workflow_id=workflow_id,
        trigger_payload=trigger_payload or {},
        idempotency_key=idempotency_key,
    )



def fire_event_workflows(*, tenant_id, event_type, event_id, payload=None):
    """Enqueue active workflows subscribed to a domain event exactly once."""
    from sqlalchemy import select
    from models import db
    from marketing_engines.v2_models import V2Workflow, V2WorkflowVersion
    if event_type not in {"campaign.approved", "campaign.completed"}:
        return []
    workflows = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.tenant_id == tenant_id,
            V2Workflow.status == "active",
        )
    ).scalars().all()
    queued = []
    event_payload = payload if isinstance(payload, dict) else {}
    for workflow in workflows:
        version = db.session.execute(
            select(V2WorkflowVersion).where(
                V2WorkflowVersion.workflow_id == workflow.id,
                V2WorkflowVersion.version == workflow.current_version,
            )
        ).scalar_one_or_none()
        if version is None:
            continue
        trigger = (version.definition or {}).get("trigger") or {}
        if trigger.get("type") != event_type:
            continue
        filters = trigger.get("filters") or {}
        if not isinstance(filters, dict):
            continue
        if any(event_payload.get(key) != value for key, value in filters.items()):
            continue
        run, created = enqueue_workflow_run(
            tenant_id=tenant_id,
            workflow_id=workflow.id,
            trigger_payload={"event_type": event_type, "event_id": event_id, **event_payload},
            idempotency_key=f"event:{event_id}:workflow:{workflow.id}",
        )
        if created:
            queued.append(run.id)
    return queued



def pause_workflow(*, tenant_id, workflow_id):
    from sqlalchemy import select
    from models import db
    workflow = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.id == workflow_id,
            V2Workflow.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if workflow is None:
        raise DomainError("Workflow not found.")
    if workflow.status != "active":
        raise DomainError("Only active workflows can be paused.")
    workflow.status = "paused"
    db.session.flush()
    return workflow
