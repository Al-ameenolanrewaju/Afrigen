"""External Movie Studio mastering worker.

Runs in GitHub Actions, not in the Render web process. It concatenates
already-generated shot videos and never calls AI generation providers.
"""
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone

import requests
from sqlalchemy import update

from app import app
from models import db, MovieProject, MovieShot, MovieRenderJob

logger = logging.getLogger("afrigen.movie_ci")


def _claim_one_job():
    candidate = (
        MovieRenderJob.query
        .filter(MovieRenderJob.status.in_(("pending", "queued")))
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
        )
        .values(status="processing", progress=10, error_message=None)
    )
    db.session.commit()
    return candidate.id if result.rowcount == 1 else None


def _set_failed(job, message):
    job.status = "failed"
    job.error_message = message[:2000]
    db.session.commit()


def _render_job(job_id):
    job = db.session.get(MovieRenderJob, job_id)
    if not job:
        return False
    project = db.session.get(MovieProject, job.project_id)
    if not project or project.user_id != job.user_id:
        _set_failed(job, "Movie project is missing or no longer belongs to this user.")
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
            if os.path.getsize(clip_path) == 0:
                raise RuntimeError(f"Downloaded shot {shot.id} is empty.")
            clip_paths.append(clip_path)

        job.progress = 40
        db.session.commit()

        concat_file = os.path.join(temp_dir, "concat_list.txt")
        with open(concat_file, "w", encoding="utf-8") as handle:
            for path in clip_paths:
                safe_path = path.replace("\\", "/").replace("'", "'\\''")
                handle.write(f"file '{safe_path}'\n")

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
        if process.returncode != 0 or not os.path.isfile(output_file):
            logger.error(
                "Movie FFmpeg failed for job %s: %s",
                job_id, (process.stderr or "")[-4000:],
            )
            raise RuntimeError("Movie mastering failed. Please retry the render.")

        job.progress = 85
        db.session.commit()

        # Existing FAL file upload is retained for durable output hosting.
        # This uploads the finished file; it does not request AI generation.
        import fal_client
        uploaded_url = fal_client.upload_file(output_file)
        if not uploaded_url:
            raise RuntimeError("The finished movie could not be uploaded.")

        project.final_video_url = uploaded_url
        project.status = "completed"
        job.status = "completed"
        job.progress = 100
        job.output_video_url = uploaded_url
        job.error_message = None
        job.completed_at = datetime.now(timezone.utc)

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
    except Exception:
        logger.exception("Movie render job %s failed", job_id)
        _set_failed(job, "Movie rendering failed. Please retry the render.")
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        db.session.remove()


def run_pending_movie_render_jobs():
    """Claim and process at most one queued Movie Studio mastering job."""
    with app.app_context():
        job_id = _claim_one_job()
        if not job_id:
            logger.info("No pending Movie Studio render jobs.")
            return False
        return _render_job(job_id)
