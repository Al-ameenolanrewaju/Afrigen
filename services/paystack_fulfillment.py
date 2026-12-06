"""Idempotent fulfilment for verified Paystack subscription payments."""

from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from models import CreditLedger, Payment, User, db


def apply_verified_paystack_payment(transaction):
    """Apply a successful NGN Paystack charge once, using its metadata identity.

    The caller must supply either a signed Paystack webhook payload or data
    returned by Paystack's transaction verification endpoint.
    """
    if not isinstance(transaction, dict):
        return {"ok": False, "outcome": "invalid_payload"}

    reference = str(transaction.get("reference") or "").strip()
    metadata = transaction.get("metadata") or {}
    customer = transaction.get("customer") or {}
    email = str(customer.get("email") or "").strip().lower()
    user_id = metadata.get("user_id")
    amount = transaction.get("amount")

    if (
        not reference
        or not user_id
        or not email
        or transaction.get("status") != "success"
        or str(transaction.get("currency") or "").upper() != "NGN"
    ):
        return {"ok": False, "outcome": "invalid_or_unverified_charge"}

    try:
        amount = int(amount)
        user_id = int(user_id)
    except (TypeError, ValueError):
        return {"ok": False, "outcome": "invalid_payment_identity"}

    from services.pricing import get_subscription_payment_details
    payment_details = get_subscription_payment_details(amount)
    if payment_details is None:
        return {"ok": False, "outcome": "unknown_amount"}

    # The unique reference is the idempotency boundary. The row lock protects
    # the user's balance while this transaction is being fulfilled.
    if Payment.query.filter_by(reference=reference).first():
        return {"ok": True, "outcome": "duplicate_payment"}

    user = db.session.query(User).filter_by(id=user_id).with_for_update().first()
    if not user:
        return {"ok": False, "outcome": "user_not_found"}
    if (user.email or "").strip().lower() != email:
        return {"ok": False, "outcome": "customer_email_mismatch"}

    new_plan, credit_grant, is_annual = payment_details
    now = datetime.now(timezone.utc)
    interval = "annual" if is_annual else "monthly"

    db.session.add(Payment(
        user_id=user.id,
        reference=reference,
        amount=amount,
        plan=interval,
        tier=new_plan,
        billing_interval=interval,
        verified_at=now,
        status="success",
        created_at=now,
    ))
    user.plan = new_plan
    user.credits = (user.credits or 0) + credit_grant
    db.session.add(CreditLedger(
        user_id=user.id,
        delta=credit_grant,
        reason=f"Paystack {new_plan} {interval} grant ({reference})",
        created_at=now,
    ))

    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        # Another callback/webhook may have won the unique-reference race.
        if Payment.query.filter_by(reference=reference).first():
            return {"ok": True, "outcome": "duplicate_payment"}
        raise

    return {
        "ok": True,
        "outcome": "payment_applied",
        "user_id": user.id,
        "plan": new_plan,
        "billing_interval": interval,
        "credits_granted": credit_grant,
        "reference": reference,
    }
