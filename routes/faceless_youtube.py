"""Faceless YouTube Studio: first-stage script planning workspace.

This module is intentionally isolated from Movie Studio and Educational Studio.
Video rendering, channel OAuth and scheduled publishing are separate follow-up
integrations; this first release creates an editable production-ready script.
"""
import logging

from flask import Blueprint, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from services.provider_manager import provider_manager
from utils.validation import validate_clean_text

faceless_youtube_bp = Blueprint(
    "faceless_youtube",
    __name__,
    url_prefix="/faceless-youtube",
)
logger = logging.getLogger(__name__)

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
def index():
    return render_template(
        "main/faceless_youtube/index.html",
        formats=VIDEO_FORMATS,
        tones=TONES,
        script=None,
        submitted_topic="",
        selected_format="long",
        selected_tone="documentary",
    )


@faceless_youtube_bp.route("/script", methods=["POST"])
@login_required
def generate_script():
    valid, topic = validate_clean_text(
        request.form.get("topic"),
        field_name="Video topic",
        required=True,
        max_length=500,
    )
    video_format = request.form.get("video_format", "long")
    tone = request.form.get("tone", "documentary")

    if not valid:
        flash(str(topic), "warning")
        return redirect(url_for("faceless_youtube.index"))
    if video_format not in VIDEO_FORMATS or tone not in TONES:
        flash("Choose a valid video format and style.", "warning")
        return redirect(url_for("faceless_youtube.index"))

    duration = "8–12 minutes" if video_format == "long" else "30–60 seconds"
    system_prompt = (
        "You are a senior YouTube writer and faceless-video showrunner. "
        "Create original, useful, audience-retaining scripts. Do not invent "
        "facts, quotations, sources, or statistics. Mark claims that need "
        "fact-checking as [VERIFY]. Avoid copyrighted song lyrics and avoid "
        "copying another creator's distinctive wording. Return a clear "
        "production document with: 3 title options, a one-sentence hook, "
        "full narration, scene-by-scene visual directions, on-screen text, "
        "and a concise closing CTA. Visual directions should favour reusable "
        "licensed stock footage, original graphics, and simple motion before "
        "expensive generated video. Keep narration natural and specific."
    )
    user_prompt = (
        f"Topic: {topic}\nFormat: {VIDEO_FORMATS[video_format]}\n"
        f"Target duration: {duration}\nStyle: {TONES[tone]}\n"
        "Write a complete, original faceless YouTube production script. "
        "For each scene include approximate duration, narration, visual "
        "direction, and on-screen text. Make the script suitable for "
        "human review and fact-checking before publication."
    )

    try:
        script = provider_manager.generate_text(
            "AI Assistant",
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            user=current_user,
            max_tokens=2600,
            temperature=0.65,
        )
    except Exception:
        logger.exception("Faceless YouTube script generation failed")
        flash("Script generation is temporarily unavailable. Please try again.", "danger")
        return redirect(url_for("faceless_youtube.index"))

    return render_template(
        "main/faceless_youtube/index.html",
        formats=VIDEO_FORMATS,
        tones=TONES,
        script=script,
        submitted_topic=topic,
        selected_format=video_format,
        selected_tone=tone,
    )
