"""Faceless YouTube Studio: first-stage script planning workspace.

This module is intentionally isolated from Movie Studio and Educational Studio.
Video rendering, channel OAuth and scheduled publishing are separate follow-up
integrations; this first release creates an editable production-ready script.
"""
import logging

from flask import Blueprint, flash, redirect, render_template, request, url_for, abort
from flask_login import current_user, login_required
from functools import wraps

from services.provider_manager import provider_manager
from utils.validation import validate_clean_text
from extensions import limiter

faceless_youtube_bp = Blueprint(
    "faceless_youtube",
    __name__,
    url_prefix="/faceless-youtube",
)
logger = logging.getLogger(__name__)


def youtube_studio_access_required(view):
    """Restrict every Studio page and action to entitled accounts and admins."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        from routes.main import is_admin_user
        if not getattr(current_user, "youtube_studio_access", False) and not is_admin_user(current_user):
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def _authenticated_user_rate_limit_key():
    """Apply expensive studio limits per signed-in account, not shared IP."""
    user_id = current_user.get_id() if current_user.is_authenticated else None
    return f"faceless-youtube:user:{user_id or request.remote_addr or 'anonymous'}"


VIDEO_FORMATS = {
    "long": "Long-form YouTube video",
    "short": "YouTube Short",
}
TONES = {
    "documentary": "Cinematic documentary",
    "educational": "Clear educational explainer",
    "storytelling": "Engaging storytelling",
    "listicle": "Fast-paced list video",
}


@faceless_youtube_bp.route("/", methods=["GET"])
@login_required
@youtube_studio_access_required
def index():
    from models import FacelessYoutubeRenderJob, ConnectedAccount
    from routes.main import is_admin_user
    youtube_account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider="youtube", status="connected").first()
    jobs = (
        FacelessYoutubeRenderJob.query
        .filter_by(user_id=current_user.id)
        .order_by(FacelessYoutubeRenderJob.created_at.desc())
        .limit(20)
        .all()
    )
    return render_template(
        "main/faceless_youtube/index.html",
        formats=VIDEO_FORMATS,
        tones=TONES,
        script=None,
        submitted_topic="",
        selected_format="short",
        selected_tone="documentary",
        render_jobs=jobs,
        youtube_account=youtube_account,
        is_admin=is_admin_user(current_user),
    )


@faceless_youtube_bp.route("/script", methods=["POST"])
@login_required
@youtube_studio_access_required
@limiter.limit("10 per hour", key_func=_authenticated_user_rate_limit_key)
def generate_script():
    # Preserve the full topic; validation still strips unsafe HTML and rejects scripts.
    valid, topic = validate_clean_text(
        request.form.get("topic"),
        field_name="Video topic",
        required=True,
        max_length=None,
        strip_tags=False,
        allow_meta_tags=True,
    )
    video_format = request.form.get("video_format", "documentary")
    tone = request.form.get("tone", "documentary")
    if not valid:
        flash(str(topic), "warning")
        return redirect(url_for("faceless_youtube.index"))
    if video_format not in VIDEO_FORMATS or tone not in TONES:
        flash("Choose a valid video format and style.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    duration = "8–12 minutes" if video_format == "long" else "30–60 seconds"
    system_prompt = (
        "You are a senior YouTube writer and faceless-video showrunner. Create original, "
        "useful scripts. Do not invent facts, quotations, sources, or statistics. Mark claims "
        "needing fact-checking as [VERIFY]. Return 3 title options, a hook, full narration, "
        "scene-by-scene visual directions, on-screen text, and a concise closing CTA. "
        "Prefer licensed stock footage, original graphics, and simple motion."
    )
    user_prompt = (
        f"Topic: {topic}\nFormat: {VIDEO_FORMATS[video_format]}\n"
        f"Target duration: {duration}\nStyle: {TONES[tone]}\n"
        "Write a complete original production script. Include approximate duration, narration, "
        "visual direction, and on-screen text for each scene."
    )
    try:
        script = provider_manager.generate_text(
            "AI Assistant",
            [{"role": "system", "content": system_prompt},
             {"role": "user", "content": user_prompt}],
            user=current_user,
            max_tokens=6500 if video_format == "long" else 2600,
            temperature=0.65,
        )
    except Exception:
        logger.exception("Faceless YouTube script generation failed")
        flash("Script generation is temporarily unavailable. Please try again.", "danger")
        return redirect(url_for("faceless_youtube.index"))

    from models import FacelessYoutubeRenderJob, ConnectedAccount
    from routes.main import is_admin_user
    jobs = (FacelessYoutubeRenderJob.query.filter_by(user_id=current_user.id)
            .order_by(FacelessYoutubeRenderJob.created_at.desc()).limit(20).all())
    return render_template(
        "main/faceless_youtube/index.html",
        formats=VIDEO_FORMATS,
        tones=TONES,
        script=script,
        submitted_topic=topic,
        selected_format=video_format,
        selected_tone=tone,
        render_jobs=jobs,
        youtube_account=ConnectedAccount.query.filter_by(user_id=current_user.id, provider="youtube", status="connected").first(),
        is_admin=is_admin_user(current_user),
    )


@faceless_youtube_bp.route("/render", methods=["POST"])
@login_required
@youtube_studio_access_required
@limiter.limit("3 per hour", key_func=_authenticated_user_rate_limit_key)
def render_short():
    """Queue a Short or long-form story for asynchronous production."""
    from models import FacelessYoutubeRenderJob, db
    video_format = request.form.get("video_format", "short")
    if video_format not in VIDEO_FORMATS:
        flash("Choose a valid video format.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    valid, script = validate_clean_text(
        request.form.get("script"),
        field_name="Script",
        required=True,
        max_length=60000 if video_format == "long" else 18000,
        strip_tags=False,
        allow_meta_tags=True,
    )
    if not valid:
        flash(str(script), "warning")
        return redirect(url_for("faceless_youtube.index"))

    topic = str(request.form.get("topic") or "Untitled video").strip()
    tone = request.form.get("tone", "documentary")
    if tone not in TONES:
        tone = "documentary"
    active = FacelessYoutubeRenderJob.query.filter(
        FacelessYoutubeRenderJob.user_id == current_user.id,
        FacelessYoutubeRenderJob.status.in_(("pending", "queued", "processing")),
    ).count()
    active_limit = 1 if video_format == "long" else 2
    if active >= active_limit:
        flash("You already have a video queued or rendering. Wait for it to finish.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    job = FacelessYoutubeRenderJob(
        user_id=current_user.id,
        topic=topic,
        tone=tone,
        script=script,
        video_format=video_format,
        status="pending",
        progress=0,
    )
    db.session.add(job)
    db.session.commit()

    # Wake GitHub Actions immediately; the scheduled workflow remains a fallback.
    import json
    import os
    import urllib.error
    import urllib.request

    github_token = (os.getenv("AFRIGEN_GITHUB_ACTIONS_TOKEN") or os.getenv("GITHUB_DISPATCH_TOKEN") or os.getenv("AFRIGEN_GITHUB_TOKEN") or "").strip()
    github_repo = os.getenv("AFRIGEN_GITHUB_REPOSITORY", "Al-ameenolanrewaju/Afrigen").strip()
    github_ref = os.getenv("AFRIGEN_GITHUB_REF", "main").strip()
    dispatch_ok = False
    if github_token:
        dispatch_url = (
            "https://api.github.com/repos/" + github_repo
            + "/actions/workflows/faceless-youtube-render-queue.yml/dispatches"
        )
        dispatch_request = urllib.request.Request(
            dispatch_url,
            data=json.dumps({"ref": github_ref}).encode("utf-8"),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": "Bearer " + github_token,
                "X-GitHub-Api-Version": "2022-11-28",
                "Content-Type": "application/json",
                "User-Agent": "Afrigen-YouTube-Studio",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(dispatch_request, timeout=8) as response:
                dispatch_ok = response.status == 204
        except (urllib.error.URLError, TimeoutError, ValueError):
            logger.exception("Could not dispatch GitHub render worker for job %s", job.id)
    else:
        logger.error(
            "AFRIGEN_GITHUB_ACTIONS_TOKEN is not configured; render job %s remains queued",
            job.id,
        )

    video_label = "Long-form video" if video_format == "long" else "Short"
    if dispatch_ok:
        flash(f"Your {video_label} is queued and will begin processing shortly.", "success")
    else:
        flash(f"Your {video_label} is queued. Processing may take a little longer than usual; please do not submit it again.", "warning")
    return redirect(url_for("faceless_youtube.index"))


@faceless_youtube_bp.route("/admin/settings", methods=["GET", "POST"])
@login_required
def admin_settings():
    """Admin-only controls for this account's YouTube publishing preference."""
    from flask import abort
    from models import PublishingPreference, db
    from routes.main import is_admin_user
    if not is_admin_user(current_user):
        abort(403)
    preference = PublishingPreference.query.filter_by(
        user_id=current_user.id, provider="youtube", content_type="faceless_video"
    ).first()
    if request.method == "POST":
        if preference is None:
            preference = PublishingPreference(
                user_id=current_user.id, provider="youtube",
                content_type="faceless_video", enabled=True, auto_publish=False,
            )
            db.session.add(preference)
        preference.enabled = request.form.get("studio_enabled") == "on"
        # Publishing always remains manual; this preference is deliberately not user-overridable.
        preference.auto_publish = False
        db.session.commit()
        flash("YouTube Studio settings saved.", "success")
        return redirect(url_for("faceless_youtube.admin_settings"))
    return render_template(
        "main/faceless_youtube/admin_settings.html",
        studio_enabled=preference.enabled if preference else True,
    )


@faceless_youtube_bp.route("/jobs/<int:job_id>", methods=["GET"])
@login_required
@youtube_studio_access_required
def render_job_status(job_id):
    from flask import jsonify, abort
    from models import FacelessYoutubeRenderJob
    job = FacelessYoutubeRenderJob.query.filter_by(
        id=job_id, user_id=current_user.id
    ).first()
    if not job:
        abort(404)
    return jsonify({
        "id": job.id,
        "status": job.status,
        "progress": job.progress,
        "title": job.title,
        "video_url": job.output_video_url,
        "error": job.error_message if job.status == "failed" else None,
    })


@faceless_youtube_bp.route("/youtube/connect", methods=["POST"])
@login_required
@youtube_studio_access_required
def connect_youtube():
    from flask import jsonify
    from services.connected_accounts.provider_registry import get_adapter
    try:
        result = get_adapter("youtube").connect(current_user.id, return_to="/faceless-youtube/")
        if result.get("ok") and result.get("type") == "redirect":
            return jsonify({"ok": True, "url": result.get("url")})
        return jsonify({"ok": False, "error": result.get("error", "Could not start YouTube connection.")}), 400
    except Exception:
        logger.exception("Faceless YouTube channel connection failed")
        return jsonify({"ok": False, "error": "Could not start YouTube connection."}), 500


@faceless_youtube_bp.route("/youtube/publish/<int:job_id>", methods=["POST"])
@login_required
@youtube_studio_access_required
@limiter.limit("5 per hour", key_func=_authenticated_user_rate_limit_key)
def publish_to_youtube(job_id):
    from types import SimpleNamespace
    from models import ConnectedAccount, FacelessYoutubeRenderJob, PublishingPreference, db
    from services.connected_accounts.provider_registry import get_adapter

    publishing_preference = PublishingPreference.query.filter_by(
        user_id=current_user.id, provider="youtube", content_type="faceless_video"
    ).first()
    if publishing_preference is not None and not publishing_preference.enabled:
        flash("Publishing from YouTube Studio is currently disabled by an administrator.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    job = FacelessYoutubeRenderJob.query.filter_by(id=job_id, user_id=current_user.id).with_for_update().first()
    if not job:
        abort(404)
    if job.status != "completed" or not job.output_video_url:
        flash("This video is not ready to publish yet.", "warning")
        return redirect(url_for("faceless_youtube.index"))
    if job.youtube_video_url or job.youtube_publish_status == "published":
        flash("This video has already been published: " + (job.youtube_video_url or "check your YouTube channel"), "info")
        return redirect(url_for("faceless_youtube.index"))
    if job.youtube_publish_status == "publishing":
        flash("A previous YouTube upload has an uncertain outcome. Afrigen has blocked another attempt to prevent duplicate videos. Check YouTube Studio before contacting support.", "warning")
        return redirect(url_for("faceless_youtube.index"))
    account = ConnectedAccount.query.filter_by(user_id=current_user.id, provider="youtube", status="connected").first()
    if not account:
        flash("Connect your YouTube channel before publishing.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    title = (request.form.get("title") or job.title or job.topic or "Afrigen video").strip()[:100]
    description = (request.form.get("description") or "Created with Afrigen.").strip()[:5000]
    privacy_status = request.form.get("privacy_status", "private")
    if privacy_status not in {"private", "unlisted", "public"}:
        privacy_status = "private"
    # Persist an at-most-once guard before calling YouTube. If the process dies
    # after YouTube accepts the upload but before Afrigen stores its video ID,
    # retries remain blocked rather than creating a duplicate upload.
    from datetime import datetime, timezone
    job.youtube_publish_status = "publishing"
    job.youtube_publish_started_at = datetime.now(timezone.utc)
    job.youtube_publish_error = None
    db.session.commit()
    try:
        result = get_adapter("youtube").publish(
            current_user.id,
            SimpleNamespace(file_url=job.output_video_url, title=title, description=description),
            {"privacy_status": privacy_status},
        )
        if not result.get("ok"):
            job.youtube_publish_error = str(result.get("error", "Unknown upload outcome"))[:500]
            db.session.commit()
            flash("YouTube did not confirm completion. Afrigen has blocked automatic retries to prevent duplicate uploads. Check YouTube Studio before trying again.", "danger")
        else:
            job.youtube_video_id = result.get("post_id")
            job.youtube_video_url = result.get("url")
            job.youtube_publish_status = "published"
            job.youtube_publish_error = None
            db.session.commit()
            flash("Published to YouTube: " + str(job.youtube_video_url), "success")
    except Exception:
        db.session.rollback()
        logger.exception("Faceless YouTube publish outcome is uncertain for job %s", job_id)
        # The committed "publishing" state intentionally survives. Never retry
        # automatically after an ambiguous network/database failure.
        flash("The YouTube upload outcome is uncertain. Afrigen has blocked another attempt to prevent duplicates. Check YouTube Studio before contacting support.", "danger")
    return redirect(url_for("faceless_youtube.index"))


@faceless_youtube_bp.route("/admin/monitor", methods=["GET"])
@login_required
def admin_monitor():
    """Admin-only cross-creator YouTube Studio operations monitor."""
    from flask import abort
    from sqlalchemy import func
    from models import FacelessYoutubeRenderJob, ConnectedAccount, db
    from routes.main import is_admin_user
    if not is_admin_user(current_user):
        abort(403)

    status_counts = dict(
        db.session.query(FacelessYoutubeRenderJob.status, func.count(FacelessYoutubeRenderJob.id))
        .group_by(FacelessYoutubeRenderJob.status).all()
    )
    jobs = (FacelessYoutubeRenderJob.query
            .order_by(FacelessYoutubeRenderJob.created_at.desc())
            .limit(100).all())
    connected_channels = (db.session.query(ConnectedAccount.user_id, ConnectedAccount.account_name)
        .filter_by(provider="youtube", status="connected").all())
    channel_map = {user_id: name for user_id, name in connected_channels}
    return render_template(
        "main/faceless_youtube/admin_monitor.html",
        jobs=jobs,
        status_counts=status_counts,
        channel_map=channel_map,
        total_jobs=sum(status_counts.values()),
        connected_channel_count=len(connected_channels),
    )


@faceless_youtube_bp.route("/admin/monitor/jobs/<int:job_id>/retry", methods=["POST"])
@login_required
def admin_retry_job(job_id):
    """Safely requeue the same failed job; never create a duplicate or republish."""
    from flask import abort
    from datetime import datetime, timezone
    from models import FacelessYoutubeRenderJob, db
    from routes.main import is_admin_user
    if not is_admin_user(current_user):
        abort(403)

    job = FacelessYoutubeRenderJob.query.filter_by(id=job_id).with_for_update().first()
    if job is None:
        abort(404)
    if job.status != "failed":
        flash("Only failed video jobs can be retried.", "warning")
        return redirect(url_for("faceless_youtube.admin_monitor"))

    # Reuse the same record and preserve attempt_count; do not duplicate jobs.
    job.status = "pending"
    job.progress = 0
    job.error_message = None
    job.next_retry_at = None
    job.started_at = None
    job.completed_at = None
    db.session.commit()

    import json
    import os
    import urllib.error
    import urllib.request
    token = (os.getenv("AFRIGEN_GITHUB_ACTIONS_TOKEN") or os.getenv("GITHUB_DISPATCH_TOKEN") or os.getenv("AFRIGEN_GITHUB_TOKEN") or "").strip()
    repo = os.getenv("AFRIGEN_GITHUB_REPOSITORY", "Al-ameenolanrewaju/Afrigen").strip()
    ref = os.getenv("AFRIGEN_GITHUB_REF", "main").strip()
    if token:
        url = f"https://api.github.com/repos/{repo}/actions/workflows/faceless-youtube-render-queue.yml/dispatches"
        req = urllib.request.Request(
            url, data=json.dumps({"ref": ref}).encode("utf-8"),
            headers={"Accept": "application/vnd.github+json", "Authorization": "Bearer " + token,
                     "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                     "User-Agent": "Afrigen-YouTube-Studio-Admin"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as response:
                if response.status == 204:
                    flash(f"Video job #{job.id} was safely requeued.", "success")
                else:
                    flash("The job is queued, but the worker could not be confirmed. Do not retry it again.", "warning")
        except (urllib.error.URLError, TimeoutError, ValueError):
            logger.exception("Admin retry dispatch failed for YouTube job %s", job.id)
            flash("The job remains queued. Worker dispatch could not be confirmed; do not retry again.", "warning")
    else:
        flash("The job is queued, but worker dispatch is not configured. Do not retry it again.", "warning")
    return redirect(url_for("faceless_youtube.admin_monitor"))
