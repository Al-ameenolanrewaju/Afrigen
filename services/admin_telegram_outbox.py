"""Durable, transaction-aware Telegram admin notifications for Afrigen."""
import logging
import os
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import inspect as sa_inspect, or_, func
from sqlalchemy.orm import Session
from sqlalchemy import event as sqlalchemy_event

from models import db, CreditLedger, DramaUsageLedger, EduAIUsageLog, EduMediaGenerationJob, Generation, Notification, Payment, PaystackWebhookLog, ProviderLog, SocialPublishingJob, User

logger = logging.getLogger(__name__)
_MAX_ATTEMPTS = 8
_BATCH_SIZE = 25


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _admin_user_query(session):
    """Return only configured Afrigen administrators; never broadcast admin events to customers."""
    emails = {
        value.strip().lower()
        for value in os.environ.get(
            "ADMIN_EMAILS", "oadedamola07@gmail.com,adedamola07@gmail.com"
        ).split(",")
        if value.strip()
    }
    usernames = {
        value.strip().lower()
        for value in os.environ.get("ADMIN_USERNAMES", "").split(",")
        if value.strip()
    }
    ids = set()
    for value in os.environ.get("ADMIN_IDS", "").split(","):
        try:
            if value.strip():
                ids.add(int(value.strip()))
        except ValueError:
            logger.warning("Ignoring invalid ADMIN_IDS entry")
    clauses = []
    if emails:
        clauses.append(func.lower(User.email).in_(emails))
    if usernames:
        clauses.append(func.lower(User.username).in_(usernames))
    if ids:
        clauses.append(User.id.in_(ids))
    return session.query(User).filter(or_(*clauses)).all() if clauses else []


def _queue_row(category, title, details):
    from monitoring_models import AdminTelegramOutbox
    return AdminTelegramOutbox(
        category=str(category or "AFRIGEN")[:60],
        title=str(title or "Platform event")[:240],
        details=details if isinstance(details, dict) else {"Details": str(details or "")[:1800]},
        status="pending",
        attempts=0,
        next_attempt_at=_utcnow(),
    )


def _queue_event(session, category, title, details=None):
    """Build an outbox event and matching admin in-app notifications in one transaction."""
    safe_category = str(category or "AFRIGEN")[:60]
    safe_title = str(title or "Platform event")[:240]
    safe_details = details if isinstance(details, dict) else {"Details": str(details or "")[:1800]}
    outbox_row = _queue_row(safe_category, safe_title, safe_details)

    summary_parts = [
        "{}: {}".format(str(key)[:60], str(value)[:350])
        for key, value in safe_details.items()
        if value is not None and value != ""
    ]
    message = " · ".join(summary_parts)[:1800] or "A new platform event was recorded."
    normalized = safe_category.lower()
    notification_type = "warning" if any(
        word in normalized for word in ("error", "failed", "incident", "alert", "webhook")
    ) or "failed" in safe_title.lower() else "info"

    if hasattr(session, "query"):
        for admin in _admin_user_query(session):
            session.add(Notification(
                user_id=admin.id,
                title=safe_title[:200],
                message=message,
                link="/admin",
                type=notification_type,
            ))
    return outbox_row


def _capture_committed_business_events(session, _flush_context, _instances):
    """Persist alert intent in the same transaction as the financial/incident event."""
    from monitoring_models import MonitoringIncidentEvent

    for row in list(session.new):
        if isinstance(row, Payment):
            session.add(_queue_event(session, "MONEY RECEIVED", "Verified payment recorded", {
                "Payment ID": row.id,
                "User ID": row.user_id,
                "Amount NGN": round(float(row.amount or 0) / 100, 2),
                "Plan": row.plan,
                "Reference": row.reference,
            }))
        elif isinstance(row, CreditLedger):
            delta = int(row.delta or 0)
            session.add(_queue_event(session, 
                "CREDIT LEDGER",
                "Credits added" if delta > 0 else ("Credits deducted" if delta < 0 else "Credit ledger entry"),
                {"Ledger ID": row.id, "User ID": row.user_id, "Credit change": delta, "Reason": row.reason},
            ))
        elif isinstance(row, ProviderLog) and float(row.estimated_cost or 0) > 0:
            session.add(_queue_event(session, "AI PROVIDER COST", "Provider usage cost recorded (estimate)", {
                "Provider": row.provider_used,
                "Task": row.task_type,
                "Estimated cost USD": round(float(row.estimated_cost), 6),
                "Provider status": row.status,
            }))
        elif isinstance(row, Generation):
            if float(row.fal_cost_usd or 0) > 0:
                session.add(_queue_event(session, "AI PROVIDER COST", "FAL generation cost estimate recorded", {
                    "Generation ID": row.id,
                    "User ID": row.user_id,
                    "Media type": row.generation_type,
                    "Estimated cost USD": round(float(row.fal_cost_usd), 6),
                    "Generation status": row.status,
                }))
            if row.status in {"completed", "failed"}:
                session.add(_queue_event(session, "AI GENERATION", "Generation " + row.status, {
                    "Generation ID": row.id,
                    "User ID": row.user_id,
                    "Provider request ID": row.fal_request_id,
                    "Media type": row.generation_type,
                    "Credit cost": row.credit_cost,
                    "Refund applied": bool(row.refund_applied),
                    "Status": row.status,
                }))
        elif isinstance(row, EduMediaGenerationJob):
            if float(row.estimated_cost_usd or 0) > 0:
                session.add(_queue_event(session, "AI PROVIDER COST", "Educational Studio media cost estimate recorded", {
                    "Job ID": row.id,
                    "User ID": row.user_id,
                    "Provider": row.provider,
                    "Model": row.model_id,
                    "Media": row.media_category,
                    "Estimated cost USD": round(float(row.estimated_cost_usd), 6),
                    "Status": row.status,
                }))
            if row.status in {"completed", "failed"}:
                session.add(_queue_event(session, "EDUCATIONAL STUDIO", "Media generation " + row.status, {
                    "Job ID": row.id,
                    "User ID": row.user_id,
                    "Provider": row.provider,
                    "Media": row.media_category,
                    "Credit cost": row.credit_cost,
                    "Credit refunded": bool(row.credit_refunded),
                }))
        elif isinstance(row, EduAIUsageLog) and float(row.estimated_cost_usd or 0) > 0:
            session.add(_queue_event(session, "AI PROVIDER COST", "Educational Studio AI usage estimate recorded", {
                "User ID": row.user_id,
                "Provider": row.provider,
                "Model": row.model_id,
                "Task": row.task_type,
                "Estimated cost USD": round(float(row.estimated_cost_usd), 6),
                "Status": row.status,
            }))
        elif isinstance(row, DramaUsageLedger) and float(row.provider_cost_usd or 0) > 0:
            session.add(_queue_event(session, "AI PROVIDER COST", "Drama Studio provider cost recorded", {
                "User ID": row.user_id,
                "Episode ID": row.episode_id,
                "Usage type": row.usage_type,
                "Provider cost USD": round(float(row.provider_cost_usd), 6),
                "Credits charged": row.credits_charged,
                "Status": row.status,
            }))
        elif isinstance(row, PaystackWebhookLog) and row.outcome != "payment_applied":
            session.add(_queue_event(session, "PAYMENT WEBHOOK", "Paystack webhook outcome: " + str(row.outcome), {
                "Signature verified": bool(row.signature_verified),
                "Outcome": row.outcome,
            }))
        elif isinstance(row, SocialPublishingJob) and row.status in {"completed", "failed", "retrying"}:
            session.add(_queue_event(session, "SOCIAL PUBLISHING", "Social post " + row.status, {
                "Publishing job ID": row.id,
                "Post ID": row.post_id,
                "User ID": row.user_id,
                "Platform": row.platform,
                "Status": row.status,
                "Attempt": row.attempt_count,
                "Error": (row.error_details or "")[:700],
            }))
        elif isinstance(row, MonitoringIncidentEvent):
            if row.event_type in {"detected", "reopened", "severity_changed", "resolved", "status_changed"}:
                session.add(_queue_event(session, "INFRASTRUCTURE", "Monitoring incident: " + row.event_type.replace("_", " "), {
                    "Incident ID": row.incident_id,
                    "Event": row.event_type,
                    "Note": row.note,
                    "Details": str(row.details or {})[:900],
                }))

    # Jobs commonly receive their cost estimate or terminal status in a later commit.
    for row in list(session.dirty):
        if isinstance(row, Generation):
            history = sa_inspect(row).attrs.status.history
            if history.has_changes() and row.status in {"completed", "failed"}:
                session.add(_queue_event(session, "AI GENERATION", "Generation " + row.status, {
                    "Generation ID": row.id,
                    "User ID": row.user_id,
                    "Media type": row.generation_type,
                    "Credit cost": row.credit_cost,
                    "Refund applied": bool(row.refund_applied),
                    "Status": row.status,
                }))
        elif isinstance(row, SocialPublishingJob):
            if sa_inspect(row).attrs.status.history.has_changes() and row.status in {"completed", "failed", "retrying"}:
                session.add(_queue_event(session, "SOCIAL PUBLISHING", "Social post " + row.status, {
                    "Publishing job ID": row.id,
                    "Post ID": row.post_id,
                    "User ID": row.user_id,
                    "Platform": row.platform,
                    "Status": row.status,
                    "Attempt": row.attempt_count,
                    "Error": (row.error_details or "")[:700],
                }))
        elif isinstance(row, EduMediaGenerationJob):
            state_changed = sa_inspect(row).attrs.status.history.has_changes()
            cost_changed = sa_inspect(row).attrs.estimated_cost_usd.history.has_changes()
            if state_changed and row.status in {"completed", "failed"}:
                session.add(_queue_event(session, "EDUCATIONAL STUDIO", "Media generation " + row.status, {
                    "Job ID": row.id,
                    "User ID": row.user_id,
                    "Provider": row.provider,
                    "Media": row.media_category,
                    "Estimated cost USD": round(float(row.estimated_cost_usd or 0), 6),
                    "Credit cost": row.credit_cost,
                    "Credit refunded": bool(row.credit_refunded),
                }))
            elif cost_changed and float(row.estimated_cost_usd or 0) > 0:
                session.add(_queue_event(session, "AI PROVIDER COST", "Educational Studio media cost estimate updated", {
                    "Job ID": row.id,
                    "User ID": row.user_id,
                    "Provider": row.provider,
                    "Model": row.model_id,
                    "Estimated cost USD": round(float(row.estimated_cost_usd), 6),
                }))


def register_financial_event_capture():
    """Register once at process startup; rolled-back source events roll back alerts too."""
    if not sqlalchemy_event.contains(db.session.session_factory, "before_flush", _capture_committed_business_events):
        sqlalchemy_event.listen(db.session.session_factory, "before_flush", _capture_committed_business_events)


def notify_admin_event(category, title, details=None):
    """Persist a standalone admin event for Telegram and in-app delivery."""
    try:
        with Session(bind=db.engine) as session:
            session.add(_queue_event(session, category, title, details or {}))
            session.commit()
        return True
    except Exception as exc:
        logger.warning("Could not persist admin notification event (%s)", type(exc).__name__)
        return False


def _format_message(row):
    import html
    lines = [
        "🔔 <b>AFRIGEN · {}</b>".format(html.escape(row.category)),
        "",
        "<b>{}</b>".format(html.escape(row.title)),
    ]
    details = row.details if isinstance(row.details, dict) else {}
    for key, value in details.items():
        if value is None or value == "":
            continue
        label = html.escape(str(key).replace("_", " ").strip()[:60].title())
        safe_value = html.escape(str(value).strip()[:500])
        lines.append("• <b>{}:</b> {}".format(label, safe_value))
    stamp = row.created_at or _utcnow()
    lines.extend(["", "<i>{} UTC</i>".format(stamp.strftime("%Y-%m-%d %H:%M:%S"))])
    return "\n".join(lines)[:3900]


def process_pending_notifications():
    """Deliver a bounded batch; stale claims are recovered after worker restarts."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
    if not token or not chat_id:
        return {"sent": 0, "failed": 0, "skipped": "telegram_not_configured"}

    from monitoring_models import AdminTelegramOutbox
    AdminTelegramOutbox.__table__.create(bind=db.engine, checkfirst=True)
    sent = failed = 0
    for _ in range(_BATCH_SIZE):
        now = _utcnow()
        with Session(bind=db.engine) as session:
            row = (
                session.query(AdminTelegramOutbox)
                .filter(
                    or_(
                        (AdminTelegramOutbox.status == "pending") & (AdminTelegramOutbox.next_attempt_at <= now),
                        (AdminTelegramOutbox.status == "sending") & (AdminTelegramOutbox.locked_at <= now - timedelta(minutes=5)),
                    )
                )
                .order_by(AdminTelegramOutbox.id.asc())
                .with_for_update(skip_locked=True)
                .first()
            )
            if row is None:
                break
            row.status = "sending"
            row.locked_at = now
            row.attempts = int(row.attempts or 0) + 1
            row_id = row.id
            message = _format_message(row)
            session.commit()

        error_code = None
        try:
            response = requests.post(
                "https://api.telegram.org/bot{}/sendMessage".format(token),
                json={"chat_id": chat_id, "text": message, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok"):
                error_code = "telegram_rejected"
        except requests.Timeout:
            error_code = "telegram_timeout"
        except requests.RequestException:
            error_code = "telegram_http_error"
        except (ValueError, TypeError):
            error_code = "telegram_invalid_response"

        with Session(bind=db.engine) as session:
            current = session.get(AdminTelegramOutbox, row_id)
            if current is None:
                continue
            current.locked_at = None
            if error_code is None:
                current.status = "sent"
                current.delivered_at = _utcnow()
                current.last_error = None
                sent += 1
            else:
                current.last_error = error_code
                if current.attempts >= _MAX_ATTEMPTS:
                    current.status = "failed"
                    failed += 1
                    logger.error("Telegram outbox event %s exhausted retries (%s)", row_id, error_code)
                else:
                    current.status = "pending"
                    current.next_attempt_at = _utcnow() + timedelta(seconds=min(900, 2 ** current.attempts * 5))
            session.commit()
    return {"sent": sent, "failed": failed}
