from datetime import datetime, timezone
from unittest.mock import patch

from app import app
from models import (
    db,
    Notification,
    PushDeliveryOutbox,
    PushSubscription,
    User,
)
from services.push_delivery import process_push_delivery_batch


def setup_function():
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.create_all()


def _user():
    user = User(username="push_owner", email="push-owner@example.test", password="pw")
    db.session.add(user)
    db.session.commit()
    return user


def test_new_notification_is_queued_in_same_transaction():
    with app.app_context():
        user = _user()
        notification = Notification(
            user_id=user.id,
            title="Your video is ready",
            message="Your video has finished rendering.",
            type="success",
            link="/notifications",
        )
        db.session.add(notification)
        db.session.commit()

        queued = PushDeliveryOutbox.query.filter_by(notification_id=notification.id).one()
        assert queued.user_id == user.id
        assert queued.status == "queued"
        assert queued.attempts == 0


def test_notification_rollback_does_not_leave_delivery_job():
    with app.app_context():
        user = _user()
        notification = Notification(
            user_id=user.id,
            title="Temporary event",
            message="This transaction will roll back.",
            type="info",
        )
        db.session.add(notification)
        db.session.flush()
        db.session.rollback()

        assert Notification.query.filter_by(title="Temporary event").count() == 0
        assert PushDeliveryOutbox.query.count() == 0


def test_worker_marks_job_skipped_when_user_has_no_registered_devices():
    with app.app_context():
        user = _user()
        notification = Notification(
            user_id=user.id,
            title="Your image is ready",
            message="The image is ready.",
            type="success",
        )
        db.session.add(notification)
        db.session.commit()
        outbox = PushDeliveryOutbox.query.filter_by(notification_id=notification.id).one()
        outbox_id = outbox.id

        processed = process_push_delivery_batch()

        assert processed == 1
        refreshed = db.session.get(PushDeliveryOutbox, outbox_id)
        assert refreshed.status == "skipped"
        assert refreshed.last_error == "no_registered_devices"
        assert refreshed.completed_at is not None


def test_worker_retries_failed_provider_delivery_with_backoff(monkeypatch):
    with app.app_context():
        user = _user()
        notification = Notification(
            user_id=user.id,
            title="Your image is ready",
            message="The image is ready.",
            type="success",
        )
        db.session.add(notification)
        db.session.flush()
        db.session.add(PushSubscription(
            user_id=user.id,
            endpoint="https://fcm.googleapis.com/fcm/send/test-token",
            p256dh="valid-public-key",
            auth="valid-auth-key",
        ))
        db.session.commit()
        outbox = PushDeliveryOutbox.query.filter_by(notification_id=notification.id).one()
        outbox_id = outbox.id
        monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public")
        monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-private")
        monkeypatch.setattr(
            "services.push_delivery._send_to_device",
            lambda *args: (False, 503, "provider_http_error", False),
        )

        assert process_push_delivery_batch() == 1
        refreshed = db.session.get(PushDeliveryOutbox, outbox_id)
        assert refreshed.status == "queued"
        assert refreshed.attempts == 1
        assert refreshed.available_at > datetime.now(timezone.utc)
        assert refreshed.last_error == "provider_delivery_failed"
