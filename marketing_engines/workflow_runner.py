"""Durable workflow runner with explicit, injected side-effect handlers.

No provider calls are made by this module unless a handler is supplied by the
application's provider adapter. Handlers must honor the supplied idempotency key.
"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from models import db
from marketing_engines.v2_models import V2WorkflowRun, V2WorkflowVersion, V2Workflow, V2JobOutbox
from marketing_engines.v2_execution_models import V2WorkflowStep, V2WorkflowStepAttempt


class WorkflowExecutionError(RuntimeError):
    pass


EXTERNAL_ACTION_STEP_TYPES = {
    "generate_text", "generate_image", "generate_video", "generate_voice",
    "ai_assistant", "prompt_refinement", "publish_social",
}


def _now():
    return datetime.now(timezone.utc)


def _as_utc(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _get_path(data, path):
    current = data
    for part in str(path).split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _evaluate_condition(config, context):
    path = config.get("path")
    if not isinstance(path, str) or not path:
        raise WorkflowExecutionError("Condition requires a context path.")
    actual = _get_path(context, path)
    operator = config.get("operator", "equals")
    expected = config.get("value")
    if operator == "equals":
        return actual == expected
    if operator == "not_equals":
        return actual != expected
    if operator == "exists":
        return actual is not None
    if operator == "contains":
        try:
            return expected in actual
        except TypeError:
            return False
    raise WorkflowExecutionError("Unsupported condition operator.")


def execute_workflow_run(*, run_id, handlers=None, worker_id="workflow-worker"):
    """Execute a queued run in ordered steps; external handlers are injected.

    Each handler receives (tenant_id, config, context, idempotency_key) and must be
    idempotent. The same key is reused after worker crashes/retries.
    """
    handlers = handlers or {}
    run = db.session.execute(
        select(V2WorkflowRun).where(V2WorkflowRun.id == run_id).with_for_update()
    ).scalar_one_or_none()
    if run is None:
        raise WorkflowExecutionError("Workflow run not found.")
    if run.status in ("succeeded", "cancelled"):
        return run
    workflow = db.session.get(V2Workflow, run.workflow_id)
    if workflow is None or workflow.status != "active":
        run.status = "cancelled"
        run.finished_at = _now()
        run.lease_owner = None
        run.lease_expires_at = None
        db.session.commit()
        return run
    if run.lease_owner and run.lease_owner != worker_id and run.lease_expires_at and _as_utc(run.lease_expires_at) > _now():
        raise WorkflowExecutionError("Workflow run is currently leased by another worker.")
    run.status = "running"
    if not run.context:
        run.context = {"trigger": deepcopy(run.trigger_payload or {})}
    run.lease_owner = worker_id
    run.lease_expires_at = _now() + timedelta(minutes=15)
    run.started_at = run.started_at or _now()
    run.attempts += 1
    db.session.commit()

    version = db.session.get(V2WorkflowVersion, run.workflow_version_id)
    if version is None:
        _finish_run(run_id, "failed", "Workflow version is unavailable.")
        raise WorkflowExecutionError("Workflow version is unavailable.")

    definition = version.definition or {}
    steps = definition.get("steps") or []
    try:
        for spec in sorted(steps, key=lambda item: item.get("position", 0)):
            db.session.refresh(workflow)
            if workflow.status != "active":
                run.status = "cancelled"
                run.finished_at = _now()
                run.lease_owner = None
                run.lease_expires_at = None
                db.session.commit()
                return db.session.get(V2WorkflowRun, run_id)
            key = spec["key"]
            step = db.session.execute(
                select(V2WorkflowStep).where(
                    V2WorkflowStep.run_id == run_id,
                    V2WorkflowStep.step_key == key,
                ).with_for_update()
            ).scalar_one_or_none()
            if step and step.status in ("succeeded", "skipped"):
                continue
            if step and step.status == "failed" and step.step_type in EXTERNAL_ACTION_STEP_TYPES:
                run.status = "failed"
                run.lease_owner = None
                run.lease_expires_at = None
                run.finished_at = run.finished_at or _now()
                db.session.commit()
                return db.session.get(V2WorkflowRun, run_id)
            if step and step.status == "running" and step.step_type in EXTERNAL_ACTION_STEP_TYPES:
                step.status = "failed"
                if step.step_type == "publish_social":
                    step.last_error = "Previous worker stopped during social publication; provider outcome is unknown. Reconcile before retrying."
                    run.last_error_code = "PUBLISH_OUTCOME_UNKNOWN"
                else:
                    step.last_error = "Previous worker stopped during an external generation action; provider billing or output may have completed. Automatic replay is blocked to prevent duplicate charges."
                    run.last_error_code = "ACTION_OUTCOME_UNKNOWN"
                run.status = "failed"
                run.last_error_message = step.last_error
                run.finished_at = _now()
                run.lease_owner = None
                run.lease_expires_at = None
                db.session.commit()
                return db.session.get(V2WorkflowRun, run_id)
            if step and step.status == "waiting":
                if step.available_at and _as_utc(step.available_at) > _now():
                    run.status = "waiting"
                    run.lease_owner = None
                    run.lease_expires_at = None
                    db.session.commit()
                    return db.session.get(V2WorkflowRun, run_id)
                step.status = "succeeded"
                step.finished_at = _now()
                run.context = {**(run.context or {}), key: {"delay_completed": True}}
                db.session.commit()
                continue
            if step is None:
                step = V2WorkflowStep(
                    run_id=run_id,
                    step_key=key,
                    step_type=spec["type"],
                    position=int(spec.get("position", 0)),
                    status="pending",
                    input_payload=deepcopy(spec.get("config") or {}),
                    idempotency_key=f"workflow-step:{run_id}:{key}",
                )
                db.session.add(step)
                db.session.flush()

            attempt_number = (
                db.session.query(V2WorkflowStepAttempt)
                .filter_by(step_id=step.id)
                .count() + 1
            )
            attempt = V2WorkflowStepAttempt(
                step_id=step.id,
                attempt_number=attempt_number,
                status="running",
                input_snapshot=deepcopy(step.input_payload or {}),
                started_at=_now(),
            )
            step.status = "running"
            step.started_at = step.started_at or _now()
            db.session.add(attempt)
            db.session.commit()

            config = deepcopy(spec.get("config") or {})
            context = deepcopy(run.context or {})
            try:
                kind = spec["type"]
                guard = config.get("when")
                if guard is not None and not _evaluate_condition(guard, context):
                    output = {"skipped": True, "reason": "condition_not_met"}
                    step.output_payload = deepcopy(output)
                    step.status = "skipped"
                    step.finished_at = _now()
                    attempt.status = "skipped"
                    attempt.output_snapshot = deepcopy(output)
                    attempt.finished_at = _now()
                    run.context = {**(run.context or {}), key: deepcopy(output)}
                    db.session.commit()
                    continue
                if kind == "condition":
                    output = {"matched": _evaluate_condition(config, context)}
                elif kind == "delay":
                    seconds = int(config.get("seconds", 0))
                    if seconds < 0 or seconds > 2592000:
                        raise WorkflowExecutionError("Delay must be between 0 and 30 days.")
                    output = {"delay_seconds": seconds, "scheduled_at": (_now() + timedelta(seconds=seconds)).isoformat()}
                    if seconds:
                        step.status = "waiting"
                        step.available_at = _now() + timedelta(seconds=seconds)
                        step.output_payload = deepcopy(output)
                        attempt.status = "succeeded"
                        attempt.output_snapshot = deepcopy(output)
                        attempt.finished_at = _now()
                        run.status = "waiting"
                        run.lease_owner = None
                        run.lease_expires_at = None
                        db.session.add(V2JobOutbox(
                            tenant_id=run.tenant_id,
                            topic="workflow.resume",
                            payload={"run_id": run.id},
                            dedupe_key=f"workflow.resume:{run.id}:{key}:{attempt_number}",
                            status="pending",
                            available_at=step.available_at,
                        ))
                        db.session.commit()
                        return db.session.get(V2WorkflowRun, run_id)
                else:
                    handler = handlers.get(kind)
                    if handler is None:
                        raise WorkflowExecutionError(f"No approved handler configured for step type: {kind}.")
                    output = handler(run.tenant_id, config, context, step.idempotency_key)
                if output is None:
                    output = {}
                if not isinstance(output, dict):
                    raise WorkflowExecutionError("Workflow action handlers must return an object.")
                step.output_payload = deepcopy(output)
                step.status = "succeeded"
                step.finished_at = _now()
                attempt.status = "succeeded"
                attempt.output_snapshot = deepcopy(output)
                attempt.finished_at = _now()
                run.context = {**(run.context or {}), key: deepcopy(output)}
                db.session.commit()
            except Exception as exc:
                step.status = "failed"
                step.last_error = str(exc)[:4000]
                attempt.status = "failed"
                attempt.error_message = str(exc)[:4000]
                attempt.finished_at = _now()
                run.status = "failed"
                run.lease_owner = None
                run.lease_expires_at = None
                run.last_error_code = "STEP_FAILED"
                run.last_error_message = str(exc)[:4000]
                run.finished_at = _now()
                db.session.commit()
                if step.step_type in EXTERNAL_ACTION_STEP_TYPES:
                    return db.session.get(V2WorkflowRun, run_id)
                raise

        _finish_run(run_id, "succeeded", None)
    except Exception:
        raise
    return db.session.get(V2WorkflowRun, run_id)


def _finish_run(run_id, status, error):
    run = db.session.execute(
        select(V2WorkflowRun).where(V2WorkflowRun.id == run_id).with_for_update()
    ).scalar_one_or_none()
    if run is None:
        return
    run.status = status
    run.lease_owner = None
    run.lease_expires_at = None
    run.finished_at = _now()
    run.last_error_message = error
    if status == "succeeded":
        try:
            from marketing_engines.automation import enqueue_next_recurring_workflow_run
            enqueue_next_recurring_workflow_run(run)
        except Exception as exc:
            run.status = "failed"
            run.last_error_code = "SCHEDULE_ENQUEUE_FAILED"
            run.last_error_message = f"Workflow succeeded but the next recurring run could not be scheduled: {str(exc)[:1000]}"
    db.session.commit()
