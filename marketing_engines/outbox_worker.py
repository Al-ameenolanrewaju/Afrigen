"""Database-backed outbox worker primitives.

Workers claim jobs with row locks and expiring leases. The dispatcher must make
external side effects idempotent using the outbox/job identifier as its key.
"""
from datetime import datetime, timedelta, timezone
import random

from sqlalchemy import or_, select

from models import db
from marketing_engines.v2_models import V2JobOutbox


MAX_ATTEMPTS = 8
BASE_BACKOFF_SECONDS = 15
MAX_BACKOFF_SECONDS = 60 * 30


def utcnow():
    return datetime.now(timezone.utc)


def claim_next_job(*, worker_id, lease_seconds=90):
    """Claim one ready job; concurrent workers skip rows claimed by peers."""
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id is required")
    now = utcnow()
    statement = (
        select(V2JobOutbox)
        .where(
            V2JobOutbox.available_at <= now,
            V2JobOutbox.attempts < MAX_ATTEMPTS,
            or_(
                V2JobOutbox.status == "pending",
                (V2JobOutbox.status == "leased") & (V2JobOutbox.lease_expires_at < now),
            ),
        )
        .order_by(V2JobOutbox.available_at.asc(), V2JobOutbox.created_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    job = db.session.execute(statement).scalar_one_or_none()
    if job is None:
        return None
    job.status = "leased"
    job.lease_owner = worker_id.strip()[:120]
    job.lease_expires_at = now + timedelta(seconds=max(10, min(int(lease_seconds), 900)))
    job.attempts += 1
    db.session.commit()
    return job


def complete_job(*, job_id, worker_id):
    """Mark a job complete only when the caller still owns its lease."""
    job = db.session.execute(
        select(V2JobOutbox).where(
            V2JobOutbox.id == job_id,
            V2JobOutbox.status == "leased",
            V2JobOutbox.lease_owner == worker_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if job is None:
        return False
    job.status = "completed"
    job.lease_owner = None
    job.lease_expires_at = None
    job.last_error = None
    db.session.commit()
    return True


def fail_job(*, job_id, worker_id, error):
    """Release a failed lease and apply bounded exponential retry backoff."""
    job = db.session.execute(
        select(V2JobOutbox).where(
            V2JobOutbox.id == job_id,
            V2JobOutbox.status == "leased",
            V2JobOutbox.lease_owner == worker_id,
        ).with_for_update()
    ).scalar_one_or_none()
    if job is None:
        return False

    message = str(error or "Unknown job failure")
    job.last_error = message[:4000]
    job.lease_owner = None
    job.lease_expires_at = None
    if job.attempts >= MAX_ATTEMPTS:
        job.status = "dead"
    else:
        delay = min(BASE_BACKOFF_SECONDS * (2 ** max(0, job.attempts - 1)), MAX_BACKOFF_SECONDS)
        delay += random.randint(0, min(10, max(1, delay // 5)))
        job.status = "pending"
        job.available_at = utcnow() + timedelta(seconds=delay)
    db.session.commit()
    return True


def process_one(*, worker_id, dispatcher, lease_seconds=90):
    """Run one job. Returns False when idle, True when a job was attempted.

    dispatcher(topic, payload, idempotency_key, worker_id) must be idempotent and should
    raise only for retryable failures. Permanent failures should be classified
    and sent to a dead-letter state by the dispatcher policy in a later layer.
    """
    job = claim_next_job(worker_id=worker_id, lease_seconds=lease_seconds)
    if job is None:
        return False
    try:
        dispatcher(job.topic, job.payload or {}, job.dedupe_key, worker_id)
    except Exception as exc:
        fail_job(job_id=job.id, worker_id=worker_id, error=exc)
        raise
    if not complete_job(job_id=job.id, worker_id=worker_id):
        raise RuntimeError("Job lease was lost before completion.")
    return True
