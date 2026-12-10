"""Versioned workflow definition validation and durable run creation."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta, time
import calendar
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from marketing_engines.services import DomainError, create_workflow, enqueue_workflow_run
from marketing_engines.v2_models import V2Workflow, V2WorkflowVersion


ALLOWED_TRIGGERS = {"manual", "campaign.approved", "campaign.completed", "schedule", "daily", "weekly", "monthly"}
ALLOWED_STEP_TYPES = {"condition", "delay", "generate_text", "generate_image", "generate_video", "generate_voice", "ai_assistant", "prompt_refinement", "publish_social"}


def validate_definition(definition):
    if not isinstance(definition, dict):
        raise DomainError("Workflow definition must be an object.")
    trigger = definition.get("trigger")
    if not isinstance(trigger, dict) or trigger.get("type") not in ALLOWED_TRIGGERS:
        raise DomainError("Workflow trigger is not supported.")
    trigger = deepcopy(trigger)
    if trigger.get("type") in ("daily", "weekly", "monthly"):
        trigger["frequency"] = trigger["type"]
        trigger["type"] = "schedule"
    if trigger.get("type") == "schedule":
        at = trigger.get("at")
        if at is not None:
            if not isinstance(at, str):
                raise DomainError("Scheduled trigger.at must be an ISO-8601 timestamp.")
            try:
                parsed_at = datetime.fromisoformat(at.replace("Z", "+00:00"))
            except ValueError:
                raise DomainError("Workflow schedule timestamp is invalid.")
            if parsed_at.tzinfo is None:
                raise DomainError("Workflow schedule timestamp must include a timezone.")
            if parsed_at <= datetime.now(timezone.utc):
                raise DomainError("Workflow schedule must be in the future.")
        else:
            frequency = trigger.get("frequency")
            if frequency not in ("daily", "weekly", "monthly"):
                raise DomainError("Recurring schedules require daily, weekly or monthly frequency.")
            schedule_time = trigger.get("time")
            if not isinstance(schedule_time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", schedule_time):
                raise DomainError("Recurring schedule time must use HH:MM.")
            zone_name = trigger.get("timezone", "Africa/Lagos")
            if not isinstance(zone_name, str) or len(zone_name) > 80:
                raise DomainError("Recurring schedule timezone is invalid.")
            try:
                ZoneInfo(zone_name)
            except ZoneInfoNotFoundError:
                raise DomainError("Recurring schedule timezone must be a valid IANA timezone.")
            trigger["timezone"] = zone_name
            if frequency == "weekly":
                weekday = trigger.get("day_of_week")
                if isinstance(weekday, bool) or not isinstance(weekday, int) or not 0 <= weekday <= 6:
                    raise DomainError("Weekly schedules require day_of_week from 0 (Monday) to 6 (Sunday).")
            if frequency == "monthly":
                month_day = trigger.get("day_of_month")
                if isinstance(month_day, bool) or not isinstance(month_day, int) or not 1 <= month_day <= 31:
                    raise DomainError("Monthly schedules require day_of_month from 1 to 31.")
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
            if trigger.get("at"):
                scheduled_at = datetime.fromisoformat(trigger["at"].replace("Z", "+00:00"))
                if scheduled_at <= datetime.now(timezone.utc):
                    raise DomainError("Workflow schedule must still be in the future when activated.")
            else:
                scheduled_at = next_scheduled_occurrence(trigger)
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


def next_scheduled_occurrence(trigger, after=None):
    """Calculate the next daily, weekly or monthly occurrence in its IANA timezone."""
    after = after or datetime.now(timezone.utc)
    if after.tzinfo is None:
        raise DomainError("Schedule calculation requires a timezone-aware reference time.")
    zone = ZoneInfo(trigger.get("timezone", "Africa/Lagos"))
    local_now = after.astimezone(zone)
    hour, minute = (int(part) for part in trigger["time"].split(":"))
    frequency = trigger.get("frequency")
    if frequency == "daily":
        candidate_date = local_now.date()
        candidate = datetime.combine(candidate_date, time(hour, minute), tzinfo=zone)
        if candidate <= local_now:
            candidate = datetime.combine(candidate_date + timedelta(days=1), time(hour, minute), tzinfo=zone)
    elif frequency == "weekly":
        target = trigger["day_of_week"]
        days = (target - local_now.weekday()) % 7
        candidate_date = local_now.date() + timedelta(days=days)
        candidate = datetime.combine(candidate_date, time(hour, minute), tzinfo=zone)
        if candidate <= local_now:
            candidate = datetime.combine(candidate_date + timedelta(days=7), time(hour, minute), tzinfo=zone)
    elif frequency == "monthly":
        day = trigger["day_of_month"]
        year, month = local_now.year, local_now.month
        month_day = min(day, calendar.monthrange(year, month)[1])
        candidate = datetime.combine(datetime(year, month, month_day).date(), time(hour, minute), tzinfo=zone)
        if candidate <= local_now:
            month += 1
            if month > 12:
                month = 1
                year += 1
            month_day = min(day, calendar.monthrange(year, month)[1])
            candidate = datetime.combine(datetime(year, month, month_day).date(), time(hour, minute), tzinfo=zone)
    else:
        raise DomainError("Unsupported recurring schedule frequency.")
    return candidate.astimezone(timezone.utc)


def enqueue_next_recurring_workflow_run(run):
    """Schedule the next occurrence after a successful recurring workflow run."""
    from sqlalchemy import select
    from models import db
    from marketing_engines.services import enqueue_workflow_run
    from marketing_engines.v2_models import V2Workflow, V2WorkflowVersion
    workflow = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.id == run.workflow_id,
            V2Workflow.tenant_id == run.tenant_id,
            V2Workflow.status == "active",
        )
    ).scalar_one_or_none()
    if workflow is None:
        return None
    version = db.session.execute(select(V2WorkflowVersion).where(
        V2WorkflowVersion.workflow_id == workflow.id,
        V2WorkflowVersion.version == workflow.current_version,
    )).scalar_one_or_none()
    if version is None:
        return None
    trigger = (version.definition or {}).get("trigger") or {}
    if trigger.get("type") != "schedule" or trigger.get("at"):
        return None
    reference_time = datetime.now(timezone.utc)
    scheduled_value = (run.trigger_payload or {}).get("scheduled_at")
    if isinstance(scheduled_value, str):
        try:
            scheduled_reference = datetime.fromisoformat(scheduled_value.replace("Z", "+00:00"))
            if scheduled_reference.tzinfo is not None and scheduled_reference > reference_time:
                reference_time = scheduled_reference
        except ValueError:
            pass
    next_at = next_scheduled_occurrence(trigger, after=reference_time)
    return enqueue_workflow_run(
        tenant_id=run.tenant_id,
        workflow_id=workflow.id,
        trigger_payload={"event_type": "schedule", "scheduled_at": next_at.isoformat()},
        idempotency_key=f"schedule:{workflow.id}:{version.id}:{int(next_at.timestamp())}",
        available_at=next_at,
    )



def update_validated_workflow(*, tenant_id, workflow_id, name, definition, description=None):
    from sqlalchemy import select
    from models import db
    normalized = validate_definition(definition)
    workflow = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.id == workflow_id,
            V2Workflow.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if workflow is None:
        raise DomainError("Workflow not found.")
    if workflow.status not in ("draft", "paused"):
        raise DomainError("Pause an active workflow before editing its definition.")
    if name is not None:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 160:
            raise DomainError("Workflow name must be between 1 and 160 characters.")
        workflow.name = name.strip()
    if description is not None:
        if not isinstance(description, str) or len(description) > 2000:
            raise DomainError("Workflow description must be 2000 characters or fewer.")
        workflow.description = description.strip() or None
    next_version = workflow.current_version + 1
    version = V2WorkflowVersion(
        workflow_id=workflow.id, version=next_version,
        definition=normalized,
    )
    db.session.add(version)
    workflow.current_version = next_version
    db.session.flush()
    return workflow, version


def archive_workflow(*, tenant_id, workflow_id):
    from sqlalchemy import select
    from models import db
    from marketing_engines.v2_models import V2WorkflowRun
    workflow = db.session.execute(
        select(V2Workflow).where(
            V2Workflow.id == workflow_id,
            V2Workflow.tenant_id == tenant_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if workflow is None:
        raise DomainError("Workflow not found.")
    if workflow.status == "archived":
        return workflow
    workflow.status = "archived"
    pending_runs = V2WorkflowRun.query.filter(
        V2WorkflowRun.workflow_id == workflow.id,
        V2WorkflowRun.status.in_(("queued", "waiting")),
    ).all()
    for run in pending_runs:
        run.status = "cancelled"
        run.finished_at = datetime.now(timezone.utc)
        run.lease_owner = None
        run.lease_expires_at = None
    db.session.flush()
    return workflow

