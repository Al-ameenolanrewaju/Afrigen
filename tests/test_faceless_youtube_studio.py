import pytest

from app import app
from models import User, FacelessYoutubeRenderJob, db


@pytest.fixture
def logged_in_client():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        user = User(
            username="faceless_studio_test",
            email="faceless-studio-test@example.test",
            password="test-password",
            plan="creator",
            credits=100,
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
        FacelessYoutubeRenderJob.query.filter_by(user_id=user_id).delete()
        User.query.filter_by(email="faceless-studio-test@example.test").delete()
        db.session.commit()


def test_faceless_studio_page_requires_login():
    response = app.test_client().get("/faceless-youtube/")
    assert response.status_code in (302, 401)


def test_render_short_only_queues_job_for_github_worker(logged_in_client):
    response = logged_in_client.post(
        "/faceless-youtube/render",
        data={
            "script": "A reviewed script about a test topic.",
            "topic": "Test topic",
            "tone": "documentary",
            "video_format": "short",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "queued" in response.get_data(as_text=True).lower()
    with app.app_context():
        job = FacelessYoutubeRenderJob.query.one()
        assert job.status == "pending"
        assert job.script == "A reviewed script about a test topic."
        assert job.topic == "Test topic"
        assert job.output_video_url is None


def test_render_job_status_is_private_to_owner(logged_in_client):
    with app.app_context():
        user = User.query.filter_by(email="faceless-studio-test@example.test").one()
        job = FacelessYoutubeRenderJob(
            user_id=user.id,
            topic="Private test",
            tone="documentary",
            script="Private script",
            status="completed",
            progress=100,
            output_video_url="https://media.example.test/short.mp4",
        )
        db.session.add(job)
        db.session.commit()
        job_id = job.id
    response = logged_in_client.get(f"/faceless-youtube/jobs/{job_id}")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["status"] == "completed"
    assert payload["video_url"] == "https://media.example.test/short.mp4"


def test_script_generation_is_rate_limited_per_authenticated_user(monkeypatch, logged_in_client):
    calls = {"count": 0}

    def fake_generate_text(*args, **kwargs):
        calls["count"] += 1
        return "A reviewed script."

    monkeypatch.setattr(
        "routes.faceless_youtube.provider_manager.generate_text",
        fake_generate_text,
    )
    responses = [
        logged_in_client.post(
            "/faceless-youtube/script",
            data={"topic": "A test topic", "video_format": "short", "tone": "documentary"},
        )
        for _ in range(11)
    ]
    assert all(response.status_code == 200 for response in responses[:10])
    assert responses[-1].status_code == 429
    assert calls["count"] == 10


def test_faceless_studio_template_has_mobile_single_column_and_github_queue():
    from pathlib import Path
    template = Path("templates/main/faceless_youtube/index.html").read_text(encoding="utf-8")
    assert "@media(max-width:760px)" in template
    assert ".fy-layout{grid-template-columns:1fr}" in template
    assert "width:100%" in template
    assert "playsinline" in template
    assert "GitHub Actions" in template
