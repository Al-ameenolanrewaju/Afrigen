"""Afrigen Newsletter Engine (Write -> Approve -> Daily 80/Day Batch Workflow).

Admin workflow:
1. Write: Admin composes newsletter subject & content manually (no AI auto-generation).
2. Approve: Admin sends a test preview if desired, then explicitly approves the issue.
3. Daily Batch Delivery (80 recipients/day): Delivers up to 80 undelivered opted-in
   recipients per day automatically via scheduler or manually via "Send Today's Batch",
   tracked per-recipient in NewsletterDelivery so no recipient is ever duplicated or skipped.
"""

import hashlib
import hmac
import html
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from email_validator import EmailNotValidError, validate_email

from models import (
    EmailOptOut,
    NewsletterDelivery,
    NewsletterIssue,
    Notification,
    Subscriber,
    User,
    db,
)
from services.email import BASE_URL, PLACEHOLDER_EMAIL_DOMAINS, send_newsletter_email

logger = logging.getLogger(__name__)

DAILY_BATCH_SIZE = 80
DAILY_BATCH_LIMIT = DAILY_BATCH_SIZE
APP_TZ = ZoneInfo(os.environ.get("APP_TIMEZONE", "Africa/Lagos"))
_EXTENDED_PLACEHOLDER_DOMAINS = set(PLACEHOLDER_EMAIL_DOMAINS) | {"example.test", "localhost", "invalid"}


def _today_local_str() -> str:
    return datetime.now(APP_TZ).strftime("%Y-%m-%d")


def _is_deliverable_email(email: Optional[str]) -> bool:
    clean = (email or "").strip().lower()
    if not clean or "@" not in clean:
        return False
    domain = clean.rsplit("@", 1)[1]
    if domain in _EXTENDED_PLACEHOLDER_DOMAINS or domain.endswith(".test") or domain.endswith(".invalid"):
        return False
    return True


def _secret_key() -> bytes:
    secret = None
    try:
        from flask import current_app
        if current_app:
            secret = current_app.config.get("SECRET_KEY")
    except Exception:
        pass
    if not secret:
        secret = os.environ.get("SECRET_KEY") or "afrigen-newsletter-secret"
    return str(secret).encode("utf-8")


def generate_unsubscribe_token(email: str) -> str:
    clean = (email or "").strip().lower().encode("utf-8")
    return hmac.new(_secret_key(), clean, hashlib.sha256).hexdigest()


def verify_unsubscribe_token(email: str, token: str) -> bool:
    if not email or not token:
        return False
    expected = generate_unsubscribe_token(email)
    return hmac.compare_digest(expected, str(token).strip())


def build_unsubscribe_url(email: str) -> str:
    clean = (email or "").strip().lower()
    token = generate_unsubscribe_token(clean)
    return f"{BASE_URL.rstrip('/')}/unsubscribe?email={quote(clean)}&token={token}"


def personalize_newsletter_text(template: str, recipient_name: str = "", escape_html: bool = False) -> str:
    """Resolve newsletter merge fields for one recipient, with a safe fallback."""
    raw_name = re.sub(r"\\s+", " ", (recipient_name or "").strip())[:120]
    full_name = raw_name or "there"
    first_name = raw_name.split(" ", 1)[0] if raw_name else "there"
    if escape_html:
        full_name = html.escape(full_name)
        first_name = html.escape(first_name)

    replacements = {
        "first_name": first_name,
        "name": full_name,
        "username": full_name,
    }
    result = template or ""
    for key, value in replacements.items():
        result = re.sub(
            r"{{\\s*" + re.escape(key) + r"\\s*}}",
            lambda _match, replacement=value: replacement,
            result,
            flags=re.IGNORECASE,
        )
    return result


def format_newsletter_body(raw_body: str) -> str:
    """Convert plain-text paragraphs cleanly into styled HTML unless already formatted as HTML."""
    text = (raw_body or "").strip()
    if not text:
        return ""
    if re.search(r"<(p|div|h[1-6]|table|ul|ol|blockquote|br)\b", text, flags=re.IGNORECASE):
        return text

    blocks = re.split(r"\r?\n\s*\r?\n", text)
    rendered = []
    for block in blocks:
        lines = [html.escape(line.strip()) for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        rendered.append(
            '<p style="color:#E2E8F0;font-size:15px;line-height:1.7;margin:0 0 16px 0;">'
            + "<br>".join(lines)
            + "</p>"
        )
    return "\n".join(rendered)


# ---------------------------------------------------------------------------
# Consent, Subscriber Sync & Audience Management
# ---------------------------------------------------------------------------

def upsert_subscriber_from_user(user: User) -> Optional[Subscriber]:
    """Ensure Subscriber table mirrors a user's newsletter/marketing consent."""
    if not user or not _is_deliverable_email(user.email):
        return None
    clean_email = user.email.strip().lower()
    opted_out = EmailOptOut.query.filter_by(email=clean_email).first() is not None
    wants_newsletter = bool(getattr(user, "marketing_emails", True)) and not opted_out

    sub = Subscriber.query.filter_by(email=clean_email).first()
    if sub:
        sub.name = (user.username or sub.name or "Creator")[:120]
        sub.newsletter = wants_newsletter
        sub.updated_at = datetime.now(timezone.utc)
    else:
        sub = Subscriber(
            name=(user.username or "Creator")[:120],
            email=clean_email,
            newsletter=wants_newsletter,
        )
        db.session.add(sub)
    return sub


def sync_user_email_preferences(user: User) -> None:
    """Propagate user settings toggles cleanly between Subscriber and EmailOptOut."""
    if not user or not user.email:
        return
    clean_email = user.email.strip().lower()
    if getattr(user, "marketing_emails", False):
        EmailOptOut.query.filter_by(email=clean_email).delete()
        upsert_subscriber_from_user(user)
    else:
        if not EmailOptOut.query.filter_by(email=clean_email).first():
            db.session.add(EmailOptOut(email=clean_email))
        sub = Subscriber.query.filter_by(email=clean_email).first()
        if sub:
            sub.newsletter = False
            sub.updated_at = datetime.now(timezone.utc)
    db.session.commit()


def sync_all_users_to_subscribers() -> int:
    """Sync all deliverable registered users into Subscriber while respecting EmailOptOut."""
    opted_out = {
        (row[0] or "").strip().lower()
        for row in db.session.query(EmailOptOut.email).all()
    }
    existing = {
        (s.email or "").strip().lower(): s
        for s in Subscriber.query.all()
    }
    created_or_updated = 0
    for user in User.query.all():
        if not _is_deliverable_email(user.email):
            continue
        clean_email = user.email.strip().lower()
        if user.plan == "banned":
            continue
        wants = clean_email not in opted_out
        if user.marketing_emails != wants:
            user.marketing_emails = wants
        sub = existing.get(clean_email)
        if not sub:
            db.session.add(
                Subscriber(
                    name=(user.username or "Creator")[:120],
                    email=clean_email,
                    newsletter=wants,
                )
            )
            created_or_updated += 1
        elif sub.newsletter != wants:
            sub.newsletter = wants
            sub.updated_at = datetime.now(timezone.utc)
            created_or_updated += 1
    db.session.commit()
    return created_or_updated


def subscribe_public_email(email: str, name: str = "") -> Tuple[bool, str]:
    """Subscribe a public visitor email to the Afrigen newsletter."""
    raw_email = (email or "").strip().lower()
    try:
        validated = validate_email(raw_email, check_deliverability=False)
        clean_email = validated.normalized.lower()
    except EmailNotValidError:
        return False, "Please enter a valid email address."

    if not _is_deliverable_email(clean_email):
        return False, "Please enter a real email address."

    display_name = re.sub(r"[<>\"']", "", (name or "").strip())[:120] or clean_email.split("@", 1)[0][:60]

    EmailOptOut.query.filter_by(email=clean_email).delete()

    sub = Subscriber.query.filter_by(email=clean_email).first()
    if sub:
        sub.newsletter = True
        if name and name.strip():
            sub.name = display_name
        sub.updated_at = datetime.now(timezone.utc)
    else:
        sub = Subscriber(name=display_name, email=clean_email, newsletter=True)
        db.session.add(sub)

    user = User.query.filter_by(email=clean_email).first()
    if user:
        user.marketing_emails = True

    db.session.commit()
    return True, "You are subscribed to the Afrigen Creator Dispatch!"


def process_unsubscribe(email: str) -> bool:
    """Unsubscribe an email address globally across EmailOptOut, Subscriber, and User."""
    clean_email = (email or "").strip().lower()
    if not clean_email:
        return False

    if not EmailOptOut.query.filter_by(email=clean_email).first():
        db.session.add(EmailOptOut(email=clean_email))

    sub = Subscriber.query.filter_by(email=clean_email).first()
    if sub:
        sub.newsletter = False
        sub.updated_at = datetime.now(timezone.utc)

    user = User.query.filter_by(email=clean_email).first()
    if user:
        user.marketing_emails = False

    db.session.commit()
    return True


def collect_recipients(limit: Optional[int] = None, offset: int = 0) -> List[Dict[str, str]]:
    """Return deduplicated users and subscribers, excluding EmailOptOut, banned, and invalid emails."""
    opted_out = {
        (row[0] or "").strip().lower()
        for row in db.session.query(EmailOptOut.email).all()
    }

    users_by_email = {}
    for user in User.query.order_by(User.id.asc()).all():
        clean = (user.email or "").strip().lower()
        if clean:
            users_by_email[clean] = user

    recipients_map: Dict[str, Dict[str, str]] = {}

    for clean, user in users_by_email.items():
        if not _is_deliverable_email(clean) or clean in opted_out:
            continue
        if user.plan == "banned":
            continue
        recipients_map[clean] = {
            "email": clean,
            "name": (user.username or "Creator")[:120],
        }

    for sub in Subscriber.query.order_by(Subscriber.id.asc()).all():
        clean = (sub.email or "").strip().lower()
        if not _is_deliverable_email(clean) or clean in opted_out:
            continue
        matching_user = users_by_email.get(clean)
        if matching_user and matching_user.plan == "banned":
            continue
        if clean not in recipients_map:
            recipients_map[clean] = {
                "email": clean,
                "name": (sub.name or "Creator")[:120],
            }

    ordered = sorted(recipients_map.values(), key=lambda r: r["email"])
    if offset:
        ordered = ordered[offset:]
    if limit is not None:
        ordered = ordered[:limit]
    return ordered


def get_audience_stats() -> Dict[str, int]:
    """Return audience health metrics for Newsletter Studio."""
    active_recipients = len(collect_recipients())
    subscribers_total = Subscriber.query.count()
    opted_in_subscribers = Subscriber.query.filter_by(newsletter=True).count()
    opt_outs = EmailOptOut.query.count()
    sent_issues = NewsletterIssue.query.filter(NewsletterIssue.status == "sent").count()
    return {
        "active_recipients": active_recipients,
        "subscribers_total": subscribers_total,
        "opted_in_subscribers": opted_in_subscribers,
        "opt_outs": opt_outs,
        "sent_issues": sent_issues,
    }


# ---------------------------------------------------------------------------
# Manual Write -> Approve -> Daily 80/Day Batch Delivery
# ---------------------------------------------------------------------------

def get_current_draft() -> Optional[NewsletterIssue]:
    return (
        NewsletterIssue.query.filter_by(status="draft", auto_generated=False)
        .order_by(NewsletterIssue.id.desc())
        .first()
    )


def get_active_campaign() -> Optional[NewsletterIssue]:
    """Return the currently approved, sending, or paused multi-day batch issue."""
    return (
        NewsletterIssue.query.filter(NewsletterIssue.status.in_(("approved", "sending", "paused")))
        .order_by(NewsletterIssue.id.desc())
        .first()
    )


def save_draft(
    subject: str,
    body: str,
    issue_id: Optional[int] = None,
) -> NewsletterIssue:
    """Create or update a manually authored draft."""
    clean_subject = (subject or "").strip()[:300]
    clean_body = (body or "").strip()
    issue = db.session.get(NewsletterIssue, issue_id) if issue_id else get_current_draft()
    if issue and issue.status in ("draft", "paused"):
        issue.subject = clean_subject
        issue.body = clean_body
        issue.auto_generated = False
    else:
        issue = NewsletterIssue(
            subject=clean_subject,
            body=clean_body,
            status="draft",
            auto_generated=False,
            daily_batch_size=DAILY_BATCH_SIZE,
        )
        db.session.add(issue)
    db.session.commit()
    return issue


def approve_issue(
    issue_id: Optional[int] = None,
    subject: Optional[str] = None,
    body: Optional[str] = None,
    daily_batch_size: int = DAILY_BATCH_SIZE,
) -> NewsletterIssue:
    """Approve an issue for daily batch delivery at 80 recipients/day."""
    issue = db.session.get(NewsletterIssue, issue_id) if issue_id else get_current_draft()
    if not issue:
        if not subject or not body:
            raise ValueError("Please write both a subject and body before approving.")
        issue = NewsletterIssue(
            subject=subject.strip()[:300],
            body=body.strip(),
            status="draft",
            auto_generated=False,
        )
        db.session.add(issue)
    else:
        if subject is not None and subject.strip():
            issue.subject = subject.strip()[:300]
        if body is not None and body.strip():
            issue.body = body.strip()

    if not issue.subject or not issue.body:
        raise ValueError("Both subject and newsletter body are required before approval.")

    db.session.flush()
    # Supersede any older approved or paused campaigns so only this issue runs at 9:00 AM
    other_active = NewsletterIssue.query.filter(
        NewsletterIssue.id != issue.id,
        NewsletterIssue.status.in_(("approved", "paused")),
    ).all()
    for old_issue in other_active:
        old_issue.status = "archived"

    issue.auto_generated = False
    issue.daily_batch_size = max(1, min(int(daily_batch_size or DAILY_BATCH_SIZE), DAILY_BATCH_SIZE))
    issue.status = "approved"
    if not issue.approved_at:
        issue.approved_at = datetime.now(timezone.utc)
    db.session.commit()
    return issue


def archive_issue(issue_id: int) -> Optional[NewsletterIssue]:
    issue = db.session.get(NewsletterIssue, issue_id)
    if not issue or issue.status not in ("approved", "paused", "draft"):
        return None
    issue.status = "archived"
    db.session.commit()
    return issue


def toggle_pause_issue(issue_id: int) -> Optional[NewsletterIssue]:
    issue = db.session.get(NewsletterIssue, issue_id)
    if not issue:
        return None
    if issue.status == "approved":
        issue.status = "paused"
    elif issue.status == "paused":
        issue.status = "approved"
    db.session.commit()
    return issue


def delete_draft(issue_id: int) -> bool:
    issue = db.session.get(NewsletterIssue, issue_id)
    if not issue or issue.status not in ("draft", "paused"):
        return False
    db.session.delete(issue)
    db.session.commit()
    return True


def get_issue_progress(issue: Optional[NewsletterIssue]) -> Dict:
    """Compute per-issue delivery progress, daily cap usage, and remaining queue."""
    if not issue:
        return {}
    daily_limit = int(issue.daily_batch_size or DAILY_BATCH_SIZE)
    today_str = _today_local_str()

    deliveries = NewsletterDelivery.query.filter_by(issue_id=issue.id).all()
    sent_emails = {d.email.lower() for d in deliveries if d.status == "sent"}
    failed_count = sum(1 for d in deliveries if d.status == "failed")
    sent_today = sum(1 for d in deliveries if d.status == "sent" and d.batch_date == today_str)

    all_recipients = collect_recipients()
    undelivered = [r for r in all_recipients if r["email"] not in sent_emails]
    total_audience = len(all_recipients)
    delivered_count = len(sent_emails)
    remaining_count = len(undelivered)
    remaining_today_allowance = max(0, daily_limit - sent_today)
    pct = round((delivered_count / total_audience) * 100) if total_audience else (100 if delivered_count else 0)

    return {
        "issue_id": issue.id,
        "daily_limit": daily_limit,
        "total_audience": total_audience,
        "delivered": delivered_count,
        "failed": failed_count,
        "remaining": remaining_count,
        "sent_today": sent_today,
        "remaining_today_allowance": remaining_today_allowance,
        "daily_cap_reached": remaining_today_allowance <= 0,
        "percent": min(100, pct),
    }


def get_next_batch_recipients(issue_id: int, limit: int = DAILY_BATCH_SIZE) -> List[Dict[str, str]]:
    """Return the next slice of opted-in recipients not yet sent this issue (or failed today)."""
    today_str = _today_local_str()
    already_handled = {
        d.email.lower()
        for d in NewsletterDelivery.query.filter_by(issue_id=issue_id).all()
        if d.status == "sent" or d.batch_date == today_str
    }
    pending = [r for r in collect_recipients() if r["email"] not in already_handled]
    return pending[:limit]


def send_test_newsletter(subject: str, body: str, test_email: str) -> Tuple[bool, Optional[str]]:
    clean_email = (test_email or "").strip().lower()
    if not _is_deliverable_email(clean_email):
        return False, "Please provide a valid test recipient email."
    personalized_body = personalize_newsletter_text(body, escape_html=True)
    formatted_html = format_newsletter_body(personalized_body)
    unsub_url = build_unsubscribe_url(clean_email)
    return send_newsletter_email(
        to_email=clean_email,
        subject=f"[TEST] {personalize_newsletter_text(subject)}",
        html_body=formatted_html,
        unsubscribe_url=unsub_url,
    )


def send_next_batch(
    issue_id: int,
    batch_limit: Optional[int] = None,
    admin_user_id: Optional[int] = None,
    notify: bool = True,
    pace_seconds: float = 0.05,
) -> Dict:
    """Deliver today's batch (capped at 80/day) for an approved NewsletterIssue."""
    issue = db.session.get(NewsletterIssue, issue_id)
    if not issue:
        return {"ok": False, "error": "Newsletter issue not found."}
    if issue.status not in ("approved", "sending"):
        return {"ok": False, "error": f"Issue #{issue_id} must be approved before sending (current status: {issue.status})."}

    daily_limit = int(issue.daily_batch_size or DAILY_BATCH_SIZE)
    today_str = _today_local_str()

    sent_today = NewsletterDelivery.query.filter_by(
        issue_id=issue.id, status="sent", batch_date=today_str
    ).count()
    remaining_today_allowance = max(0, daily_limit - sent_today)

    if remaining_today_allowance <= 0:
        return {
            "ok": False,
            "daily_cap_reached": True,
            "sent": 0,
            "failed": 0,
            "error": f"Daily batch limit ({daily_limit} recipients) already reached today. Next batch sends tomorrow.",
        }

    effective_limit = min(int(batch_limit or daily_limit), remaining_today_allowance)
    recipients = get_next_batch_recipients(issue.id, limit=effective_limit)
    now = datetime.now(timezone.utc)
    issue.send_attempted_at = now

    if not recipients:
        # Check if anyone remains overall
        sent_emails = {
            d.email.lower()
            for d in NewsletterDelivery.query.filter_by(issue_id=issue.id, status="sent").all()
        }
        remaining_overall = sum(1 for r in collect_recipients() if r["email"] not in sent_emails)
        if remaining_overall == 0:
            issue.status = "sent"
            issue.sent_at = now
            db.session.commit()
            return {"ok": True, "completed": True, "sent": 0, "failed": 0, "remaining": 0}
        return {"ok": False, "error": "No eligible pending recipients available for today's batch.", "sent": 0, "failed": 0}

    batch_sent = 0
    batch_failed = 0
    failures: List[str] = []

    for idx, rec in enumerate(recipients):
        recipient_name = rec.get("name") or ""
        personalized_subject = personalize_newsletter_text(issue.subject, recipient_name)
        personalized_body = personalize_newsletter_text(issue.body, recipient_name, escape_html=True)
        ok, err = send_newsletter_email(
            to_email=rec["email"],
            subject=personalized_subject,
            html_body=format_newsletter_body(personalized_body),
            unsubscribe_url=build_unsubscribe_url(rec["email"]),
        )
        existing_row = NewsletterDelivery.query.filter_by(issue_id=issue.id, email=rec["email"]).first()
        if existing_row:
            existing_row.status = "sent" if ok else "failed"
            existing_row.error = None if ok else (err or "Send failed")
            existing_row.batch_date = today_str
            existing_row.sent_at = datetime.now(timezone.utc)
        else:
            db.session.add(
                NewsletterDelivery(
                    issue_id=issue.id,
                    email=rec["email"],
                    status="sent" if ok else "failed",
                    error=None if ok else (err or "Send failed"),
                    batch_date=today_str,
                    sent_at=datetime.now(timezone.utc),
                )
            )

        if ok:
            batch_sent += 1
        else:
            batch_failed += 1
            failures.append(f"{rec['email']}: {err or 'Send failed'}")

        if pace_seconds > 0 and idx < len(recipients) - 1:
            time.sleep(pace_seconds)

    db.session.flush()

    all_deliveries = NewsletterDelivery.query.filter_by(issue_id=issue.id).all()
    total_sent = sum(1 for d in all_deliveries if d.status == "sent")
    total_failed = sum(1 for d in all_deliveries if d.status == "failed")
    sent_emails = {d.email.lower() for d in all_deliveries if d.status == "sent"}
    remaining_after = sum(1 for r in collect_recipients() if r["email"] not in sent_emails)

    issue.recipients_count = total_sent
    issue.failed_count = total_failed
    issue.attempted_count = len(all_deliveries)
    issue.last_batch_at = datetime.now(timezone.utc)
    if failures:
        issue.delivery_failures = json.dumps(failures[:25])

    completed = remaining_after == 0
    if completed:
        issue.status = "sent" if total_sent > 0 else "failed"
        if total_sent > 0:
            issue.sent_at = datetime.now(timezone.utc)
    else:
        issue.status = "approved"

    db.session.commit()

    if notify:
        _notify_admin_batch_result(
            admin_user_id=admin_user_id,
            issue=issue,
            batch_sent=batch_sent,
            batch_failed=batch_failed,
            remaining=remaining_after,
            completed=completed,
        )

    return {
        "ok": batch_sent > 0 or completed,
        "issue_id": issue.id,
        "status": issue.status,
        "sent": batch_sent,
        "failed": batch_failed,
        "total_sent": total_sent,
        "remaining": remaining_after,
        "completed": completed,
        "failures": failures[:10],
    }


def dispatch_next_batch_async(app_obj, issue_id: int, admin_user_id: Optional[int] = None) -> None:
    """Run today's 80-recipient batch in a background daemon thread."""
    issue = db.session.get(NewsletterIssue, issue_id)
    if not issue:
        return
    issue.status = "sending"
    issue.send_attempted_at = datetime.now(timezone.utc)
    db.session.commit()

    def _runner():
        with app_obj.app_context():
            try:
                send_next_batch(
                    issue_id=issue_id,
                    admin_user_id=admin_user_id,
                    notify=True,
                    pace_seconds=0.06,
                )
            except Exception as exc:
                logger.exception("Async newsletter batch crashed for issue %s", issue_id)
                try:
                    failed_issue = db.session.get(NewsletterIssue, issue_id)
                    if failed_issue and failed_issue.status == "sending":
                        failed_issue.status = "approved"
                        failed_issue.delivery_failures = json.dumps([str(exc)])
                        db.session.commit()
                except Exception:
                    db.session.rollback()

    thread = threading.Thread(target=_runner, daemon=True, name=f"newsletter-batch-{issue_id}")
    thread.start()


def run_daily_approved_newsletter_batch() -> Optional[Dict]:
    """Scheduled daily job: deliver up to 80 recipients for the active approved issue."""
    active = NewsletterIssue.query.filter_by(status="approved").order_by(NewsletterIssue.id.desc()).first()
    if not active:
        return None
    is_testing = False
    try:
        from flask import current_app
        is_testing = bool(current_app and current_app.config.get("TESTING"))
    except Exception:
        pass
    return send_next_batch(active.id, notify=True, pace_seconds=0 if is_testing else 0.06)


def _notify_admin_batch_result(
    admin_user_id: Optional[int],
    issue: NewsletterIssue,
    batch_sent: int,
    batch_failed: int,
    remaining: int,
    completed: bool,
) -> None:
    if not admin_user_id:
        admin_emails = [
            e.strip().lower()
            for e in os.environ.get("ADMIN_EMAILS", "oadedamola07@gmail.com,adedamola07@gmail.com").split(",")
            if e.strip()
        ]
        admin_user = User.query.filter(User.email.in_(admin_emails)).first() if admin_emails else None
        if not admin_user:
            try:
                from routes.main import is_admin_user
                for u in User.query.all():
                    if is_admin_user(u):
                        admin_user = u
                        break
            except Exception:
                pass
        admin_user_id = admin_user.id if admin_user else None

    if admin_user_id:
        try:
            title = (
                f"Newsletter Campaign Completed ({issue.recipients_count} total sent)"
                if completed
                else f"Daily Newsletter Batch Sent ({batch_sent} delivered)"
            )
            msg = (
                f'"{issue.subject}": {batch_sent} sent today, {batch_failed} failed, '
                f'{remaining} remaining.'
            )
            db.session.add(
                Notification(
                    user_id=admin_user_id,
                    title=title,
                    message=msg,
                    link="/admin/newsletter",
                    type="success" if batch_failed == 0 else "warning",
                )
            )
            db.session.commit()
        except Exception as exc:
            logger.warning("Could not create newsletter in-app notification: %s", exc)

    # Also notify admin via Telegram in non-test environments
    is_testing = False
    try:
        from flask import current_app
        is_testing = bool(current_app and current_app.config.get("TESTING"))
    except Exception:
        pass
    if is_testing:
        return

    try:
        tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
        tg_chat = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
        if tg_token and tg_chat:
            status_line = "✅ <b>Campaign Complete!</b>" if completed else "📬 <b>Daily Batch (80/day) Delivered</b>"
            tg_text = (
                f"{status_line}\n\n"
                f"📌 <b>Subject:</b> {html.escape(issue.subject)}\n"
                f"✉️ <b>Sent Today:</b> {batch_sent}\n"
                f"⚠️ <b>Failed:</b> {batch_failed}\n"
                f"⏳ <b>Remaining:</b> {remaining}\n"
            )
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                json={"chat_id": tg_chat, "text": tg_text, "parse_mode": "HTML"},
                timeout=5,
            )
    except Exception as exc:
        logger.warning("Could not send Telegram newsletter batch summary: %s", exc)
