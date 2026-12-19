"""Best-effort, near-real-time Telegram alerts for Afrigen administrators.

Notifications are dispatched off the request thread so Telegram latency or outages
cannot delay or roll back customer-facing operations. Configure
TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_CHAT_ID on the Afrigen web service.
"""
import html
import logging
import os
import threading
from datetime import datetime, timezone

import requests

logger = logging.getLogger(__name__)

_MAX_MESSAGE = 3900


def _format_message(category, title, details=None):
    safe_category = html.escape(str(category or "AFRIGEN").strip()[:60])
    safe_title = html.escape(str(title or "Platform event").strip()[:240])
    lines = [
        f"🔔 <b>AFRIGEN · {safe_category}</b>",
        "",
        f"<b>{safe_title}</b>",
    ]
    if isinstance(details, dict):
        for key, value in details.items():
            if value is None or value == "":
                continue
            label = html.escape(str(key).replace("_", " ").strip()[:60].title())
            value_text = html.escape(str(value).strip()[:500])
            lines.append(f"• <b>{label}:</b> {value_text}")
    elif details:
        lines.extend(["", html.escape(str(details).strip()[:1800])])
    timestamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    lines.extend(["", f"<i>{html.escape(timestamp)}</i>"])
    return "\n".join(lines)[:_MAX_MESSAGE]


def _deliver(token, chat_id, message):
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": message,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            timeout=8,
        )
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            logger.warning("Afrigen Telegram alert rejected: %s", payload.get("description", "unknown Telegram API error"))
    except Exception as exc:
        # Never let an alert-delivery problem affect the underlying Afrigen event.
        logger.warning("Afrigen Telegram alert delivery failed: %s", type(exc).__name__)


def notify_admin_event(category, title, details=None):
    """Queue an immediate Telegram DM. Returns False when not configured."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
    if not token or not chat_id:
        logger.info("Afrigen Telegram alert skipped: bot token or admin chat ID is missing")
        return False

    message = _format_message(category, title, details)
    thread = threading.Thread(
        target=_deliver,
        args=(token, chat_id, message),
        name="afrigen-telegram-alert",
        daemon=True,
    )
    thread.start()
    return True
