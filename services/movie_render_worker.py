"""External Movie Studio mastering worker with bounded retries and stale-job recovery.

This worker only downloads already-generated shot media, masters it with FFmpeg,
and uploads the finished file. It never calls AI generation providers.
"""
import logging
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import func, or_, update

from app import app
from models import db, MovieProject, MovieShot, MovieRenderJob

logger = logging.getLogger("afrigen.movie_ci")

MAX_ATTEMPTS = 3
STALE_JOB_MINUTES = 45
RETRY_BASE_MINUTES = 5
UPLOAD_ATTEMPTS = 3


def _utcnow():
    return datetime.now(timezone.utc)


def _schedule_failure(job, message):
    """Retry a failed attempt with bounded exponential backoff."""
    now = _utcnow()
    detail = (str(message) or "Movie rendering failed.")[:2000]
    job.last_error = detail
    job.error_message = detail
    job.started_at = None
    if (job.attempt_count or 0) < MAX_ATTEMPTS:
        delay_minutes = RETRY_BASE_MINUTES * (2 ** max(0, (job.attempt_count or 1) - 1))
        job.status = "pending"
        job.progress = 0
        job.next_retry_at = now + timedelta(minutes=delay_minutes)
        logger.warning(
            "Movie render job %s scheduled for retry %s/%s in %s minutes",
            job.id, job.attempt_count, MAX_ATTEMPTS, delay_minutes,
        )
    else:
        job.status = "failed"
        job.next_retry_at = None
        project = db.session.get(MovieProject, job.project_id)
        if project and project.user_id == job.user_id:
            project.status = "failed"
        logger.error("Movie render job %s exhausted %s attempts", job.id, MAX_ATTEMPTS)
    db.session.commit()


def _recover_stale_jobs():
    """Return interrupted processing jobs to the bounded retry lifecycle."""
    cutoff = _utcnow() - timedelta(minutes=STALE_JOB_MINUTES)
    stale_jobs = MovieRenderJob.query.filter(
        MovieRenderJob.status == "processing",
        or_(
            MovieRenderJob.started_at <= cutoff,
            (MovieRenderJob.started_at.is_(None) & (MovieRenderJob.created_at <= cutoff)),
        ),
    ).order_by(MovieRenderJob.created_at.asc()).limit(25).all()

    recovered = 0
    for job in stale_jobs:
        _schedule_failure(job, "Render worker stopped before completing this job.")
        recovered += 1
    if recovered:
        logger.warning("Recovered %s stale Movie Studio render job(s).", recovered)
    return recovered


def _claim_one_job():
    now = _utcnow()
    candidate = (
        MovieRenderJob.query
        .filter(
            MovieRenderJob.status.in_(("pending", "queued")),
            or_(MovieRenderJob.next_retry_at.is_(None), MovieRenderJob.next_retry_at <= now),
        )
        .order_by(MovieRenderJob.created_at.asc(), MovieRenderJob.id.asc())
        .first()
    )
    if not candidate:
        return None

    result = db.session.execute(
        update(MovieRenderJob)
        .where(
            MovieRenderJob.id == candidate.id,
            MovieRenderJob.status.in_(("pending", "queued")),
            or_(MovieRenderJob.next_retry_at.is_(None), MovieRenderJob.next_retry_at <= now),
        )
        .values(
            status="processing",
            progress=10,
            error_message=None,
            started_at=now,
            next_retry_at=None,
            attempt_count=func.coalesce(MovieRenderJob.attempt_count, 0) + 1,
        )
    )
    db.session.commit()
    return candidate.id if result.rowcount == 1 else None


def _upload_finished_movie(output_file, job_id):
    """Retry transient storage upload errors without repeating FFmpeg in this run."""
    import fal_client

    last_error = None
    for attempt in range(1, UPLOAD_ATTEMPTS + 1):
        try:
            uploaded_url = fal_client.upload_file(output_file)
            if uploaded_url:
                return uploaded_url
            raise RuntimeError("Storage provider returned no upload URL.")
        except Exception as exc:
            last_error = exc
            if attempt < UPLOAD_ATTEMPTS:
                time.sleep(attempt * 2)
    raise RuntimeError(f"Finished movie upload failed after {UPLOAD_ATTEMPTS} attempts: {last_error}")


def _render_job(job_id):
    job = db.session.get(MovieRenderJob, job_id)
    if not job:
        return False
    project = db.session.get(MovieProject, job.project_id)
    if not project or project.user_id != job.user_id:
        job.status = "failed"
        job.error_message = "Movie project is missing or no longer belongs to this user."
        job.last_error = job.error_message
        job.next_retry_at = None
        job.started_at = None
        db.session.commit()
        return False

    temp_dir = tempfile.mkdtemp(prefix="afrigen_movie_worker_")
    try:
        import imageio_ffmpeg
        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        shots = (
            MovieShot.query
            .filter_by(project_id=project.id, status="completed")
            .order_by(MovieShot.scene_id.asc(), MovieShot.order.asc())
            .all()
        )
        if not shots or any(not shot.video_url for shot in shots):
            raise RuntimeError("One or more completed movie shots are missing their video URL.")

        clip_paths = []
        for idx, shot in enumerate(shots):
            response = requests.get(shot.video_url, stream=True, timeout=(20, 180))
            response.raise_for_status()
            clip_path = os.path.join(temp_dir, f"clip_{idx:03d}.mp4")
            with open(clip_path, "wb") as output:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        output.write(chunk)
            if not os.path.isfile(clip_path) or os.path.getsize(clip_path) == 0:
                raise RuntimeError(f"Downloaded shot {shot.id} is empty.")
            clip_paths.append(clip_path)

        job.progress = 40
        db.session.commit()

        concat_file = os.path.join(temp_dir, "concat_list.txt")
        with open(concat_file, "w", encoding="utf-8") as handle:
            for path in clip_paths:
                safe_path = path.replace("\\", "/").replace("'", "'\\''")
                handle.write(f"file '{safe_path}'\\n")

        output_file = os.path.join(temp_dir, f"master_movie_{project.id}_{job.id}.mp4")
        job.progress = 60
        db.session.commit()

        command = [
            ffmpeg_exe, "-y", "-f", "concat", "-safe", "0",
            "-i", concat_file, "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-preset", "fast", "-crf", "20", output_file,
        ]
        process = subprocess.run(
            command, capture_output=True, text=True, timeout=1800, check=False
        )
        if process.returncode != 0 or not os.path.isfile(output_file) or os.path.getsize(output_file) == 0:
            logger.error(
                "Movie FFmpeg failed for job %s: %s",
                job_id, (process.stderr or "")[-4000:],
            )
            raise RuntimeError("Movie mastering failed. Please retry the render.")

        job.progress = 85
        db.session.commit()
        uploaded_url = _upload_finished_movie(output_file, job_id)

        project.final_video_url = uploaded_url
        project.status = "completed"
        job.status = "completed"
        job.progress = 100
        job.output_video_url = uploaded_url
        job.error_message = None
        job.last_error = None
        job.next_retry_at = None
        job.started_at = None
        job.completed_at = _utcnow()

        from services.generation_notifications import create_media_ready_notification
        create_media_ready_notification(
            job.user_id,
            "video",
            f"/movie-studio/projects/{project.id}",
            title="Your movie is ready",
            message=f"{project.title} has finished rendering.",
        )
        db.session.commit()
        logger.info("Movie render job %s completed", job_id)
        return True
    except Exception as exc:
        logger.exception("Movie render job %s failed", job_id)
        _schedule_failure(job, exc)
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        db.session.remove()


def run_pending_movie_render_jobs():
    """Recover stale work, then claim and process at most one due render job."""
    with app.app_context():
        _recover_stale_jobs()
        job_id = _claim_one_job()
        if not job_id:
            logger.info("No due Movie Studio render jobs.")
            return False
        return _render_job(job_id)
