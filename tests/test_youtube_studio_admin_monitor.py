import pytest
from unittest.mock import patch, MagicMock

from app import app
from models import db, User, FacelessYoutubeRenderJob


@pytest.fixture
def admin_client():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="yt_monitor_admin",
            email="oadedamola07@gmail.com",
            password="test-password",
            plan="director",
            credits=10,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    yield client
    with app.app_context():
        test_users = User.query.filter(User.email.in_([
            "yt-monitor-creator@example.test",
            "yt-retry-creator@example.test",
            "yt-retry-active@example.test",
        ])).all()
        test_user_ids = [user.id for user in test_users]
        if test_user_ids:
            FacelessYoutubeRenderJob.query.filter(FacelessYoutubeRenderJob.user_id.in_(test_user_ids)).delete(synchronize_session=False)
            User.query.filter(User.id.in_(test_user_ids)).delete(synchronize_session=False)
        User.query.filter_by(id=user_id).delete()
        db.session.commit()


def test_admin_monitor_lists_cross_creator_jobs_and_counts(admin_client):
    with app.app_context():
        creator = User(
            username="yt_monitor_creator",
            email="yt-monitor-creator@example.test",
            password="test-password",
            plan="creator",
            credits=10,
            youtube_studio_access=True,
        )
        db.session.add(creator)
        db.session.flush()
        db.session.add(FacelessYoutubeRenderJob(
            user_id=creator.id,
            topic="Monitor test video",
            tone="documentary",
            script="A monitor test script.",
            status="completed",
            progress=100,
        ))
        db.session.commit()

    response = admin_client.get("/faceless-youtube/admin/monitor")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "YouTube Studio Monitor" in html
    assert "Monitor test video" in html
    assert "All video jobs" in html


def test_non_admin_cannot_access_admin_monitor():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="yt_monitor_nonadmin",
            email="yt-monitor-nonadmin@example.test",
            password="test-password",
            plan="creator",
            credits=10,
            youtube_studio_access=True,
        )
        db.session.add(user)
        db.session.commit()
        user_id = user.id
    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(user_id)
        session["_fresh"] = True
    try:
        assert client.get("/faceless-youtube/admin/monitor").status_code == 403
    finally:
        with app.app_context():
            User.query.filter_by(id=user_id).delete()
            db.session.commit()


def test_admin_retry_reuses_failed_job_and_dispatches_worker(admin_client, monkeypatch):
    with app.app_context():
        creator = User(
            username="yt_retry_creator",
            email="yt-retry-creator@example.test",
            password="test-password",
            plan="creator",
            credits=10,
        )
        db.session.add(creator)
        db.session.flush()
        job = FacelessYoutubeRenderJob(
            user_id=creator.id,
            topic="Retry this video",
            tone="documentary",
            script="Keep this exact script.",
            status="failed",
            progress=35,
            attempt_count=1,
            error_message="Temporary rendering failure",
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id

    monkeypatch.setenv("AFRIGEN_GITHUB_ACTIONS_TOKEN", "test-token")
    response_mock = MagicMock()
    response_mock.__enter__.return_value.status = 204
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: response_mock)

    response = admin_client.post(f"/faceless-youtube/admin/monitor/jobs/{job_id}/retry")
    assert response.status_code == 302
    with app.app_context():
        job = db.session.get(FacelessYoutubeRenderJob, job_id)
        assert job.status == "pending"
        assert job.progress == 0
        assert job.attempt_count == 1
        assert job.error_message is None
        assert job.script == "Keep this exact script."
        assert FacelessYoutubeRenderJob.query.filter_by(user_id=job.user_id).count() == 1


def test_admin_retry_rejects_non_failed_job(admin_client):
    with app.app_context():
        creator = User(
            username="yt_retry_active",
            email="yt-retry-active@example.test",
            password="test-password",
            plan="creator",
            credits=10,
        )
        db.session.add(creator)
        db.session.flush()
        job = FacelessYoutubeRenderJob(
            user_id=creator.id,
            topic="Already processing",
            tone="documentary",
            script="Do not duplicate.",
            status="processing",
            progress=40,
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id
    response = admin_client.post(f"/faceless-youtube/admin/monitor/jobs/{job_id}/retry")
    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(FacelessYoutubeRenderJob, job_id).status == "processing"
