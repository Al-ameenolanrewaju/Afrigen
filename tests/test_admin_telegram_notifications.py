from services import admin_telegram_notifications as alerts


def test_format_message_escapes_untrusted_values():
    message = alerts._format_message(
        "PAYMENT",
        "Payment <failed>",
        {"Customer": "user@example.com", "Reason": "<script>alert(1)</script>"},
    )
    assert "Payment &lt;failed&gt;" in message
    assert "&lt;script&gt;" in message
    assert "<script>" not in message


def test_notify_admin_event_skips_when_not_configured(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_ADMIN_CHAT_ID", raising=False)
    assert alerts.notify_admin_event("TEST", "Test event") is False


def test_notify_admin_event_dispatches_without_waiting_for_network(monkeypatch):
    captured = {}

    class FakeThread:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def start(self):
            captured["started"] = True

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_ADMIN_CHAT_ID", "12345")
    monkeypatch.setattr(alerts.threading, "Thread", FakeThread)

    assert alerts.notify_admin_event("TEST", "Test event", {"Status": "OK"}) is True
    assert captured["started"] is True
    assert captured["args"][0] == "test-token"
    assert captured["args"][1] == "12345"
    assert "Test event" in captured["args"][2]
