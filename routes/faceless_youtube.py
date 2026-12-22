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
        selected_format="long",
        selected_tone="documentary",
        render_jobs=jobs,
        youtube_account=youtube_account,
    )


@faceless_youtube_bp.route("/script", methods=["POST"])
@login_required
@youtube_studio_access_required
@limiter.limit("10 per hour", key_func=_authenticated_user_rate_limit_key)
def generate_script():
    valid, topic = validate_clean_text(
        request.form.get("topic"),
        field_name="Video topic",
        required=True,
        max_length=500,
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
            max_tokens=2600,
            temperature=0.65,
        )
    except Exception:
        logger.exception("Faceless YouTube script generation failed")
        flash("Script generation is temporarily unavailable. Please try again.", "danger")
        return redirect(url_for("faceless_youtube.index"))

    from models import FacelessYoutubeRenderJob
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
    )


@faceless_youtube_bp.route("/render", methods=["POST"])
@login_required
@youtube_studio_access_required
@limiter.limit("3 per hour", key_func=_authenticated_user_rate_limit_key)
def render_short():
    """Persist a render request; GitHub Actions performs all media generation."""
    from models import FacelessYoutubeRenderJob, db
    if request.form.get("video_format", "short") != "short":
        flash("GitHub rendering currently supports Shorts. Long-form rendering is coming next.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    valid, script = validate_clean_text(
        request.form.get("script"),
        field_name="Script",
        required=True,
        max_length=18000,
    )
    if not valid:
        flash(str(script), "warning")
        return redirect(url_for("faceless_youtube.index"))

    topic = str(request.form.get("topic") or "Untitled video").strip()[:500]
    tone = request.form.get("tone", "documentary")
    if tone not in TONES:
        tone = "documentary"
    active = FacelessYoutubeRenderJob.query.filter(
        FacelessYoutubeRenderJob.user_id == current_user.id,
        FacelessYoutubeRenderJob.status.in_(("pending", "queued", "processing")),
    ).count()
    if active >= 2:
        flash("You already have two Shorts queued or rendering. Wait for one to finish.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    job = FacelessYoutubeRenderJob(
        user_id=current_user.id,
        topic=topic,
        tone=tone,
        script=script,
        status="pending",
        progress=0,
    )
    db.session.add(job)
    db.session.commit()
    flash("Your Short has been queued. GitHub Actions will generate it and save the finished video here.", "success")
    return redirect(url_for("faceless_youtube.index"))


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
    from models import ConnectedAccount, FacelessYoutubeRenderJob, db
    from services.connected_accounts.provider_registry import get_adapter

    job = FacelessYoutubeRenderJob.query.filter_by(id=job_id, user_id=current_user.id).with_for_update().first()
    if not job:
        abort(404)
    if job.status != "completed" or not job.output_video_url:
        flash("This video is not ready to publish yet.", "warning")
        return redirect(url_for("faceless_youtube.index"))
    if job.youtube_video_url:
        flash("This video has already been published: " + job.youtube_video_url, "info")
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
    try:
        result = get_adapter("youtube").publish(
            current_user.id,
            SimpleNamespace(file_url=job.output_video_url, title=title, description=description),
            {"privacy_status": privacy_status},
        )
        if not result.get("ok"):
            flash("YouTube publishing failed: " + str(result.get("error", "Unknown error"))[:300], "danger")
        else:
            job.youtube_video_id = result.get("post_id")
            job.youtube_video_url = result.get("url")
            db.session.commit()
            flash("Published to YouTube: " + str(job.youtube_video_url), "success")
    except Exception:
        db.session.rollback()
        logger.exception("Faceless YouTube publish failed for job %s", job_id)
        flash("YouTube publishing failed. Check your channel connection and try again.", "danger")
    return redirect(url_for("faceless_youtube.index"))
