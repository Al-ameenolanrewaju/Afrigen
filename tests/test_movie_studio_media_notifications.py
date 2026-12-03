import sys
from types import SimpleNamespace
from unittest.mock import patch

from app import app
from models import (
    db,
    MovieCharacter,
    MovieProject,
    MovieRenderJob,
    MovieScene,
    MovieShot,
    Notification,
    User,
)
from services.movie_studio import (
    generate_character_portrait_asset,
    generate_shot_video_clip,
    start_movie_render_job,
)


def setup_function():
    with app.app_context():
        db.drop_all()
        db.create_all()


def _project_with_user():
    user = User(
        username="movie_creator",
        email="movie-creator@example.test",
        password="pw",
        plan="director",
        credits=1000,
    )
    db.session.add(user)
    db.session.flush()
    project = MovieProject(user_id=user.id, title="The Afrigen Story", target_duration=5)
    db.session.add(project)
    db.session.commit()
    return user, project


def test_movie_studio_portrait_and_clip_success_create_notifications():
    with app.app_context():
        user, project = _project_with_user()
        character = MovieCharacter(
            project_id=project.id,
            name="Amara",
            role="Protagonist",
        )
        scene = MovieScene(project_id=project.id, scene_number=1)
        db.session.add_all([character, scene])
        db.session.commit()
        shot = MovieShot(
            scene_id=scene.id,
            project_id=project.id,
            shot_number=2,
            visual_prompt="A sunrise over the city",
        )
        db.session.add(shot)
        db.session.commit()
        user_id = user.id

        with patch("services.movie_studio.generate_image", return_value={
            "success": True,
            "image_url": "https://media.example.test/portrait.png",
        }), patch("services.movie_studio.generate_video", return_value={
            "success": True,
            "video_url": "https://media.example.test/clip.mp4",
        }):
            assert generate_character_portrait_asset(character.id)[0] is True
            assert generate_shot_video_clip(shot.id)[0] is True

        notifications = Notification.query.filter_by(user_id=user_id).all()
        assert [item.title for item in notifications] == [
            "Your character portrait is ready",
            "Your video clip is ready",
        ]
        assert all(item.type == "success" for item in notifications)


def test_movie_studio_render_is_queued_for_external_worker():
    with app.app_context():
        user, project = _project_with_user()
        scene = MovieScene(project_id=project.id, scene_number=1)
        db.session.add(scene)
        db.session.flush()
        db.session.add(MovieShot(
            scene_id=scene.id,
            project_id=project.id,
            shot_number=1,
            visual_prompt="A sunrise over the city",
            video_url="https://media.example.test/clip.mp4",
            status="completed",
        ))
        db.session.commit()

        ok, job_id = start_movie_render_job(project.id, user.id, app_instance=app)

        assert ok is True
        job = db.session.get(MovieRenderJob, job_id)
        assert job.status == "pending"
        assert job.progress == 0
        assert Notification.query.filter_by(user_id=user.id).count() == 0


def test_movie_render_worker_completes_queued_job_without_generation_calls(monkeypatch):
    with app.app_context():
        user, project = _project_with_user()
        scene = MovieScene(project_id=project.id, scene_number=1)
        db.session.add(scene)
        db.session.flush()
        db.session.add(MovieShot(
            scene_id=scene.id,
            project_id=project.id,
            shot_number=1,
            visual_prompt="A sunrise over the city",
            video_url="https://media.example.test/clip.mp4",
            status="completed",
        ))
        job = MovieRenderJob(
            project_id=project.id,
            user_id=user.id,
            status="pending",
            progress=0,
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id
        user_id = user.id

        class FakeResponse:
            def raise_for_status(self):
                return None

            def iter_content(self, chunk_size):
                yield b"source clip"

        def fake_run(command, **_kwargs):
            with open(command[-1], "wb") as output_file:
                output_file.write(b"rendered video")
            return SimpleNamespace(returncode=0, stderr="")

        monkeypatch.setattr(
            "services.movie_render_worker.requests.get",
            lambda *_args, **_kwargs: FakeResponse(),
        )
        monkeypatch.setattr("services.movie_render_worker.subprocess.run", fake_run)
        monkeypatch.setitem(
            sys.modules,
            "imageio_ffmpeg",
            SimpleNamespace(get_ffmpeg_exe=lambda: "ffmpeg"),
        )
        monkeypatch.setitem(
            sys.modules,
            "fal_client",
            SimpleNamespace(upload_file=lambda _path: "https://media.example.test/movie.mp4"),
        )

        from services.movie_render_worker import run_pending_movie_render_jobs
        assert run_pending_movie_render_jobs() is True

        db.session.expire_all()
        completed = db.session.get(MovieRenderJob, job_id)
        assert completed.status == "completed"
        assert completed.output_video_url == "https://media.example.test/movie.mp4"
        notification = Notification.query.filter_by(user_id=user_id).one()
        assert notification.title == "Your movie is ready"
        assert notification.type == "success"

def test_movie_master_render_requires_full_target_footage():
    from services.movie_studio import start_movie_render_job

    with app.app_context():
        user, project = _project_with_user()
        project.target_duration = 60
        db.session.commit()
        ok, message = start_movie_render_job(project.id, user.id, app_instance=app)
        assert ok is False
        assert "0 of 60 seconds" in message
        assert MovieRenderJob.query.count() == 0



def test_movie_render_worker_retries_transient_failure_with_backoff(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services.movie_render_worker import run_pending_movie_render_jobs

    with app.app_context():
        user, project = _project_with_user()
        scene = MovieScene(project_id=project.id, scene_number=1)
        db.session.add(scene)
        db.session.flush()
        db.session.add(MovieShot(
            scene_id=scene.id, project_id=project.id, shot_number=1,
            visual_prompt="A sunrise", video_url="https://media.example.test/clip.mp4",
            status="completed",
        ))
        job = MovieRenderJob(project_id=project.id, user_id=user.id, status="pending")
        db.session.add(job)
        db.session.commit()
        job_id = job.id

        monkeypatch.setattr(
            "services.movie_render_worker.requests.get",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("temporary download outage")),
        )
        assert run_pending_movie_render_jobs() is False

        db.session.expire_all()
        retried = db.session.get(MovieRenderJob, job_id)
        assert retried.status == "pending"
        assert retried.attempt_count == 1
        assert retried.next_retry_at is not None
        assert retried.next_retry_at > datetime.now(timezone.utc).replace(tzinfo=None)
        assert "temporary download outage" in retried.last_error


def test_movie_render_worker_recovers_stale_processing_job(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services.movie_render_worker import run_pending_movie_render_jobs

    with app.app_context():
        user, project = _project_with_user()
        job = MovieRenderJob(
            project_id=project.id, user_id=user.id, status="processing",
            attempt_count=1,
            started_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id

        assert run_pending_movie_render_jobs() is False
        db.session.expire_all()
        recovered = db.session.get(MovieRenderJob, job_id)
        assert recovered.status == "pending"
        assert recovered.next_retry_at is not None
        assert recovered.started_at is None
        assert "stopped before completing" in recovered.last_error


def test_movie_render_worker_stops_after_maximum_attempts():
    from datetime import datetime, timedelta, timezone
    from services.movie_render_worker import _recover_stale_jobs

    with app.app_context():
        user, project = _project_with_user()
        job = MovieRenderJob(
            project_id=project.id, user_id=user.id, status="processing",
            attempt_count=3,
            started_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id

        assert _recover_stale_jobs() == 1
        db.session.expire_all()
        failed = db.session.get(MovieRenderJob, job_id)
        assert failed.status == "failed"
        assert failed.next_retry_at is None
        assert failed.last_error
