"""Tests for the Educational Studio admin generation monitor."""
import json
from datetime import datetime, timezone

from app import app
from models import Generation, User, UserContent, db


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_studio_generation_monitor_requires_admin_and_shows_educational_jobs(monkeypatch):
    import routes.main as main_routes
    monkeypatch.setattr(main_routes, "ADMIN_EMAILS", {"admin@afrigen.com"})

    with app.app_context():
        admin = User(username="adminuser", email="admin@afrigen.com", password="x")
        learner = User(username="learner1", email="learner1@afrigen.com", password="x", plan="director")
        db.session.add_all([admin, learner])
        db.session.commit()
        admin_id = admin.id
        learner_id = learner.id

        edu_ready = UserContent(
            user_id=learner_id,
            content_type="video",
            title="Solar Inverter Setup (1080p Master)",
            summary="Renewable Energy",
            source="script_studio",
            status="ready",
            provider_used="afrigen_1080p_hybrid",
            file_url="https://project.supabase.co/storage/v1/object/public/generated-media/edu-en.mp4",
            body=(
                "Course: Renewable Energy\n"
                "Lesson: Solar Inverter Setup\n"
                "SCENE 1 — Battery Connection\n"
                "Visual Direction: Animated DC breaker wiring\n"
                "On-Screen Callout: 24V DC Polarity Check\n"
                "[Voiceover - English (EN)]:\n"
                "\"Verify positive and negative terminals before closing the breaker.\"\n"
            ),
            content_metadata=json.dumps({
                "progress": 100,
                "stage": "Broadcast master ready",
                "visual_mode": "hybrid",
                "language_mode": "en",
                "target_duration_minutes": 2,
                "credit_cost": 15,
                "credit_charged": True,
                "credit_refunded": False,
                "outputs": {
                    "en": "https://project.supabase.co/storage/v1/object/public/generated-media/edu-en.mp4",
                },
                "actual_durations": {"en": 135.4},
                "scene_assets": {
                    "1": {
                        "url": "https://project.supabase.co/storage/v1/object/public/generated-media/scene-1.mp4",
                        "kind": "video",
                        "source": "afrigen_motion_demo",
                        "demo": {"mode": "process_flow"},
                    }
                },
            }),
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        edu_failed = UserContent(
            user_id=learner_id,
            content_type="video",
            title="Broken Lesson Job",
            summary="Physics",
            source="script_studio",
            status="failed",
            provider_used="afrigen_1080p_hybrid",
            body="Course: Physics\nLesson: Optics\nSCENE 1 — Refraction\n[Voiceover - English (EN)]:\n\"Light bends.\"\n",
            content_metadata=json.dumps({
                "progress": 20,
                "stage": "Failed: Timeout",
                "error": "TTS synthesis timed out",
                "credit_cost": 10,
                "credit_charged": True,
                "credit_refunded": True,
                "credit_refund_reason": "Educational Studio interrupted job refund",
            }),
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        # Main Studio Generation row should NOT appear in the Educational Studio monitor.
        main_gen = Generation(
            user_id=learner_id,
            original_prompt="MAIN_STUDIO_ONLY_PROMPT_XYZ",
            refined_prompt="MAIN_STUDIO_ONLY_PROMPT_XYZ",
            generation_type="text",
            status="completed",
        )
        db.session.add_all([edu_ready, edu_failed, main_gen])
        db.session.commit()

    client = app.test_client()

    # Non-admin blocked
    with client.session_transaction() as sess:
        sess["_user_id"] = str(learner_id)
        sess["_fresh"] = True
    denied = client.get("/admin/studio-generation-monitor")
    assert denied.status_code in (302, 403)

    # Admin sees Educational Studio jobs, scenes, sources, outputs, errors, and not Create Studio rows
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)
        sess["_fresh"] = True

    resp = client.get("/admin/studio-generation-monitor")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert "Educational Studio Generation Monitor" in html
    assert "Solar Inverter Setup (1080p Master)" in html
    assert "afrigen_motion_demo" in html
    assert "process_flow" in html
    assert "Broken Lesson Job" in html
    assert "TTS synthesis timed out" in html
    assert "MAIN_STUDIO_ONLY_PROMPT_XYZ" not in html

    # Filter by status=failed
    failed_resp = client.get("/admin/studio-generation-monitor?status=failed")
    failed_html = failed_resp.get_data(as_text=True)
    assert "Broken Lesson Job" in failed_html
    assert "Solar Inverter Setup (1080p Master)" not in failed_html

    # Search by course/title
    search_resp = client.get("/admin/studio-generation-monitor?q=Inverter")
    search_html = search_resp.get_data(as_text=True)
    assert "Solar Inverter Setup (1080p Master)" in search_html
    assert "Broken Lesson Job" not in search_html
