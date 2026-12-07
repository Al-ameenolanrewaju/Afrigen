"""Run one Script Studio queue pass in an ephemeral CI worker.

This entrypoint is also used to wake the feature-branch video worker after
new queued Educational Studio jobs are saved.
"""
import os
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_INSTRUCTIONAL_VIDEO_QUEUE"] = "false"

import logging
from app import app
from services.instructional_video import run_pending_instructional_video_jobs

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
with app.app_context():
    did_work = run_pending_instructional_video_jobs()
    logging.getLogger("afrigen.video_ci").info("Queue pass finished; did_work=%s", did_work)
