"""Dispatch existing Afrigen Notification rows to opted-in browser devices.

The SQLAlchemy hooks run only for newly inserted Notification rows, after their
transaction commits. Existing notifications are never replayed or duplicated.
"""
import json
import logging
import os
import tempfile

from sqlalchemy import event
from sqlalchemy.orm import Session

from models import Notification, PushSubscription

logger = logging.getLogger(__name__)
_PENDING_KEY = "afrigen_pending_web_push"


def _collect_new_notifications(session, flush_context):
    pending = session.info.setdefault(_PENDING_KEY, [])
    for item in list(session.new):
        if isinstance(item, Notification):
            pending.append({
                "id": item.id,
                "user_id": item.user_id,
                "title": item.title,
                "body": item.message,
                "url": item.link or "/notifications",
            })


def _send_notification(session, payload):
    public_key = (os.environ.get("VAPID_PUBLIC_KEY") or "").strip()
    private_key = (os.environ.get("VAPID_PRIVATE_KEY") or "").replace("\\n", "\n").strip()
    if not public_key or not private_key:
        return
    try:
        from pywebpush import WebPushException, webpush
    except ImportError:
        logger.warning("Web Push dependency is unavailable; skipping phone notification delivery.")
        return

    devices = session.query(PushSubscription).filter_by(user_id=payload["user_id"]).all()
    expired_ids = []
    for device in devices:
        info = {
            "endpoint": device.endpoint,
            "keys": {"p256dh": device.p256dh, "auth": device.auth},
        }
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".pem") as key_file:
                os.chmod(key_file.name, 0o600)
                key_file.write(private_key)
                key_file.flush()
                webpush(
                subscription_info=info,
                data=json.dumps({
                    "title": payload["title"],
                    "body": payload["body"],
                    "url": payload["url"],
                    "tag": "afrigen-notification-" + str(payload["id"]),
                }),
                    vapid_private_key=key_file.name,
                vapid_claims={"sub": os.environ.get("VAPID_SUBJECT", "mailto:support@afrigen.com.ng")},
                    ttl=3600,
                )
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                expired_ids.append(device.id)
            else:
                logger.warning("Web Push delivery failed for subscription %s (HTTP %s).", device.id, status)
        except Exception:
            logger.exception("Unexpected Web Push delivery failure for subscription %s.", device.id)

    for device_id in expired_ids:
        stale = session.get(PushSubscription, device_id)
        if stale is not None:
            session.delete(stale)


def _dispatch_after_commit(session):
    pending = session.info.pop(_PENDING_KEY, [])
    if not pending:
        return
    try:
        # after_commit runs outside an active transaction; use an independent
        # short-lived session for subscription reads and stale-endpoint cleanup.
        with Session(bind=session.get_bind()) as push_session:
            for payload in pending:
                _send_notification(push_session, payload)
            if push_session.deleted:
                push_session.commit()
    except Exception:
        logger.exception("Could not dispatch committed Afrigen push notifications.")


def _clear_after_rollback(session):
    session.info.pop(_PENDING_KEY, None)


def register_push_notification_hooks():
    """Install once-per-process hooks for new notification rows."""
    if not event.contains(Session, "after_flush", _collect_new_notifications):
        event.listen(Session, "after_flush", _collect_new_notifications)
    if not event.contains(Session, "after_commit", _dispatch_after_commit):
        event.listen(Session, "after_commit", _dispatch_after_commit)
    if not event.contains(Session, "after_rollback", _clear_after_rollback):
        event.listen(Session, "after_rollback", _clear_after_rollback)
