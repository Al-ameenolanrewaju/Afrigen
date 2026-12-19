from services import admin_telegram_notifications as alerts


def test_notify_admin_event_skips_when_not_configured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ADMIN_CHAT_ID", raising=False)
    assert alerts.notify_admin_event("TEST", "Test event") is False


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
    assert alerts.notify_admin_event("TEST", "Test event", {"Status": "OK"}) is True
    assert captured["committed"] is True
    assert captured["row"].category == "TEST"
    assert captured["row"].details == {"Status": "OK"}


def test_format_message_escapes_untrusted_values():
    from services.admin_telegram_outbox import _format_message

    class Row:
        category = "PAYMENT"
        title = "Payment <failed>"
        details = {"Reason": "<script>alert(1)</script>"}
        created_at = __import__("datetime").datetime(2026, 12, 19, 10, 0, 0)

    message = _format_message(Row())
    assert "Payment &lt;failed&gt;" in message
    assert "&lt;script&gt;" in message
    assert "<script>" not in message
