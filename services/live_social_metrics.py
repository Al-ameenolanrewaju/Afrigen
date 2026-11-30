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


def _facebook_get_json(url, params):
    """Call Graph API without ever including query-string credentials in errors."""
    try:
        response = requests.get(url, params=params, timeout=20)
    except requests.RequestException:
        raise RuntimeError("Facebook Graph API network request failed") from None
    try:
        payload = response.json()
    except (ValueError, TypeError):
        payload = {}
    if response.status_code >= 400:
        error = payload.get("error") if isinstance(payload, dict) else {}
        error = error if isinstance(error, dict) else {}
        code = error.get("code")
        subcode = error.get("error_subcode")
        message = str(error.get("message") or "Meta rejected the request")
        # Only Graph's structured error is surfaced; never log response/request URLs.
        details = f" (code {code}" if code is not None else ""
        if subcode is not None:
            details += f", subcode {subcode}"
        if details:
            details += ")"
        raise RuntimeError(f"Facebook Graph API{details}: {message[:220]}")
    return payload


def _facebook_metrics(post, token):
    """Fetch public post interactions and current lifetime media views independently."""
    if not post.remote_post_id:
        raise RuntimeError("Facebook post ID is missing")
    version = os.environ.get("FACEBOOK_GRAPH_API_VERSION", "v27.0")
    base_url = f"https://graph.facebook.com/{version}/{post.remote_post_id}"
    common_params = {"access_token": token}

    # Keep the basic post fields separate from Insights: an unavailable Insights
    # metric must not prevent us from saving shares, comments, and reactions.
    data = _facebook_get_json(
        base_url,
        {
            **common_params,
            "fields": "shares,comments.limit(0).summary(true),reactions.limit(0).summary(true)",
        },
    )

    impressions = None
    insights_raw = None
    try:
        insights_raw = _facebook_get_json(
            f"{base_url}/insights",
            {
                **common_params,
                "metric": "post_media_view",
                "period": "lifetime",
            },
        )
        insight_rows = insights_raw.get("data") or []
        media_view = next(
            (metric for metric in insight_rows if metric.get("name") == "post_media_view"),
            None,
        )
        values = (media_view or {}).get("values") or []
        if values and values[0].get("value") is not None:
            impressions = int(values[0]["value"])
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        # Interactions remain useful even if this Page/post cannot expose Insights.
        logger.info("Facebook post media-view metric unavailable for post %s: %s",
                    post.id, str(exc)[:260])

    comments = (data.get("comments") or {}).get("summary", {}).get("total_count")
    reactions = (data.get("reactions") or {}).get("summary", {}).get("total_count")
    shares = (data.get("shares") or {}).get("count")
    return {
        "impressions": impressions,
        "reactions": int(reactions) if reactions is not None else None,
        "comments": int(comments) if comments is not None else None,
        "shares": int(shares) if shares is not None else None,
        "clicks": None,
        "raw": {"post": data, "insights": insights_raw, "view_metric": "post_media_view"},
    }


def _engagement_rate(metrics):
    """Return a rate only when every engagement component and impressions are known."""
    impressions = metrics.get("impressions")
    components = (metrics.get("reactions"), metrics.get("comments"), metrics.get("shares"))
    if impressions is None or impressions <= 0 or any(value is None for value in components):
        return None
    return round((sum(components) / impressions) * 100, 2)


def _founder_facebook_api_token(user_id):
    """Return the direct Page token only for the configured founder account."""
    try:
        founder_user_id = int(os.environ.get("FOUNDER_SOCIAL_USER_ID", "1"))
    except (TypeError, ValueError):
        return None
    if user_id != founder_user_id:
        return None
    token = os.environ.get("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip()
    page_id = os.environ.get("FACEBOOK_PAGE_ID", "").strip()
    return token if token and page_id else None


def sync_one_post(post):
    """Return {ok, post_id, platform, error?}; commit only a verified API response."""
    platform = (post.platform or "").lower()
    if post.status != "published" or not post.remote_post_id:
        return {"ok": False, "post_id": post.id, "platform": platform, "error": "Post is not publicly published or has no provider ID"}
    if platform == "facebook":
        return {"ok": False, "post_id": post.id, "platform": platform, "error": "Facebook analytics is disabled in Afrigen."}
    if platform not in ("youtube", "tiktok"):
        reason = "TikTok analytics requires the approved video.list scope; upload permission is insufficient." if platform == "tiktok" else "Provider is not supported by live analytics sync."
        return {"ok": False, "post_id": post.id, "platform": platform, "error": reason}
    account = ConnectedAccount.query.filter_by(user_id=post.user_id, provider=platform, status="connected").first()
    # Match Facebook publishing: founder Page credentials bypass OAuth records.
    founder_facebook_token = _founder_facebook_api_token(post.user_id) if platform == "facebook" else None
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
        if account:
            account.last_sync = row.synced_at
        db.session.commit()
        return {"ok": True, "post_id": post.id, "platform": platform}
    except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError) as exc:
        db.session.rollback()
        logger.warning("Live analytics sync failed for post %s (%s): %s", post.id, platform, (str(exc)[:300] if platform != "facebook" else "Facebook API request failed"))
        return {"ok": False, "post_id": post.id, "platform": platform, "error": (str(exc)[:300] if platform != "facebook" else str(exc)[:300])}


def sync_recent_posts(user_id, limit=30):
    """Sync a bounded batch to protect provider quotas; newest published posts first."""
    posts = (
        SocialPost.query.filter(
            SocialPost.user_id == user_id,
            SocialPost.platform.in_(("youtube", "tiktok")),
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
