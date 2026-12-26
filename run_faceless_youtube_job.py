"""GitHub Actions worker for durable Faceless YouTube renders.

Claims one database job, generates a validated production plan, renders with
Cloudflare + Edge TTS + FFmpeg, uploads the MP4, and persists the result.
"""
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, update

os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["ENABLE_INSTRUCTIONAL_VIDEO_QUEUE"] = "false"

from app import app
from models import db, FacelessYoutubeRenderJob
from services.provider_manager import provider_manager
from services.youtube_automation import (
    generate_short_voiceover,
    generate_long_voiceover,
    generate_short_scenes,
    render_short_video,
)
from services.media_storage import upload_media_bytes_to_supabase

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
logger = logging.getLogger("afrigen.faceless_youtube.github_worker")
MAX_ATTEMPTS = 5
MAX_PLAN_GENERATIONS = 3
STALE_MINUTES = 45


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _extract_json_object(raw_text):
    """Extract one JSON object from model output, tolerating fences and prose."""
    text = str(raw_text or "").strip().lstrip("\ufeff")
    if not text:
        raise ValueError("The AI provider returned an empty production plan.")
    text = re.sub(r"^\s*```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```\s*$", "", text)
    decoder = json.JSONDecoder()
    start = text.find("{")
    if start < 0:
        raise ValueError("The AI provider did not return a JSON object.")
    try:
        value, _end = decoder.raw_decode(text[start:])
    except json.JSONDecodeError:
        # Some providers emit harmless trailing commas before closing braces.
        candidate = re.sub(r",\s*([}\]])", r"\1", text[start:])
        value, _end = decoder.raw_decode(candidate)
    if not isinstance(value, dict):
        raise ValueError("The generated production plan must be a JSON object.")
    return value


def _validate_plan(plan, video_format):
    if not isinstance(plan, dict):
        raise ValueError("The generated production plan must be an object.")
    narration = str(plan.get("narration") or "").strip()
    scenes = plan.get("scenes")
    min_scenes, max_scenes = (10, 14) if video_format == "long" else (8, 10)
    max_narration_chars = 24000 if video_format == "long" else 5000
    if not narration or len(narration) > max_narration_chars:
        raise ValueError("The generated narration was empty or exceeded the allowed length.")
    if not isinstance(scenes, list) or not min_scenes <= len(scenes) <= max_scenes:
        raise ValueError(f"The production plan requires {min_scenes}–{max_scenes} visual scenes.")
    prompts = [
        str(item.get("visual_prompt") or item.get("prompt") or item.get("description") or "").strip()[:1200]
        if isinstance(item, dict) else str(item).strip()[:1200]
        for item in scenes
    ]
    prompts = [prompt for prompt in prompts if prompt]
    if len(prompts) < min_scenes:
        raise ValueError("The production plan contains too few usable visual prompts.")
    normalized = [re.sub(r"[^a-z0-9]+", " ", prompt.lower()).strip() for prompt in prompts]
    if len(set(normalized)) < min_scenes:
        raise ValueError("The production plan repeats visual prompts; every scene must be distinct.")
    return narration, prompts


def generate_validated_plan(job):
    is_long = job.video_format == "long"
    scene_rule = (
        "For a long-form 8–12 minute video, provide a complete 1,000–1,600 word narration "
        "and 10–14 distinct visual prompts in story order."
        if is_long else
        "For a Short, use concise narration and 8 to 10 distinct visual prompts, one clear visual beat per moment in the narration."
    )
    last_error = None
    for attempt in range(1, MAX_PLAN_GENERATIONS + 1):
        repair = (
            ""
            if attempt == 1
            else f"\nYour previous response was invalid ({last_error}). Regenerate the COMPLETE plan. "
                 "Return strict JSON only: no markdown, no commentary, no trailing commas."
        )
        plan_text = provider_manager.generate_text(
            "AI Assistant",
            [
                {"role": "system", "content": (
                    "Convert the supplied original YouTube script into a production plan. "
                    "Return exactly one valid JSON object with string fields title, description, narration "
                    "and a scenes array of visual prompt strings. Escape quotes and newlines correctly. "
                    + scene_rule + " No markdown fences or text outside JSON."
                )},
                {"role": "user", "content": job.script + repair},
            ],
            user=job.user,
            max_tokens=6000 if is_long else 1800,
            temperature=0.2,
        )
        try:
            plan = _extract_json_object(plan_text)
            _validate_plan(plan, job.video_format)
            return plan
        except (ValueError, json.JSONDecodeError) as exc:
            last_error = str(exc)
            logger.warning(
                "Faceless YouTube job %s returned an invalid plan (generation %s/%s): %s",
                job.id, attempt, MAX_PLAN_GENERATIONS, last_error,
            )
    raise ValueError(f"Could not generate a valid production plan after {MAX_PLAN_GENERATIONS} attempts: {last_error}")


def claim_one_job():
    now = utcnow()
    stale = FacelessYoutubeRenderJob.query.filter(
        FacelessYoutubeRenderJob.status == "processing",
        FacelessYoutubeRenderJob.started_at <= now - timedelta(minutes=STALE_MINUTES),
    ).limit(20).all()
    for job in stale:
        job.status = "pending" if (job.attempt_count or 0) < MAX_ATTEMPTS else "failed"
        job.error_message = "Previous GitHub Actions worker stopped before completion."
        job.started_at = None
        job.next_retry_at = now + timedelta(minutes=5) if job.status == "pending" else None
    if stale:
        db.session.commit()

    candidate = (
        FacelessYoutubeRenderJob.query
        .filter(
            FacelessYoutubeRenderJob.status.in_(("pending", "queued")),
            or_(FacelessYoutubeRenderJob.next_retry_at.is_(None),
                FacelessYoutubeRenderJob.next_retry_at <= now),
        )
        .order_by(FacelessYoutubeRenderJob.created_at.asc(), FacelessYoutubeRenderJob.id.asc())
        .first()
    )
    if not candidate:
        return None
    result = db.session.execute(
        update(FacelessYoutubeRenderJob)
        .where(
            FacelessYoutubeRenderJob.id == candidate.id,
            FacelessYoutubeRenderJob.status.in_(("pending", "queued")),
            or_(FacelessYoutubeRenderJob.next_retry_at.is_(None),
                FacelessYoutubeRenderJob.next_retry_at <= now),
        )
        .values(
            status="processing",
            progress=5,
            started_at=now,
            next_retry_at=None,
            error_message=None,
            attempt_count=func.coalesce(FacelessYoutubeRenderJob.attempt_count, 0) + 1,
        )
    )
    db.session.commit()
    return candidate.id if result.rowcount == 1 else None


def render_job(job_id):
    job = db.session.get(FacelessYoutubeRenderJob, job_id)
    if not job:
        return False
    audio_path = None
    scene_paths = []
    video_path = None
    try:
        plan = generate_validated_plan(job)
        narration, prompts = _validate_plan(plan, job.video_format)

        job.progress = 15
        db.session.commit()
        audio_path = generate_long_voiceover(narration) if job.video_format == "long" else generate_short_voiceover(narration)
        job.progress = 35
        db.session.commit()
        scene_paths = generate_short_scenes(prompts, aspect_ratio="16:9" if job.video_format == "long" else "9:16")
        required_scenes = 10 if job.video_format == "long" else 8
        if len(scene_paths) < required_scenes:
            raise RuntimeError(
                f"Only {len(scene_paths)} scenes passed visual validation; "
                f"{required_scenes} are required. The render will not use fallback or repeated imagery."
            )
        job.progress = 65
        db.session.commit()
        video_path = render_short_video(scene_paths, audio_path, narration=narration, video_format=job.video_format)
        if not video_path or not os.path.isfile(video_path) or os.path.getsize(video_path) < 1024:
            raise RuntimeError("FFmpeg did not produce a valid MP4 file.")
        job.progress = 85
        db.session.commit()
        with open(video_path, "rb") as stream:
            video_url = upload_media_bytes_to_supabase(
                stream, content_type="video/mp4", extension="mp4"
            )
        job.status = "completed"
        job.progress = 100
        job.output_video_url = video_url
        job.title = str(plan.get("title") or ("Your Afrigen video" if job.video_format == "long" else "Your Afrigen Short"))[:200]
        job.error_message = None
        job.started_at = None
        job.completed_at = utcnow()
        job.next_retry_at = None
        db.session.commit()
        logger.info("Completed Faceless YouTube render job %s", job_id)
        return True
    except Exception as exc:
        logger.exception("Faceless YouTube render job %s failed", job_id)
        job.error_message = str(exc)[:2000]
        job.started_at = None
        if (job.attempt_count or 0) < MAX_ATTEMPTS:
            job.status = "pending"
            job.progress = 0
            job.next_retry_at = utcnow() + timedelta(minutes=5 * (2 ** max(0, job.attempt_count - 1)))
        else:
            job.status = "failed"
            job.next_retry_at = None
        db.session.commit()
        return False
    finally:
        for path in [audio_path, video_path, *scene_paths]:
            if path and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    logger.warning("Could not remove temporary render file")
        db.session.remove()


def main():
    with app.app_context():
        job_id = claim_one_job()
        if not job_id:
            logger.info("No due Faceless YouTube render jobs.")
            return
        render_job(job_id)


if __name__ == "__main__":
    main()
