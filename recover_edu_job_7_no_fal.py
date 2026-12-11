"""Run the no-FAL recovery for Obuma Viola's refunded Week 5 production job 7."""
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from app import app
from models import EduProductionJob, db
from services.instructional_video import recover_approved_edu_project_without_fal

logging.basicConfig(level=logging.INFO)
JOB_ID = 7
EXPECTED_USER_ID = 273
EXPECTED_PROJECT_ID = 3

with app.app_context():
    job = db.session.get(EduProductionJob, JOB_ID)
    if job is None:
        raise SystemExit(f"STOP: production job {JOB_ID} does not exist.")
    if int(job.user_id or 0) != EXPECTED_USER_ID or int(job.project_id or 0) != EXPECTED_PROJECT_ID:
        raise SystemExit("STOP: production job owner/project does not match the approved customer.")
    if job.status == "ready":
        raise SystemExit("STOP: job is already ready; refusing to render twice.")
    if job.status == "processing":
        updated_at = job.updated_at
        if updated_at and updated_at.tzinfo is None:
            updated_at = updated_at.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - updated_at if updated_at else timedelta(0)
        if age < timedelta(minutes=20):
            raise SystemExit(
                "STOP: job is actively processing; wait for the current recovery to finish."
            )
        if os.environ.get("EDU_ALLOW_STALE_JOB_RECOVERY") != "1":
            raise SystemExit(
                "STOP: job appears stale but recovery is opt-in. First stop any old recovery "
                "process, then set EDU_ALLOW_STALE_JOB_RECOVERY=1 to explicitly retry."
            )
    elif job.status not in ("failed", "pending_recovery", "queued"):
        raise SystemExit(f"STOP: unexpected job state {job.status!r}; no action taken.")
    if job.credit_refunded is not True:
        raise SystemExit("STOP: expected refunded state is not present; no action taken.")

    # Explicitly disable FAL generation. Existing stored scene clips are reused;
    # missing scenes use the zero-credit demonstration fallback.
    result = recover_approved_edu_project_without_fal(JOB_ID)
    db.session.refresh(job)
    print(json.dumps({
        "job_id": JOB_ID,
        "project_id": job.project_id,
        "status": job.status,
        "credit_refunded": job.credit_refunded,
        "result": result if isinstance(result, dict) else str(result),
    }, default=str))
    if job.status != "ready":
        raise SystemExit("Recovery did not reach ready state; inspect logs before retrying.")
