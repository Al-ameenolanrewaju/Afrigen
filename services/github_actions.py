"""Dispatch the Script Studio GitHub Actions queue worker after enqueueing a job."""
import logging
import os

import requests

logger = logging.getLogger(__name__)

GITHUB_API_URL = "https://api.github.com/repos/Al-ameenolanrewaju/Afrigen/actions/workflows/afrigen-video-queue.yml/dispatches"


def dispatch_script_studio_queue() -> bool:
    """Ask GitHub Actions to process queued Script Studio work immediately.

    The scheduled workflow remains the recovery mechanism if dispatch credentials
    are missing or GitHub is temporarily unavailable. Enqueueing must never be
    rolled back because this best-effort notification failed.
    """
    token = (os.getenv("AFRIGEN_GITHUB_TOKEN") or "").strip()
    if not token:
        logger.warning(
            "Script Studio job remains queued: AFRIGEN_GITHUB_TOKEN is not configured"
        )
        return False

    try:
        response = requests.post(
            GITHUB_API_URL,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": "main"},
            timeout=10,
        )
        if response.status_code == 204:
            logger.info("Dispatched GitHub Actions Script Studio queue worker")
            return True
        logger.warning(
            "GitHub Actions Script Studio dispatch failed: HTTP %s",
            response.status_code,
        )
    except requests.RequestException:
        logger.exception("Could not dispatch GitHub Actions Script Studio worker")
    return False
