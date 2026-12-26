"""Durable Web Push delivery worker with retries and per-device audit records."""
import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_

from models import (
    db,
    NotificationPreference,
    PushDeliveryAttempt,
    PushDeliveryOutbox,
    PushSubscription,
)

logger = logging.getLogger(__name__)

PUSH_BATCH_SIZE = 25
PUSH_LOCK_TIMEOUT_SECONDS = 300
PUSH_MAX_BACKOFF_SECONDS = 3600


def _notification_category(notification):
    text = " ".join([
        str(notification.title or ""),
        str(notification.message or ""),
        str(notification.type or ""),
    ]).lower()
    if any(word in text for word in ("password", "login", "sign in", "security", "suspicious", "verification")):
        return "account_security"
    if any(word in text for word in ("youtube", "video studio", "channel")):
        return "youtube_studio"
    if any(word in text for word in ("newsletter", "campaign email")):
        return "newsletter_studio"
    if any(word in text for word in ("linkedin", "facebook", "instagram", "social post", "social media")):
        return "social_media"
    if any(word in text for word in ("payment", "billing", "credit", "subscription", "invoice")):
        return "billing_credits"
    if any(word in text for word in ("announcement", "afrigen update", "product update", "maintenance")):
        return "afrigen_announcements"
    if any(word in text for word in ("generation", "generated", "image", "movie", "drama", "render")):
        return "ai_generation"
    return "ai_generation"


def _preference_allows(notification, preference):
    category = _notification_category(notification)
    if category == "account_security":
        return True
    return preference is None or bool(getattr(preference, category, True))


def _vapid_config():
    public_key = (os.environ.get("VAPID_PUBLIC_KEY") or "").strip()
    private_key = (os.environ.get("VAPID_PRIVATE_KEY") or "").replace("\\n", "\n").strip()
    subject = (os.environ.get("VAPID_SUBJECT") or "mailto:support@afrigen.com.ng").strip()
    return public_key, private_key, subject


def _send_to_device(device, notification, vapid_private_key, vapid_subject):
    from pywebpush import WebPushException, webpush

    payload = {
        "title": notification.title or "Afrigen",
        "body": notification.message or "",
        "url": notification.link or "/notifications",
        "tag": "afrigen-notification-" + str(notification.id),
    }
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".pem") as key_file:
        os.chmod(key_file.name, 0o600)
        key_file.write(vapid_private_key)
        key_file.flush()
        try:
            response = webpush(
                subscription_info={
                    "endpoint": device.endpoint,
                    "keys": {"p256dh": device.p256dh, "auth": device.auth},
                },
                data=json.dumps(payload),
                vapid_private_key=key_file.name,
                vapid_claims={"sub": vapid_subject},
                ttl=3600,
            )
            return True, getattr(response, "status_code", 201), None, False
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            return False, status, "provider_http_error", status in (404, 410)
        except Exception:
            logger.exception("Unexpected Web Push error for subscription %s", device.id)
            return False, None, "provider_error", False


def _finish_outbox(outbox_id, *, status, error=None, retry_at=None):
    outbox = db.session.get(PushDeliveryOutbox, outbox_id)
    if outbox is None:
        return
    now = datetime.now(timezone.utc)
    outbox.status = status
    outbox.last_error = error
    outbox.locked_at = None
    outbox.updated_at = now
    if status in ("sent", "skipped", "failed"):
        outbox.completed_at = now
    if retry_at is not None:
        outbox.available_at = retry_at
    db.session.commit()


def _process_one(outbox_id):
    outbox = db.session.get(PushDeliveryOutbox, outbox_id)
    if outbox is None or outbox.status != "sending":
        return
    notification = outbox.notification
    if notification is None:
        _finish_outbox(outbox_id, status="failed", error="notification_missing")
        return

    preference = NotificationPreference.query.filter_by(user_id=outbox.user_id).first()
    if not _preference_allows(notification, preference):
        _finish_outbox(outbox_id, status="skipped", error="user_preference_disabled")
        return

    devices = PushSubscription.query.filter_by(user_id=outbox.user_id).all()
    if not devices:
        _finish_outbox(outbox_id, status="skipped", error="no_registered_devices")
        return

    public_key, private_key, subject = _vapid_config()
    if not public_key or not private_key:
        _finish_outbox(outbox_id, status="failed", error="vapid_not_configured")
        return

    accepted = 0
    failures = 0
    for device in devices:
        ok, http_status, error_code, expired = _send_to_device(device, notification, private_key, subject)
        db.session.add(PushDeliveryAttempt(
            outbox_id=outbox.id,
            subscription_id=device.id,
            outcome="accepted" if ok else ("expired" if expired else "failed"),
            http_status=http_status,
            error_code=error_code,
        ))
        if ok:
            accepted += 1
        else:
            failures += 1
            if expired:
                db.session.delete(device)

    if accepted:
        # Provider acceptance means queued by the push service, not proof that
        # the phone displayed or the user read the notification.
        _finish_outbox(outbox_id, status="sent", error=None)
        return

    attempts = outbox.attempts
    if attempts >= outbox.max_attempts:
        _finish_outbox(outbox_id, status="failed", error="provider_delivery_failed")
        return
    delay = min(30 * (2 ** max(attempts - 1, 0)), PUSH_MAX_BACKOFF_SECONDS)
    _finish_outbox(
        outbox_id,
        status="queued",
        error="provider_delivery_failed",
        retry_at=datetime.now(timezone.utc) + timedelta(seconds=delay),
    )


def process_push_delivery_batch(limit=PUSH_BATCH_SIZE):
    """Claim a bounded batch safely across competing scheduler instances."""
    now = datetime.now(timezone.utc)
    stale_before = now - timedelta(seconds=PUSH_LOCK_TIMEOUT_SECONDS)
    query = PushDeliveryOutbox.query.filter(
        or_(
            (PushDeliveryOutbox.status == "queued") & (PushDeliveryOutbox.available_at <= now),
            (PushDeliveryOutbox.status == "sending") & (PushDeliveryOutbox.locked_at < stale_before),
        )
    ).order_by(PushDeliveryOutbox.available_at, PushDeliveryOutbox.id)

    claimed = []
    for item in query.with_for_update(skip_locked=True).limit(max(1, min(int(limit), 100))).all():
        item.status = "sending"
        item.locked_at = now
        item.attempts += 1
        item.updated_at = now
        claimed.append(item.id)
    db.session.commit()

    processed = 0
    for outbox_id in claimed:
        try:
            _process_one(outbox_id)
            processed += 1
        except Exception:
            db.session.rollback()
            logger.exception("Push outbox job %s failed unexpectedly", outbox_id)
            try:
                item = db.session.get(PushDeliveryOutbox, outbox_id)
                if item is not None:
                    if item.attempts >= item.max_attempts:
                        _finish_outbox(outbox_id, status="failed", error="worker_exception")
                    else:
                        delay = min(30 * (2 ** max(item.attempts - 1, 0)), PUSH_MAX_BACKOFF_SECONDS)
                        _finish_outbox(
                            outbox_id,
                            status="queued",
                            error="worker_exception",
                            retry_at=datetime.now(timezone.utc) + timedelta(seconds=delay),
                        )
            except Exception:
                db.session.rollback()
                logger.exception("Could not reschedule push outbox job %s", outbox_id)
    return processed
