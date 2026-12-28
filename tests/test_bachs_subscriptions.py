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
