"""Drain queued Script Studio jobs in an ephemeral CI worker."""
import logging
import os
import time

os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_INSTRUCTIONAL_VIDEO_QUEUE"] = "false"

from app import app
from services.instructional_video import run_pending_instructional_video_jobs

MAX_JOBS_PER_RUN = 10
MAX_RUNTIME_SECONDS = 240 * 60

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
worker_log = logging.getLogger("afrigen.video_ci")
started = time.monotonic()
processed = 0

with app.app_context():
    while processed < MAX_JOBS_PER_RUN and (time.monotonic() - started) < MAX_RUNTIME_SECONDS:
        did_work = run_pending_instructional_video_jobs()
        if not did_work:
            break
        processed += 1
        worker_log.info("Queue pass %s finished; checking for next queued job", processed)

worker_log.info("Worker run finished; processed=%s elapsed_seconds=%.1f", processed, time.monotonic() - started)
