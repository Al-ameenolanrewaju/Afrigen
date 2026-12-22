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
from extensions import limiter

faceless_youtube_bp = Blueprint(
    "faceless_youtube",
    __name__,
    url_prefix="/faceless-youtube",
)
logger = logging.getLogger(__name__)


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
@limiter.limit("10 per hour", key_func=_authenticated_user_rate_limit_key)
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


@faceless_youtube_bp.route("/render", methods=["POST"])
@login_required
@limiter.limit("3 per hour", key_func=_authenticated_user_rate_limit_key)
def render_short():
    """Render a user-reviewed script as a low-memory vertical Short and store it."""
    import json
    import os
    import tempfile

    valid, script = validate_clean_text(
        request.form.get("script"),
        field_name="Script",
        required=True,
        max_length=18000,
    )
    if not valid:
        flash(str(script), "warning")
        return redirect(url_for("faceless_youtube.index"))

    audio_path = None
    scene_paths = []
    video_path = None
    try:
        plan_text = provider_manager.generate_text(
            "AI Assistant",
            [
                {
                    "role": "system",
                    "content": (
                        "Convert the supplied original YouTube script into a compact production plan. "
                        "Return ONLY valid JSON with keys title, description, narration, scenes. "
                        "title is <= 90 characters; description is <= 1000 characters; narration is "
                        "spoken narration only; scenes is an array of 3 to 5 concise, original visual "
                        "generation prompts. No markdown fences. Keep all visuals safe and suitable "
                        "for a general audience. Do not add unsupported factual claims."
                    ),
                },
                {"role": "user", "content": script},
            ],
            user=current_user,
            max_tokens=1800,
            temperature=0.35,
        )
        plan_text = plan_text.strip()
        if plan_text.startswith("```"):
            plan_text = plan_text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        plan = json.loads(plan_text)
        narration = str(plan.get("narration") or "").strip()
        scenes = plan.get("scenes")
        if not narration or not isinstance(scenes, list) or not 3 <= len(scenes) <= 5:
            raise ValueError("The production plan did not contain usable narration and 3–5 scenes.")
        if len(narration) > 5000:
            raise ValueError("The narration is too long for a first-stage Short render.")
        scene_prompts = [str(item).strip()[:1200] for item in scenes if str(item).strip()]
        if len(scene_prompts) < 3:
            raise ValueError("At least three visual scenes are required.")

        from services.youtube_automation import (
            generate_short_voiceover,
            generate_short_scenes,
            render_short_video,
        )
        from services.media_storage import upload_media_bytes_to_supabase

        audio_path = generate_short_voiceover(narration)
        scene_paths = generate_short_scenes(scene_prompts)
        if len(scene_paths) < 3:
            raise RuntimeError("Not enough scene images were generated to render this Short.")
        video_path = render_short_video(scene_paths, audio_path)

        with open(video_path, "rb") as video_file:
            video_url = upload_media_bytes_to_supabase(
                video_file,
                content_type="video/mp4",
                extension="mp4",
            )

        return render_template(
            "main/faceless_youtube/index.html",
            formats=VIDEO_FORMATS,
            tones=TONES,
            script=script,
            submitted_topic=request.form.get("topic", ""),
            selected_format="short",
            selected_tone=request.form.get("tone", "documentary"),
            rendered_video_url=video_url,
            rendered_title=str(plan.get("title") or "Your Afrigen Short")[:100],
        )
    except Exception:
        logger.exception("Faceless YouTube Short rendering failed")
        flash(
            "The Short could not be rendered. No video-generation credits were charged; please try again.",
            "danger",
        )
        return render_template(
            "main/faceless_youtube/index.html",
            formats=VIDEO_FORMATS,
            tones=TONES,
            script=script,
            submitted_topic=request.form.get("topic", ""),
            selected_format="short",
            selected_tone=request.form.get("tone", "documentary"),
            rendered_video_url=None,
            rendered_title=None,
        )
    finally:
        for path in [audio_path, video_path, *scene_paths]:
            if path and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.warning("Could not remove temporary Faceless YouTube media file")


