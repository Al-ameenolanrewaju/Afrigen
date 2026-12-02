"""Shared plan / credit / limit logic for video & image generation.

These pure helpers operate on a `User` instance plus the SQLAlchemy session and
encode exactly one set of rules, so the website (`routes/main.py`) and the
Telegram bot (`services/telegram_bot.py`) charge and gate generations identically.

- Spark/free plan: daily free quota (2 images), then 2 credits per extra image; credits are photo-only.
- Creator/Pro plan (tier 1): pays credits per generation.
- Studio plan (tier 2): pays credits; image-to-video unlocked.
- Director plan (tier 3): pays credits; image-to-video unlocked.
- Any other plan is blocked.

Callers are responsible for committing the session after a charge.
"""
from datetime import date, datetime, timezone

from models import db, User, CreditLedger
from services.video import text_to_video_cost, KLING_PRO_STYLES

# Flat credit price of an image generation for paid users (mirrors routes/main.py).
IMAGE_COST = 2
IMAGE_TO_VIDEO_COST = 15

# Free-tier daily image allowance.
FREE_DAILY_IMAGES = 2
FREE_MONTHLY_VIDEOS = 1

# Monthly credit grants per plan tier
PLAN_CREDIT_GRANTS = {'creator': 100, 'pro': 100, 'studio': 300, 'director': 1000}

# Plan tier ordering (spark/free = 0, creator/pro = 1, studio = 2, director = 3)
PLAN_TIER_ORDER = {'spark': 0, 'free': 0, 'creator': 1, 'pro': 1, 'studio': 2, 'director': 3}


def is_paid_plan(plan: str) -> bool:
    """Return True if the plan is any paid tier (creator, pro, studio, director)."""
    return plan in ('pro', 'creator', 'studio', 'director')


def get_tier(plan: str) -> int:
    """Return the numeric tier level for a plan."""
    return PLAN_TIER_ORDER.get(plan, 0)


def deduct_credits_atomic(user_id, amount, reason="Credit deduction"):
    """
    Atomically deduct credits from a user using a SQL-level decrement
    with a conditional check (credits >= amount) to prevent race conditions.
    Returns (success, error_message).
    """
    if amount <= 0:
        return True, None

    result = db.session.query(User).filter(
        User.id == user_id,
        User.credits >= amount
    ).update(
        {User.credits: User.credits - amount},
        synchronize_session='fetch'
    )
    if result > 0:
        db.session.add(CreditLedger(user_id=user_id, delta=-amount, reason=reason))
        return True, None
    return False, "Not enough credits."


def video_gate(user, style, extended=False, duration="5"):
    """Check whether `user` may generate a video.

    Returns (ok, error_message, cost). Video generation is paid-plan-only;
    free-plan credits and legacy video gifts never grant video access.
    """
    duration = str(duration or "5")
    if duration not in {"5", "10", "15", "20"}:
        duration = "5"
    if not extended and duration in {"10", "15", "20"}:
        extended = True
    cost = text_to_video_cost(style, extended=extended, duration=duration)

    plan = getattr(user, 'plan', 'free') or 'free'

    # Free/Spark accounts cannot generate videos, regardless of credit balance
    # or legacy administrator-granted video allowances. Credits are photo-only.
    if not is_paid_plan(plan):
        return (False, "AI Video generation requires a paid plan. Your Free-plan credits can only be used for AI Photos. Please upgrade to continue.", cost)

    # Paid tiers — check credits
    if (user.credits or 0) < cost:
        return (False,
                "Not enough credits! Please renew your plan at afrigen.com.ng/upgrade",
                cost)
    return (True, None, cost)


def image_gate(user):
    """Check whether `user` may generate an image. Returns (ok, error_message)."""
    plan = getattr(user, 'plan', 'free') or 'free'

    # Spark / free tier: reset the two-image allowance on the first request
    # after each UTC date changes. The legacy column name is retained to avoid
    # a database migration; its meaning is now images used today.
    if not is_paid_plan(plan):
        today = datetime.now(timezone.utc).date()
        if getattr(user, 'last_image_reset', None) != today:
            user.monthly_images_used = 0
            user.last_image_reset = today
        if (user.monthly_images_used or 0) < FREE_DAILY_IMAGES:
            return (True, None)
        if (user.credits or 0) >= IMAGE_COST:
            return (True, None)
        return (False,
                "You've used today's 2 free images. Additional images cost 2 credits each.")

    # Paid tiers — check credits or fallback_credits
    if (user.credits or 0) >= IMAGE_COST:
        return (True, None)
    if (getattr(user, 'fallback_credits', 0) or 0) >= IMAGE_COST:
        return (True, None)
    return (False,
            "Not enough credits! Please renew your plan at afrigen.com.ng/upgrade")


def record_credit_change(user, delta, reason):
    db.session.add(CreditLedger(user_id=user.id, delta=delta, reason=reason))


def charge_video(user, cost, reason="Video generation"):
    """Charge a video generation only for paid-plan users."""
    plan = getattr(user, 'plan', 'free') or 'free'
    if not is_paid_plan(plan):
        raise PermissionError("AI Video generation requires a paid plan. Free-plan credits are photo-only.")

    ok, err = deduct_credits_atomic(user.id, cost, reason)
    if not ok:
        raise ValueError("Not enough credits; generation was not charged.")


def image_to_video_gate(user):
    """Check whether a Studio/Director user may generate a video from an image."""
    plan = getattr(user, 'plan', 'free') or 'free'
    tier = get_tier(plan)
    if tier < 2:
        return False, "Image to Video requires Studio or Director plan!"
    if (user.credits or 0) < IMAGE_TO_VIDEO_COST:
        return False, f"You need at least {IMAGE_TO_VIDEO_COST} credits for image-to-video!"
    return True, None


def charge_image_to_video(user, reason="Image-to-video generation"):
    """Deduct image-to-video credits without allowing a negative balance."""
    plan = getattr(user, 'plan', 'free') or 'free'
    if is_paid_plan(plan):
        ok, err = deduct_credits_atomic(user.id, IMAGE_TO_VIDEO_COST, reason)
        if not ok:
            raise ValueError("Not enough credits; image-to-video generation was not charged.")


def refund_video(user, cost, reason="Video generation refund"):
    """Refund a failed video generation exactly once."""
    plan = getattr(user, 'plan', 'free') or 'free'
    if is_paid_plan(plan):
        user.credits = (user.credits or 0) + cost
        record_credit_change(user, cost, reason)


def charge_image(user, reason="Image generation"):
    """Record a successful image generation (free: bump counter if free allowance available, otherwise spend credits)."""
    plan = getattr(user, 'plan', 'free') or 'free'
    if not is_paid_plan(plan):
        today = datetime.now(timezone.utc).date()
        if getattr(user, 'last_image_reset', None) != today:
            user.monthly_images_used = 0
            user.last_image_reset = today
        if (user.monthly_images_used or 0) < FREE_DAILY_IMAGES:
            user.monthly_images_used = (user.monthly_images_used or 0) + 1
            return

    ok, err = deduct_credits_atomic(user.id, IMAGE_COST, reason)
    if not ok:
        raise ValueError("Not enough credits; image generation was not charged.")
