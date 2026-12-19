"""Public interface for durable Telegram admin notifications."""
from services.admin_telegram_outbox import notify_admin_event

__all__ = ["notify_admin_event"]
