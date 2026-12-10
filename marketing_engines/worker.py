"""Entrypoint for a dedicated Afrigen marketing-v2 worker process.

Run as a separate Render background worker after the v2 schema is migrated.
This process does not start automatically inside the Flask web workers.
"""
import logging
import os
import signal
import time

from app import app
from models import db
from marketing_engines.dispatcher import build_dispatcher
from marketing_engines.outbox_worker import process_one
from marketing_engines.provider_adapters import existing_social_publishers
from marketing_engines.workflow_handlers import existing_workflow_handlers

logger = logging.getLogger("marketing_v2_worker")
_STOP = False


def _stop(*_args):
    global _STOP
    _STOP = True


def run_forever(*, poll_seconds=2, worker_id=None, workflow_handlers=None):
    global _STOP
    worker_id = worker_id or os.environ.get("MARKETING_V2_WORKER_ID") or f"marketing-v2-{os.getpid()}"
    dispatcher = build_dispatcher(
        campaign_publishers=existing_social_publishers(),
        workflow_handlers=workflow_handlers or existing_workflow_handlers(),
    )
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    logger.info("Marketing v2 worker started: %s", worker_id)

    while not _STOP:
        try:
            with app.app_context():
                worked = process_one(worker_id=worker_id, dispatcher=dispatcher, lease_seconds=900)
            if not worked:
                time.sleep(max(1, min(int(poll_seconds), 30)))
        except Exception:
            logger.exception("Marketing v2 job failed; outbox retry policy will handle it.")
            time.sleep(max(1, min(int(poll_seconds), 30)))

    logger.info("Marketing v2 worker stopped: %s", worker_id)


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    run_forever()
