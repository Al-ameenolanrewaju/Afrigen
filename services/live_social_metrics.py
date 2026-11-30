"""Fetch and persist verified social post metrics from provider APIs.

Only successful provider responses are written. Unsupported or unavailable fields stay
NULL/unchanged; this service never estimates impressions or engagement rates.
"""
import json
import logging
import os
from datetime import datetime, timezone

import requests

from models import db, ConnectedAccount, SocialAnalytics, SocialPost
from utils.encryption import decrypt_token

logger = logging.getLogger(__name__)


def _access_token(account):
    expiry = account.token_expiry
    if expiry and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)
    if account.provider == "youtube" and account.encrypted_refresh_token and (
        not expiry or expiry <= datetime.now(timezone.utc)
    ):
        from services.connected_accounts.adapters.youtube import YoutubeAdapter
        refreshed = YoutubeAdapter().refresh(account.user_id)
        if not refreshed.get("ok"):
            raise RuntimeError(refreshed.get("error") or "YouTube token refresh failed")
        return refreshed["access_token"]
    if not account.encrypted_access_token:
        raise RuntimeError("Connected account has no access token")
    return decrypt_token(account.encrypted_access_token)


def _youtube_metrics(post, token):
    if not post.remote_post_id:
        raise RuntimeError("YouTube video ID is missing")
    response = requests.get(
        "https://www.googleapis.com/youtube/v3/videos",
        params={"part": "statistics", "id": post.remote_post_id},
        headers={"Authorization": f"Bearer {token}"},
        timeout=20,
    )
    response.raise_for_status()
    items = response.json().get("items") or []
    if not items:
        raise RuntimeError("YouTube did not return this video; it may be private or unavailable")
    stats = items[0].get("statistics") or {}
    # YouTube exposes views, likes and comments here. It does not expose shareCount.
    return {
        "impressions": int(stats["viewCount"]) if "viewCount" in stats else None,
        "reactions": int(stats["likeCount"]) if "likeCount" in stats else None,
        "comments": int(stats["commentCount"]) if "commentCount" in stats else None,
        "shares": None,
        "clicks": None,
        "raw": {"statistics": stats, "source": "youtube.videos.list"},
    }


def _facebook_metrics(post, token):
    if not post.remote_post_id:
        raise RuntimeError("Facebook post ID is missing")
    version = os.environ.get("FACEBOOK_GRAPH_API_VERSION", "v27.0")
    response = requests.get(
        f"https://graph.facebook.com/{version}/{post.remote_post_id}",
        params={
            "fields": "shares,comments.limit(0).summary(true),reactions.limit(0).summary(true),insights.metric(post_impressions)",
            "access_token": token,
        },
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    insights = (data.get("insights") or {}).get("data") or []
    impression_values = next(
        (metric.get("values") for metric in insights if metric.get("name") == "post_impressions"),
        None,
    )
    impressions = None
    if impression_values:
        value = impression_values[0].get("value")
        if value is not None:
            impressions = int(value)
    comments = (data.get("comments") or {}).get("summary", {}).get("total_count")
    reactions = (data.get("reactions") or {}).get("summary", {}).get("total_count")
    shares = (data.get("shares") or {}).get("count")
    return {
        "impressions": impressions,
        "reactions": int(reactions) if reactions is not None else None,
        "comments": int(comments) if comments is not None else None,
        "shares": int(shares) if shares is not None else None,
        "clicks": None,
        "raw": data,
    }


def _engagement_rate(metrics):
    """Return a rate only when every engagement component and impressions are known."""
    impressions = metrics.get("impressions")
    components = (metrics.get("reactions"), metrics.get("comments"), metrics.get("shares"))
    if impressions is None or impressions <= 0 or any(value is None for value in components):
        return None
    return round((sum(components) / impressions) * 100, 2)


def sync_one_post(post):
    """Return {ok, post_id, platform, error?}; commit only a verified API response."""
    platform = (post.platform or "").lower()
    if post.status != "published" or not post.remote_post_id:
        return {"ok": False, "post_id": post.id, "platform": platform, "error": "Post is not publicly published or has no provider ID"}
    if platform not in ("youtube", "facebook"):
        reason = "TikTok analytics requires the approved video.list scope; upload permission is insufficient." if platform == "tiktok" else "Provider is not supported by live analytics sync."
        return {"ok": False, "post_id": post.id, "platform": platform, "error": reason}
    account = ConnectedAccount.query.filter_by(user_id=post.user_id, provider=platform, status="connected").first()
    founder_facebook_token = None
    if platform == "facebook":
        # Match Facebook publishing: the founder may use Render Page API credentials
        # directly without creating a ConnectedAccount/OAuth record.
        try:
            founder_user_id = int(os.environ.get("FOUNDER_SOCIAL_USER_ID", "1"))
        except (TypeError, ValueError):
            founder_user_id = -1
        if post.user_id == founder_user_id:
            founder_facebook_token = os.environ.get("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip() or None
            page_id = os.environ.get("FACEBOOK_PAGE_ID", "").strip()
            if founder_facebook_token and page_id:
                metadata = {}
            else:
                founder_facebook_token = None
    if not account and not founder_facebook_token:
        return {"ok": False, "post_id": post.id, "platform": platform, "error": "No connected account or configured founder Facebook API credentials"}
    try:
        token = founder_facebook_token or _access_token(account)
        metrics = _youtube_metrics(post, token) if platform == "youtube" else _facebook_metrics(post, token)
        row = SocialAnalytics.query.filter_by(post_id=post.id).first()
        if row is None:
            row = SocialAnalytics(user_id=post.user_id, post_id=post.id, platform=platform, remote_post_id=post.remote_post_id)
            # Explicit NULLs prevent SQLAlchemy column defaults from implying zero
            # for metrics the provider does not expose.
            row.impressions = None
            row.reactions = None
            row.comments = None
            row.shares = None
            row.clicks = None
            row.engagement_rate = None
            db.session.add(row)
        row.platform = platform
        row.remote_post_id = post.remote_post_id
        for key in ("impressions", "reactions", "comments", "shares", "clicks"):
            # A successful sync is authoritative: clear values the provider does
            # not expose instead of retaining stale metrics from an older source.
            setattr(row, key, metrics.get(key))
        row.engagement_rate = _engagement_rate(metrics)
        row.raw_metrics_json = json.dumps(metrics["raw"])
        row.synced_at = datetime.now(timezone.utc)
        if account:\n            account.last_sync = row.synced_at
        db.session.commit()
        return {"ok": True, "post_id": post.id, "platform": platform}
    except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as exc:
        db.session.rollback()
        logger.warning("Live analytics sync failed for post %s (%s): %s", post.id, platform, exc)
        return {"ok": False, "post_id": post.id, "platform": platform, "error": str(exc)[:300]}


def sync_recent_posts(user_id, limit=30):
    """Sync a bounded batch to protect provider quotas; newest published posts first."""
    posts = (
        SocialPost.query.filter(
            SocialPost.user_id == user_id,
            SocialPost.platform.in_(("youtube", "facebook", "tiktok")),
            SocialPost.status == "published",
            SocialPost.remote_post_id.isnot(None),
        )
        .order_by(SocialPost.published_at.desc(), SocialPost.created_at.desc())
        .limit(max(1, min(int(limit), 50)))
        .all()
    )
    results = [sync_one_post(post) for post in posts]
    return {
        "checked": len(results),
        "synced": sum(1 for result in results if result["ok"]),
        "failed": sum(1 for result in results if not result["ok"]),
        "results": results,
    }
