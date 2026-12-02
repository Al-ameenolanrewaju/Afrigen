"""Dedicated Afrigen Script Studio background worker.

Run with: python worker.py
"""
import logging
import os
import signal
import time

# Do not start the web app's APScheduler jobs inside this worker process.
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_INSTRUCTIONAL_VIDEO_QUEUE"] = "false"

from app import app
from services.instructional_video import run_pending_instructional_video_jobs

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("afrigen.video_worker")
running = True


def _stop_worker(signum, _frame):
    global running
    logger.info("Received signal %s; finishing current queue pass before exit", signum)
    running = False


signal.signal(signal.SIGTERM, _stop_worker)
signal.signal(signal.SIGINT, _stop_worker)

poll_seconds = max(3, int(os.environ.get("VIDEO_WORKER_POLL_SECONDS", "5")))
logger.info("Afrigen video worker started; poll interval=%ss", poll_seconds)

while running:
    worked = False
    try:
        with app.app_context():
            worked = run_pending_instructional_video_jobs()
    except Exception:
        logger.exception("Unhandled video worker loop error")
    if not worked and running:
        time.sleep(poll_seconds)

logger.info("Afrigen video worker stopped cleanly")
