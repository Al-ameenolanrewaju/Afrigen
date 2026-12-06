import pytest

from app import app
from models import CreditLedger, Payment, User, db
from services.paystack_fulfillment import apply_verified_paystack_payment


@pytest.fixture
def paystack_test_user():
    with app.app_context():
        db.create_all()
        user = User(
            username="paystack_recovery_test",
            email="paystack_recovery_test@afrigen.test",
            password="test-password",
            plan="free",
            credits=7,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id
        yield user_id
        Payment.query.filter_by(user_id=user_id).delete()
        CreditLedger.query.filter_by(user_id=user_id).delete()
        User.query.filter_by(id=user_id).delete()
        db.session.commit()


def _successful_charge(user_id, email, reference):
    return {
        "reference": reference,
        "status": "success",
        "currency": "NGN",
        "amount": 2_500_000,
        "customer": {"email": email},
        "metadata": {"user_id": user_id, "plan": "director"},
    }


def test_director_charge_is_fulfilled_once(paystack_test_user):
    with app.app_context():
        user = db.session.get(User, paystack_test_user)
        charge = _successful_charge(
            user.id, user.email, f"test-director-{user.id}"
        )

        first = apply_verified_paystack_payment(charge)
        db.session.expire_all()
        user = db.session.get(User, paystack_test_user)

        assert first["outcome"] == "payment_applied"
        assert user.plan == "director"
        assert user.credits == 1007
        payment = Payment.query.filter_by(reference=charge["reference"]).one()
        assert payment.tier == "director"
        assert payment.billing_interval == "monthly"
        assert payment.status == "success"
        assert CreditLedger.query.filter_by(
            user_id=user.id, reason=f"Paystack director monthly grant ({charge['reference']})"
        ).count() == 1

        second = apply_verified_paystack_payment(charge)
        db.session.expire_all()
        user = db.session.get(User, paystack_test_user)

        assert second["outcome"] == "duplicate_payment"
        assert user.credits == 1007
        assert Payment.query.filter_by(reference=charge["reference"]).count() == 1


def test_charge_with_customer_email_mismatch_is_rejected(paystack_test_user):
    with app.app_context():
        user = db.session.get(User, paystack_test_user)
        charge = _successful_charge(
            user.id, "someone-else@afrigen.test", f"test-mismatch-{user.id}"
        )

        result = apply_verified_paystack_payment(charge)
        db.session.expire_all()
        user = db.session.get(User, paystack_test_user)

        assert result["outcome"] == "customer_email_mismatch"
        assert user.plan == "free"
        assert user.credits == 7
        assert Payment.query.filter_by(reference=charge["reference"]).count() == 0


def test_charge_with_unknown_amount_is_rejected(paystack_test_user):
    with app.app_context():
        user = db.session.get(User, paystack_test_user)
        charge = _successful_charge(
            user.id, user.email, f"test-amount-{user.id}"
        )
        charge["amount"] = 12345

        result = apply_verified_paystack_payment(charge)

        assert result["outcome"] == "unknown_amount"
        assert Payment.query.filter_by(reference=charge["reference"]).count() == 0


@pytest.mark.parametrize(
    ("tier", "amount", "interval", "credits"),
    [
        ("creator", 1_000_000, "monthly", 100),
        ("creator", 10_000_000, "annual", 1200),
        ("studio", 1_500_000, "monthly", 300),
        ("studio", 15_000_000, "annual", 3600),
        ("director", 2_500_000, "monthly", 1000),
        ("director", 25_000_000, "annual", 12000),
    ],
)
def test_all_subscription_packages_are_fulfilled(
    paystack_test_user, tier, amount, interval, credits
):
    with app.app_context():
        user = db.session.get(User, paystack_test_user)
        reference = f"test-{tier}-{interval}-{user.id}"
        charge = _successful_charge(user.id, user.email, reference)
        charge["amount"] = amount

        result = apply_verified_paystack_payment(charge)
        db.session.expire_all()
        user = db.session.get(User, paystack_test_user)
        payment = Payment.query.filter_by(reference=reference).one()

        assert result["outcome"] == "payment_applied"
        assert result["plan"] == tier
        assert result["billing_interval"] == interval
        assert result["credits_granted"] == credits
        assert user.plan == tier
        assert user.credits == 7 + credits
        assert payment.tier == tier
        assert payment.billing_interval == interval
        assert payment.status == "success"
        assert CreditLedger.query.filter_by(
            user_id=user.id, reason=f"Paystack {tier} {interval} grant ({reference})"
        ).count() == 1


@pytest.mark.parametrize(
    ("tier", "interval", "credits"),
    [
        ("creator", "monthly", 100),
        ("creator", "annual", 1200),
        ("studio", "monthly", 300),
        ("studio", "annual", 3600),
        ("director", "monthly", 1000),
        ("director", "annual", 12000),
    ],
)
def test_subscription_confirmation_email_covers_every_package(
    monkeypatch, tier, interval, credits
):
    from services import email as email_service

    sent = {}
    monkeypatch.setattr(
        email_service,
        "get_base_email_html",
        lambda content: content,
    )
    monkeypatch.setattr(
        email_service.resend.Emails,
        "send",
        lambda payload: sent.update(payload),
    )

    result = email_service.send_subscription_upgrade_email(
        "creator@afrigen.test",
        "Afrigen Test",
        tier,
        interval,
        credits,
        f"test-{tier}-{interval}",
    )

    assert result is True
    assert sent["to"] == "creator@afrigen.test"
    assert tier.title() in sent["subject"]
    assert tier.title() in sent["html"]
    assert interval.title() in sent["html"]
    assert str(credits) in sent["html"]
    assert f"test-{tier}-{interval}" in sent["html"]
