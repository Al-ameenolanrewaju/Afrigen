from datetime import datetime

from app import app
from models import CreditLedger, Notification, Payment, SocialPost, SocialPublishingJob, User, db
from monitoring_models import AdminTelegramOutbox
from services import admin_telegram_notifications as alerts
from services.admin_telegram_outbox import process_pending_notifications


def setup_function():
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_notify_admin_event_still_creates_in_app_alert_when_telegram_is_unconfigured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ADMIN_CHAT_ID", raising=False)
    with app.app_context():
        admin = User(
            username="notification_admin",
            email="oadedamola07@gmail.com",
            password="pw",
        )
        db.session.add(admin)
        db.session.commit()

        assert alerts.notify_admin_event("TEST", "Test event", {"Status": "Recorded"}) is True

        notification = Notification.query.filter_by(
            user_id=admin.id, title="Test event"
        ).one()
        assert notification.message == "Status: Recorded"
        assert notification.link == "/admin"
        assert AdminTelegramOutbox.query.filter_by(category="TEST").count() == 1


def test_notify_admin_event_persists_without_committing_caller_session(monkeypatch):
    captured = {}

    class FakeSession:
        def __init__(self, bind):
            captured["bind"] = bind
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def add(self, row):
            captured["row"] = row
        def commit(self):
            captured["committed"] = True

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_ADMIN_CHAT_ID", "12345")
    monkeypatch.setattr("services.admin_telegram_outbox.Session", FakeSession)
    with app.app_context():
        assert alerts.notify_admin_event("TEST", "Test event", {"Status": "OK"}) is True
    assert captured["committed"] is True
    assert captured["row"].category == "TEST"
    assert captured["row"].details == {"Status": "OK"}


def test_financial_events_are_queued_in_the_source_transaction():
    with app.app_context():
        user = User(
            username="outbox_financial_owner",
            email="outbox-financial-owner@example.test",
            password="pw",
            credits=25,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(CreditLedger(user_id=user.id, delta=-5, reason="Test generation"))
        db.session.add(Payment(user_id=user.id, reference="outbox-payment-001", amount=250000, plan="monthly"))
        db.session.commit()

        rows = AdminTelegramOutbox.query.order_by(AdminTelegramOutbox.id).all()
        assert any(row.category == "CREDIT LEDGER" and row.details.get("Credit change") == -5 for row in rows)
        assert any(row.category == "MONEY RECEIVED" and row.details.get("Amount NGN") == 2500.0 for row in rows)


def test_rolled_back_financial_events_do_not_create_alerts():
    with app.app_context():
        user = User(
            username="outbox_rollback_owner",
            email="outbox-rollback-owner@example.test",
            password="pw",
            credits=25,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(CreditLedger(user_id=user.id, delta=-5, reason="Rolled back generation"))
        db.session.rollback()

        assert AdminTelegramOutbox.query.count() == 0


def test_outbox_delivers_and_marks_event_sent(monkeypatch):
    class Response:
        def raise_for_status(self):
            return None
        def json(self):
            return {"ok": True}

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_ADMIN_CHAT_ID", "12345")
    monkeypatch.setattr("services.admin_telegram_outbox.requests.post", lambda *args, **kwargs: Response())
    with app.app_context():
        db.session.add(AdminTelegramOutbox(category="TEST", title="Delivery", details={}, status="pending"))
        db.session.commit()

        result = process_pending_notifications()

        row = AdminTelegramOutbox.query.one()
        assert result == {"sent": 1, "failed": 0}
        assert row.status == "sent"
        assert row.delivered_at is not None


def test_format_message_escapes_untrusted_values():
    from services.admin_telegram_outbox import _format_message

    class Row:
        category = "PAYMENT"
        title = "Payment <failed>"
        details = {"Reason": "<script>alert(1)</script>"}
        created_at = datetime(2026, 12, 19, 10, 0, 0)

    message = _format_message(Row())
    assert "Payment &lt;failed&gt;" in message
    assert "&lt;script&gt;" in message
    assert "<script>" not in message



def test_social_publishing_outcomes_are_queued():
    with app.app_context():
        user = User(
            username="outbox_social_owner",
            email="outbox-social-owner@example.test",
            password="pw",
            credits=25,
        )
        db.session.add(user)
        db.session.flush()
        post = SocialPost(
            user_id=user.id,
            platform="facebook",
            title="Test campaign",
            caption="Test caption",
            status="scheduled",
        )
        db.session.add(post)
        db.session.flush()
        job = SocialPublishingJob(
            user_id=user.id,
            post_id=post.id,
            platform="facebook",
            status="pending",
            scheduled_time=datetime.utcnow(),
            idempotency_key="outbox-social-test-001",
        )
        db.session.add(job)
        db.session.commit()

        job.status = "failed"
        job.attempt_count = 3
        job.error_details = "Provider rejected the post"
        db.session.commit()

        rows = AdminTelegramOutbox.query.filter_by(category="SOCIAL PUBLISHING").all()
        assert len(rows) == 1
        assert rows[0].details["Post ID"] == post.id
        assert rows[0].details["Platform"] == "facebook"
        assert rows[0].details["Status"] == "failed"
        assert rows[0].details["Attempt"] == 3
