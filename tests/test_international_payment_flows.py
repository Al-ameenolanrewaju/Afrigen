import hashlib
import hmac
import json
from unittest.mock import Mock, patch

from app import app
from models import CreditLedger, Payment, PricingConfig, User, db


USD_PRICES = {
    "creator_monthly_usd_cents": 999,
    "creator_annual_usd_cents": 9990,
    "studio_monthly_usd_cents": 1999,
    "studio_annual_usd_cents": 19990,
    "director_monthly_usd_cents": 4999,
    "director_annual_usd_cents": 49990,
}


def setup_function():
    with app.app_context():
        db.drop_all()
        db.create_all()


def _create_usd_enabled_user():
    user = User(
        username="payment-user",
        email="payment-user@example.com",
        password="hashed-password",
        plan="free",
        credits=10,
    )
    db.session.add(user)
    for key, value in USD_PRICES.items():
        db.session.add(PricingConfig(key=key, value=value))
    db.session.add(PricingConfig(key="paystack_usd_enabled", value=1))
    db.session.commit()
    return user


def _login(client, user_id):
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True


def _successful_charge(user_id, email, reference="usd-ref-001", currency="USD", metadata_currency="USD"):
    return {
        "status": True,
        "data": {
            "status": "success",
            "reference": reference,
            "amount": 999,
            "currency": currency,
            "customer": {"email": email},
            "metadata": {"user_id": str(user_id), "currency": metadata_currency, "plan": "creator"},
        },
    }


def test_usd_callback_applies_verified_payment_once_and_persists_currency():
    with app.app_context():
        user = _create_usd_enabled_user()
        user_id = user.id
        email = user.email

    client = app.test_client()
    _login(client, user_id)
    response = Mock()
    response.json.return_value = _successful_charge(user_id, email)

    with patch("routes.main.http_requests.get", return_value=response), patch(
        "services.email.send_pro_upgrade_email"
    ):
        first = client.get("/payment/callback?reference=usd-ref-001")
        second = client.get("/payment/callback?reference=usd-ref-001")

    assert first.status_code == 302
    assert second.status_code == 302
    with app.app_context():
        user = db.session.get(User, user_id)
        payment = Payment.query.filter_by(reference="usd-ref-001").one()
        assert user.credits == 110
        assert user.plan == "creator"
        assert payment.currency == "USD"
        assert payment.amount == 999
        assert CreditLedger.query.filter_by(user_id=user_id).count() == 1


def test_usd_callback_rejects_currency_metadata_mismatch():
    with app.app_context():
        user = _create_usd_enabled_user()
        user_id = user.id
        email = user.email

    client = app.test_client()
    _login(client, user_id)
    response = Mock()
    response.json.return_value = _successful_charge(
        user_id, email, reference="usd-ref-mismatch", currency="USD", metadata_currency="NGN"
    )

    with patch("routes.main.http_requests.get", return_value=response):
        result = client.get("/payment/callback?reference=usd-ref-mismatch")

    assert result.status_code == 302
    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.credits == 10
        assert Payment.query.filter_by(reference="usd-ref-mismatch").count() == 0


def test_usd_webhook_applies_signed_payment_and_is_idempotent():
    with app.app_context():
        user = _create_usd_enabled_user()
        user_id = user.id
        email = user.email

    payload = {
        "event": "charge.success",
        "data": {
            "status": "success",
            "reference": "usd-webhook-001",
            "amount": 999,
            "currency": "USD",
            "customer": {"email": email},
            "metadata": {"user_id": str(user_id), "currency": "USD"},
        },
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    secret = "test-paystack-secret"
    signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()

    with patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": secret}), patch(
        "services.webhook_tasks.enqueue_webhook_task", side_effect=lambda task: None
    ), patch("services.email.send_pro_upgrade_email"):
        client = app.test_client()
        first = client.post(
            "/payment/webhook",
            data=body,
            headers={"x-paystack-signature": signature, "Content-Type": "application/json"},
        )
        second = client.post(
            "/payment/webhook",
            data=body,
            headers={"x-paystack-signature": signature, "Content-Type": "application/json"},
        )

    assert first.status_code == 200
    assert second.status_code == 200
    with app.app_context():
        user = db.session.get(User, user_id)
        payment = Payment.query.filter_by(reference="usd-webhook-001").one()
        assert user.credits == 110
        assert payment.currency == "USD"
        assert CreditLedger.query.filter_by(user_id=user_id).count() == 1


def test_usd_webhook_rejects_metadata_currency_mismatch():
    with app.app_context():
        user = _create_usd_enabled_user()
        user_id = user.id
        email = user.email

    payload = {
        "event": "charge.success",
        "data": {
            "status": "success",
            "reference": "usd-webhook-mismatch",
            "amount": 999,
            "currency": "USD",
            "customer": {"email": email},
            "metadata": {"user_id": str(user_id), "currency": "NGN"},
        },
    }
    body = json.dumps(payload, separators=(",", ":")).encode()
    secret = "test-paystack-secret"
    signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()

    with patch.dict("os.environ", {"PAYSTACK_SECRET_KEY": secret}), patch(
        "services.webhook_tasks.enqueue_webhook_task", side_effect=lambda task: None
    ):
        response = app.test_client().post(
            "/payment/webhook",
            data=body,
            headers={"x-paystack-signature": signature, "Content-Type": "application/json"},
        )

    assert response.status_code == 200
    with app.app_context():
        user = db.session.get(User, user_id)
        assert user.credits == 10
        assert Payment.query.filter_by(reference="usd-webhook-mismatch").count() == 0
