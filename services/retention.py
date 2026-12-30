"""Behaviour-triggered subscriber retention nudges and outcome measurement.

One intervention is sent per subscriber and signal type. Delivery respects the
account's email/marketing and in-app announcement preferences. Database
uniqueness makes scheduler retries and multi-worker execution idempotent.
"""
from datetime import datetime, timedelta, timezone
import logging
from urllib.parse import quote

from sqlalchemy import func

from models import (
    db, User, Payment, BachsInvoicePayment, Generation, Notification,
    NotificationPreference, PushDeliveryOutbox, RetentionIntervention,
)

logger = logging.getLogger(__name__)
BASE_URL = "https://afrigen.com.ng"


def _utc(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _payment_events():
    events = {}
    for user_id, created_at in db.session.query(Payment.user_id, Payment.created_at).all():
        stamp = _utc(created_at)
        if stamp:
            events.setdefault(user_id, []).append(stamp)
    rows = BachsInvoicePayment.query.filter_by(
        environment="live", currency="USD", status="paid"
    ).all()
    for row in rows:
        stamp = _utc(row.paid_at or row.created_at)
        if stamp:
            events.setdefault(row.user_id, []).append(stamp)
    return {uid: sorted(stamps) for uid, stamps in events.items()}


def _message_for(signal, username):
    name = (username or "there").strip()
    if signal == "never-generated":
        return (
            "Your Afrigen workspace is ready",
            f"Hi {name}, your subscription is active, but you have not completed a generation yet. "
            "Open your workspace, choose a creative tool and turn one idea into your first result.",
            "Start your first generation",
        )
    if signal == "inactive":
        return (
            "Your next creative idea is waiting",
            f"Hi {name}, it has been a little while since your last completed generation on Afrigen. "
            "Pick up where you left off and create something new in your workspace.",
            "Return to your workspace",
        )
    return (
        "Make more of your Afrigen credits",
        f"Hi {name}, you still have credits available and have only completed a small number of generations. "
        "Try another idea or explore a different creative workflow in your workspace.",
        "Use your remaining credits",
    )


def run_retention_interventions(now=None):
    """Identify disengaged paid subscribers and enqueue one email/in-app nudge."""
    now = _utc(now or datetime.now(timezone.utc))
    payments = _payment_events()
    if not payments:
        return {"eligible": 0, "created": 0, "email_sent": 0, "in_app_created": 0}

    user_ids = list(payments)
    generations = Generation.query.filter(
        Generation.user_id.in_(user_ids), Generation.status == "completed"
    ).order_by(Generation.created_at.asc()).all()
    by_user = {}
    for generation in generations:
        by_user.setdefault(generation.user_id, []).append(generation)

    created = email_sent = in_app_created = eligible = 0
    users = User.query.filter(User.id.in_(user_ids), User.is_banned.is_(False)).all()
    for user in users:
        paid_at = payments[user.id][0]
        completed = [
            gen for gen in by_user.get(user.id, [])
            if _utc(gen.created_at) and _utc(gen.created_at) >= paid_at
        ]
        last = max((_utc(gen.created_at) for gen in completed), default=None)
        signal = None
        if not completed and paid_at <= now - timedelta(days=3):
            signal = "never-generated"
        elif last and last <= now - timedelta(days=14):
            signal = "inactive"
        elif len(completed) <= 1 and (user.credits or 0) > 0 and paid_at <= now - timedelta(days=7):
            signal = "low-usage"
        if not signal:
            continue
        eligible += 1
        existing = RetentionIntervention.query.filter_by(
            user_id=user.id, signal_key=signal
        ).first()
        if existing:
            continue

        prefs = NotificationPreference.query.filter_by(user_id=user.id).first()
        in_app_allowed = not prefs or bool(prefs.afrigen_announcements)
        email_allowed = bool(user.email_notifications) and bool(user.marketing_emails)
        title, body, cta = _message_for(signal, user.username)
        link = f"{BASE_URL}/dashboard"
        intervention = RetentionIntervention(
            user_id=user.id,
            signal_key=signal,
            baseline_generations=len(completed),
            baseline_payments=len(payments[user.id]),
            email_status="pending" if email_allowed else "skipped",
            in_app_status="pending" if in_app_allowed else "skipped",
            created_at=now,
        )
        db.session.add(intervention)
        db.session.flush()

        if in_app_allowed:
            notification = Notification(
                user_id=user.id, title=title, message=body,
                link="/dashboard", type="info", created_at=now,
            )
            db.session.add(notification)
            db.session.flush()
            db.session.add(PushDeliveryOutbox(
                notification_id=notification.id, user_id=user.id,
                status="queued", available_at=now,
            ))
            intervention.in_app_status = "queued"
            in_app_created += 1

        if email_allowed:
            try:
                from services.email import send_newsletter_email
                safe_link = link
                html_body = (
                    f"<p>{body}</p><p><a href=\"{safe_link}\">{cta}</a></p>"
                    "<p>You can manage email preferences in your Afrigen account settings.</p>"
                )
                ok, error = send_newsletter_email(
                    user.email, title, html_body,
                    unsubscribe_url=f"{BASE_URL}/settings/notifications",
                    preheader=cta,
                )
                intervention.email_status = "sent" if ok else "failed"
                intervention.email_error = (str(error)[:300] if error else None)
                if ok:
                    email_sent += 1
            except Exception as exc:
                intervention.email_status = "failed"
                intervention.email_error = type(exc).__name__
                logger.warning("Retention email failed for user id %s: %s", user.id, type(exc).__name__)
        created += 1

    db.session.commit()
    if created:
        try:
            from services.alerts import notify_admin_alert
            notify_admin_alert(
                "Subscriber retention alert",
                f"{created} paid subscriber(s) showed disengagement signals. "
                f"{in_app_created} in-app nudges queued; {email_sent} re-engagement emails sent. "
                "Review the Retention & Growth dashboard for subscriber-level signals."
            )
        except Exception as exc:
            logger.warning("Could not send retention admin alert: %s", type(exc).__name__)
    return {
        "eligible": eligible, "created": created,
        "email_sent": email_sent, "in_app_created": in_app_created,
    }


def measure_retention_interventions(now=None):
    """Capture 30-day post-intervention generation and payment outcomes."""
    now = _utc(now or datetime.now(timezone.utc))
    pending = RetentionIntervention.query.filter(
        RetentionIntervention.measured_at.is_(None),
        RetentionIntervention.created_at <= now - timedelta(days=30),
    ).all()
    measured = 0
    for intervention in pending:
        gen_count = Generation.query.filter(
            Generation.user_id == intervention.user_id,
            Generation.status == "completed",
            Generation.created_at > intervention.created_at,
        ).count()
        pay_count = Payment.query.filter(
            Payment.user_id == intervention.user_id,
            Payment.created_at > intervention.created_at,
        ).count()
        bachs_count = BachsInvoicePayment.query.filter(
            BachsInvoicePayment.user_id == intervention.user_id,
            BachsInvoicePayment.environment == "live",
            BachsInvoicePayment.currency == "USD",
            BachsInvoicePayment.status == "paid",
            BachsInvoicePayment.created_at > intervention.created_at,
        ).count()
        intervention.followup_generations = gen_count
        intervention.followup_payments = pay_count + bachs_count
        intervention.measured_at = now
        measured += 1
    if measured:
        db.session.commit()
    return measured


def retention_intervention_metrics():
    total = RetentionIntervention.query.count()
    measured = RetentionIntervention.query.filter(
        RetentionIntervention.measured_at.isnot(None)
    ).all()
    return {
        "interventions_sent": total,
        "measured_interventions": len(measured),
        "generation_returners": sum(1 for row in measured if (row.followup_generations or 0) > 0),
        "repeat_payers_after_intervention": sum(1 for row in measured if (row.followup_payments or 0) > 0),
        "followup_generations": sum(row.followup_generations or 0 for row in measured),
        "followup_payments": sum(row.followup_payments or 0 for row in measured),
    }
