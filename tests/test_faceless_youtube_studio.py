import json

import pytest

from app import app
from models import User, db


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
        User.query.filter_by(email="faceless-studio-test@example.test").delete()
        db.session.commit()


def test_faceless_studio_page_requires_login():
    response = app.test_client().get("/faceless-youtube/")
    assert response.status_code in (302, 401)


@pytest.mark.parametrize("scene_count", [3, 5])
def test_render_short_uses_existing_low_cost_pipeline(monkeypatch, logged_in_client, tmp_path, scene_count):
    audio = tmp_path / "voice.mp3"
    video = tmp_path / "short.mp4"
    scenes = [tmp_path / f"scene-{i}.jpg" for i in range(scene_count)]
    for path in [audio, video, *scenes]:
        path.write_bytes(b"test-media-content")

    plan = {
        "title": "A Short Test",
        "description": "A generated test Short",
        "narration": "A short narration for a test video.",
        "scenes": [f"Scene {i + 1}" for i in range(scene_count)],
    }
    monkeypatch.setattr(
        "routes.faceless_youtube.provider_manager.generate_text",
        lambda *args, **kwargs: json.dumps(plan),
    )
    monkeypatch.setattr(
        "services.youtube_automation.generate_short_voiceover",
        lambda narration: str(audio),
    )
    generated_prompts = {"count": 0}

    def fake_generate_scenes(prompts):
        generated_prompts["count"] = len(prompts)
        return [str(path) for path in scenes]

    monkeypatch.setattr(
        "services.youtube_automation.generate_short_scenes",
        fake_generate_scenes,
    )
    monkeypatch.setattr(
        "services.youtube_automation.render_short_video",
        lambda scene_paths, audio_path: str(video),
    )
    monkeypatch.setattr(
        "services.media_storage.upload_media_bytes_to_supabase",
        lambda stream, content_type, extension: "https://media.example.test/short.mp4",
    )

    response = logged_in_client.post(
        "/faceless-youtube/render",
        data={"script": "A reviewed script about a test topic."},
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "A Short Test" in html
    assert "https://media.example.test/short.mp4" in html
    assert "<video" in html
    assert "controls" in html
    assert generated_prompts["count"] == scene_count


def test_render_short_rejects_invalid_production_plan(monkeypatch, logged_in_client):
    monkeypatch.setattr(
        "routes.faceless_youtube.provider_manager.generate_text",
        lambda *args, **kwargs: '{"narration":"Missing scenes","scenes":[]}',
    )
    response = logged_in_client.post(
        "/faceless-youtube/render",
        data={"script": "A reviewed script."},
    )
    assert response.status_code == 200
    assert "could not be rendered" in response.get_data(as_text=True).lower()


def test_script_generation_is_rate_limited_per_authenticated_user(
    monkeypatch, logged_in_client
):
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



def test_faceless_studio_template_has_mobile_single_column_and_responsive_video():
    from pathlib import Path

    template = Path("templates/main/faceless_youtube/index.html").read_text(encoding="utf-8")
    assert "@media(max-width:760px)" in template
    assert ".fy-layout{grid-template-columns:1fr}" in template
    assert "width:100%" in template
    assert "playsinline" in template
