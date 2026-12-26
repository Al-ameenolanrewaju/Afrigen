"""Capture only newly-created in-app notifications into the durable push outbox."""
import logging

from sqlalchemy import event
from sqlalchemy.orm import Session

from models import Notification, PushDeliveryOutbox

logger = logging.getLogger(__name__)


def _enqueue_new_notifications(session, flush_context, instances=None):
    # Add outbox rows in the same transaction as the in-app notification.
    # A rollback therefore removes both; existing historical rows are untouched.
    for notification in list(session.new):
        if not isinstance(notification, Notification):
            continue
        if not notification.user_id:
            continue
        session.add(PushDeliveryOutbox(
            notification=notification,
            user_id=notification.user_id,
            status="queued",
            attempts=0,
            max_attempts=8,
        ))


def register_push_notification_hooks():
    """Install a single before_flush hook for transactional, future-only enqueue."""
    if not event.contains(Session, "before_flush", _enqueue_new_notifications):
        event.listen(Session, "before_flush", _enqueue_new_notifications)
