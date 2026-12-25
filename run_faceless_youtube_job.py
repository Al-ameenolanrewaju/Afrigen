"""GitHub Actions worker for durable Faceless YouTube Short renders.

This process runs on GitHub-hosted runners, never in the Render web process.
It claims one database job, renders with Cloudflare + Edge TTS + FFmpeg,
uploads the MP4 to Supabase Storage, and persists the result.
"""
import json
import logging
import os
import tempfile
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
MAX_ATTEMPTS = 3
STALE_MINUTES = 45


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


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
        user = job.user
        plan_text = provider_manager.generate_text(
            "AI Assistant",
            [
                {"role": "system", "content": (
                    "Convert the supplied original YouTube script into a production plan. "
                    "Return ONLY valid JSON with title, description, narration, scenes. "
                    + ("For a long-form 8–12 minute video, provide a complete 1,000–1,600 word narration and 10–14 distinct visual prompts in story order. "
                       if job.video_format == "long" else "For a Short, use concise narration and 3 to 5 visual prompts. ")
                    + "No markdown fences."
                )},
                {"role": "user", "content": job.script},
            ],
            user=user,
            max_tokens=6000 if job.video_format == "long" else 1800,
            temperature=0.35,
        )
        cleaned = plan_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        plan = json.loads(cleaned)
        narration = str(plan.get("narration") or "").strip()
        scenes = plan.get("scenes")
        min_scenes, max_scenes = (10, 14) if job.video_format == "long" else (3, 5)
        max_narration_chars = 24000 if job.video_format == "long" else 5000
        if not narration or len(narration) > max_narration_chars or not isinstance(scenes, list) or not min_scenes <= len(scenes) <= max_scenes:
            raise ValueError("The generated production plan was incomplete.")
        prompts = [str(item).strip()[:1200] for item in scenes if str(item).strip()]
        if len(prompts) < 3:
            raise ValueError("At least three visual prompts are required.")

        job.progress = 15
        db.session.commit()
        audio_path = generate_long_voiceover(narration) if job.video_format == "long" else generate_short_voiceover(narration)
        job.progress = 35
        db.session.commit()
        scene_paths = generate_short_scenes(prompts, aspect_ratio="16:9" if job.video_format == "long" else "9:16")
        if len(scene_paths) < 3:
            raise RuntimeError("Not enough scene images were generated.")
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
