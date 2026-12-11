"""Run the one-off, no-FAL recovery for approved Educational Studio job 1."""
import json
import logging
import sys

from app import app
from models import EduProductionJob, db
from services.instructional_video import recover_approved_edu_project_without_fal

logging.basicConfig(level=logging.INFO)
JOB_ID = 1
EXPECTED_USER_ID = 273

with app.app_context():
    job = db.session.get(EduProductionJob, JOB_ID)
    if job is None:
        raise SystemExit("STOP: production job 1 does not exist.")
    if int(job.user_id or 0) != EXPECTED_USER_ID:
        raise SystemExit("STOP: production job owner does not match the approved customer.")
    if job.status == "ready":
        raise SystemExit("STOP: job is already marked ready; refusing to render twice.")
    if job.status not in ("failed", "pending_recovery", "queued"):
        raise SystemExit(f"STOP: unexpected job state {job.status!r}; no action taken.")
    if job.credit_refunded is not True:
        raise SystemExit("STOP: expected refunded state is not present; no action taken.")

    result = recover_approved_edu_project_without_fal(JOB_ID)
    db.session.refresh(job)
    print(json.dumps({
        "job_id": JOB_ID,
        "status": job.status,
        "credit_refunded": job.credit_refunded,
        "result": result if isinstance(result, dict) else str(result),
    }, default=str))
    if job.status != "ready":
        raise SystemExit("Recovery did not reach ready state; inspect logs before retrying.")
