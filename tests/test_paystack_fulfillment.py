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
