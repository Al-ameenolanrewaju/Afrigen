"""Drain queued Script Studio jobs in an ephemeral GitHub Actions worker."""
import os
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_INSTRUCTIONAL_VIDEO_QUEUE"] = "false"

import logging
from app import app
from services.instructional_video import run_pending_instructional_video_jobs

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("afrigen.video_ci")

with app.app_context():
    processed = 0
    while run_pending_instructional_video_jobs():
        processed += 1
        logger.info("Completed Script Studio queue item; processed=%s", processed)
    logger.info("Queue drain finished; processed=%s", processed)
