"""Scheduled retention policy for customer-facing in-app notifications."""
from datetime import datetime, timedelta

from models import db, Notification


def purge_expired_notifications(now=None):
    """Delete notification rows older than 30 days and return the deleted count."""
    cutoff = (now or datetime.utcnow()) - timedelta(days=30)
    deleted = Notification.query.filter(Notification.created_at < cutoff).delete(synchronize_session=False)
    db.session.commit()
    return int(deleted or 0)
