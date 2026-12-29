import pytest

from app import app
from models import db, PricingConfig
from services.pricing import (
    DEFAULT_USD_SUBSCRIPTION_PRICING,
    get_usd_subscription_pricing,
)


def setup_function():
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_usd_subscription_prices_use_approved_defaults():
    with app.app_context():
        assert get_usd_subscription_pricing() == DEFAULT_USD_SUBSCRIPTION_PRICING


def test_usd_subscription_prices_are_editable_in_pricing_config():
    with app.app_context():
        db.session.add(PricingConfig(key="creator_monthly_usd", value=12.5))
        db.session.commit()
        prices = get_usd_subscription_pricing()
        assert prices["creator_monthly_usd"] == 12.5
        assert prices["studio_monthly_usd"] == 15.0


def test_bachs_webhook_rejects_missing_signature_secret(monkeypatch):
    monkeypatch.delenv("BACHS_WEBHOOK_SECRET", raising=False)
    client = app.test_client()
    response = client.post(
        "/payment/bachs/webhook",
        data=b'{"id":"evt_test","type":"invoice.paid","data":{}}',
        content_type="application/json",
    )
    assert response.status_code == 401


def _make_user():
    from models import User

    user = User(
        username="bachs-test-user",
        email="bachs-test@example.com",
        password="test-password",
        plan="free",
        credits=10,
    )
    db.session.add(user)
    db.session.commit()
    return user


def _signed_webhook(client, payload, secret="test-webhook-secret"):
    import hashlib
    import hmac
    import json
    import time

    raw = json.dumps(payload, separators=(",", ":")).encode()
    timestamp = int(time.time())
    digest = hmac.new(
        secret.encode(),
        str(timestamp).encode() + b"." + raw,
        hashlib.sha256,
    ).hexdigest()
    return client.post(
        "/payment/bachs/webhook",
        data=raw,
        content_type="application/json",
        headers={"X-Bachs-Signature-V2": f"t={timestamp},v1={digest}"},
    )


def test_bachs_paid_invoice_grants_credits_once_in_sqlite(monkeypatch):
    from models import User, BachsSubscription, CreditLedger

    monkeypatch.setenv("BACHS_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setenv("BACHS_API_URL", "https://sandbox-api.bachs.io")
    with app.app_context():
        user = _make_user()
        subscription = BachsSubscription(
            user_id=user.id,
            environment="sandbox",
            subscription_id="sub_sqlite_test",
            plan="creator",
            interval="monthly",
            status="active",
        )
        db.session.add(subscription)
        db.session.commit()
        user_id = user.id

    client = app.test_client()
    payload = {
        "id": "evt_sqlite_invoice_paid",
        "type": "invoice.paid",
        "data": {
            "subscription_id": "sub_sqlite_test",
            "customer": {"customer_id": "cus_sqlite_test"},
        },
    }
    first = _signed_webhook(client, payload)
    second = _signed_webhook(client, payload)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.get_json().get("received") is True

    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.plan == "creator"
        assert user.credits == 110
        assert CreditLedger.query.filter_by(user_id=user_id).count() == 1


def test_bachs_paid_invoice_records_actual_usd_payment_once(monkeypatch):
    from models import User, BachsSubscription, BachsInvoicePayment, BachsCreditGrant

    monkeypatch.setenv("BACHS_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setenv("BACHS_API_URL", "https://sandbox-api.bachs.io")
    with app.app_context():
        user = _make_user()
        db.session.add(BachsSubscription(
            user_id=user.id, environment="sandbox", subscription_id="sub_invoice_ledger",
            customer_id="cus_invoice_ledger", plan="creator", interval="monthly", status="active",
        ))
        db.session.commit()
        user_id = user.id

    client = app.test_client()
    payload = {
        "id": "evt_invoice_ledger_1",
        "type": "invoice.paid",
        "data": {
            "invoice_id": "inv_invoice_ledger_1",
            "subscription_id": "sub_invoice_ledger",
            "customer": {"customer_id": "cus_invoice_ledger"},
            "amount_paid": "10.00",
            "currency": "USD",
            "charge": {"id": "ch_invoice_ledger_1"},
            "paid_at": "2026-12-28T12:30:00Z",
        },
    }
    assert _signed_webhook(client, payload).status_code == 200
    # A distinct webhook event for the same invoice must not create a second payment
    # or a second credit grant.
    replay = dict(payload)
    replay["id"] = "evt_invoice_ledger_replay"
    assert _signed_webhook(client, replay).status_code == 200

    with app.app_context():
        rows = BachsInvoicePayment.query.filter_by(
            environment="sandbox", invoice_id="inv_invoice_ledger_1"
        ).all()
        assert len(rows) == 1
        assert rows[0].user_id == user_id
        assert rows[0].payment_id == "ch_invoice_ledger_1"
        assert rows[0].currency == "USD"
        assert str(rows[0].amount) == "10.00"
        assert rows[0].status == "paid"
        assert BachsCreditGrant.query.filter_by(
            subscription_id="sub_invoice_ledger", grant_key="invoice:inv_invoice_ledger_1"
        ).count() == 1


def test_bachs_checkout_uses_server_price_and_sandbox_api(monkeypatch):
    from models import User, BachsProductCache

    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", False)

    class FakeResponse:
        def __init__(self, body):
            self.body = body
            self.status_code = 201
            self.ok = True

        def raise_for_status(self):
            return None

        def json(self):
            return self.body

    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        if url.endswith("/v1/products"):
            return FakeResponse({"id": "prod_sqlite_test"})
        if url.endswith("/v1/checkout-sessions"):
            return FakeResponse({"checkout_url": "https://checkout.bachs.io/session-test"})
        raise AssertionError(f"Unexpected Bachs URL: {url}")

    monkeypatch.setattr("routes.main.http_requests.post", fake_post)
    monkeypatch.setenv("BACHS_SECRET_KEY", "sk_sandbox_test")
    monkeypatch.setenv("BACHS_API_URL", "https://sandbox-api.bachs.io")
    with app.app_context():
        user = _make_user()
        user_id = user.id

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    response = client.post("/payment/bachs/checkout/creator/monthly")
    assert response.status_code == 200
    assert "https://checkout.bachs.io/session-test" in response.get_data(as_text=True)
    assert calls[0][0] == "https://sandbox-api.bachs.io/v1/products"
    assert calls[0][1]["json"]["price"] == {"currency": "USD", "amount": "10.00"}
    assert calls[1][0] == "https://sandbox-api.bachs.io/v1/checkout-sessions"
    with app.app_context():
        import hashlib
        credential_fingerprint = hashlib.sha256(
            "Bearer sk_sandbox_test".encode("utf-8")
        ).hexdigest()[:16]
        assert BachsProductCache.query.filter_by(
            cache_key=f"bachs_sandbox_{credential_fingerprint}_product_creator_monthly_usd"
        ).count() == 1



def test_annual_invoice_grants_one_month_and_schedules_next_grant(monkeypatch):
    from datetime import datetime, timezone
    from models import User, BachsSubscription, CreditLedger
    monkeypatch.setenv("BACHS_WEBHOOK_SECRET", "test-webhook-secret")
    monkeypatch.setenv("BACHS_API_URL", "https://sandbox-api.bachs.io")
    with app.app_context():
        user = _make_user()
        sub = BachsSubscription(
            user_id=user.id, environment="sandbox", subscription_id="sub_annual_test",
            plan="studio", interval="annual", status="active",
        )
        db.session.add(sub)
        db.session.commit()
        user_id = user.id
    response = _signed_webhook(app.test_client(), {
        "id": "evt_annual_invoice", "type": "invoice.paid",
        "data": {"id": "inv_annual_1", "subscription_id": "sub_annual_test"},
    })
    assert response.status_code == 200
    with app.app_context():
        user = db.session.get(User, user_id)
        sub = BachsSubscription.query.filter_by(subscription_id="sub_annual_test").one()
        assert user.credits == 310
        assert sub.next_credit_grant_at is not None
        assert sub.next_credit_grant_at.replace(tzinfo=timezone.utc) > datetime.now(timezone.utc)
        assert CreditLedger.query.filter_by(user_id=user_id).count() == 1


def test_annual_monthly_grant_job_is_idempotent_and_stops_at_period_end():
    from datetime import datetime, timezone, timedelta
    from models import User, BachsSubscription, CreditLedger
    from routes.main import grant_due_bachs_annual_credits
    with app.app_context():
        user = _make_user()
        now = datetime.now(timezone.utc)
        sub = BachsSubscription(
            user_id=user.id, environment="sandbox", subscription_id="sub_annual_cycle",
            plan="creator", interval="annual", status="active",
            next_credit_grant_at=now - timedelta(days=2),
            current_period_end=now + timedelta(days=180),
        )
        db.session.add(sub)
        db.session.commit()
        user_id = user.id
        assert grant_due_bachs_annual_credits(now=now) == 1
        assert grant_due_bachs_annual_credits(now=now) == 0
        user = db.session.get(User, user_id)
        sub = BachsSubscription.query.filter_by(subscription_id="sub_annual_cycle").one()
        assert user.credits == 110
        assert sub.next_credit_grant_at.replace(tzinfo=timezone.utc) > now
        assert CreditLedger.query.filter_by(user_id=user_id).count() == 1
