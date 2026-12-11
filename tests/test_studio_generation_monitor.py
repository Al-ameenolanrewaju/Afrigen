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


def test_admin_can_delete_queued_educational_job_with_credit_refund(monkeypatch):
    import routes.main as main_routes
    from models import CreditLedger

    monkeypatch.setattr(main_routes, "ADMIN_EMAILS", {"admin@afrigen.com"})

    with app.app_context():
        admin = User(username="adminuser", email="admin@afrigen.com", password="x")
        learner = User(username="learner2", email="learner2@afrigen.com", password="x", plan="director", credits=5)
        db.session.add_all([admin, learner])
        db.session.commit()
        admin_id = admin.id
        learner_id = learner.id

        queued_job = UserContent(
            user_id=learner_id,
            content_type="video",
            title="Queued Lesson To Cancel",
            summary="Science",
            source="script_studio",
            status="queued",
            body="Course: Science\nLesson: Atoms\nSCENE 1 — Intro\n[Voiceover - English (EN)]:\n\"Atoms.\"\n",
            content_metadata=json.dumps({
                "progress": 0,
                "stage": "Queued for 1080p production...",
                "credit_cost": 15,
                "credit_charged": True,
                "credit_refunded": False,
            }),
        )
        ready_job = UserContent(
            user_id=learner_id,
            content_type="video",
            title="Ready Lesson",
            summary="Science",
            source="script_studio",
            status="ready",
            body="Course: Science\nLesson: Energy\nSCENE 1 — Intro\n[Voiceover - English (EN)]:\n\"Energy.\"\n",
            content_metadata=json.dumps({
                "progress": 100,
                "credit_cost": 10,
                "credit_charged": True,
                "credit_refunded": False,
            }),
        )
        db.session.add_all([queued_job, ready_job])
        db.session.commit()
        queued_id = queued_job.id
        ready_id = ready_job.id

    client = app.test_client()

    # Non-admin cannot delete
    with client.session_transaction() as sess:
        sess["_user_id"] = str(learner_id)
        sess["_fresh"] = True
    denied = client.post(
        f"/admin/studio-generation-monitor/{queued_id}/delete",
        headers={"Accept": "application/json"},
    )
    assert denied.status_code == 403

    # Admin deletes queued job -> deleted + credits refunded
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)
        sess["_fresh"] = True
    resp = client.post(
        f"/admin/studio-generation-monitor/{queued_id}/delete",
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 200
    payload = resp.get_json()
    assert payload["ok"] is True
    assert payload["refunded"] is True

    with app.app_context():
        assert db.session.get(UserContent, queued_id) is None
        updated_learner = db.session.get(User, learner_id)
        assert updated_learner.credits == 20  # 5 + 15 refunded
        ledger = CreditLedger.query.filter_by(user_id=learner_id).all()
        assert len(ledger) == 1
        assert ledger[0].delta == 15

    # Admin deletes ready job -> deleted WITHOUT refunding completed lesson credits
    resp_ready = client.post(
        f"/admin/studio-generation-monitor/{ready_id}/delete",
        headers={"Accept": "application/json"},
    )
    assert resp_ready.status_code == 200
    assert resp_ready.get_json()["refunded"] is False
    with app.app_context():
        assert db.session.get(UserContent, ready_id) is None
        assert db.session.get(User, learner_id).credits == 20


def test_educational_intelligence_monitor_includes_all_users_and_normalized_jobs(monkeypatch):
    import routes.main as main_routes
    from models import EduProject, EduProductionJob, EduMediaGenerationJob

    monkeypatch.setattr(main_routes, "ADMIN_EMAILS", {"admin@afrigen.com"})
    with app.app_context():
        admin = User(username="adminuser", email="admin@afrigen.com", password="x")
        learner_one = User(username="learner_one", email="one@afrigen.com", password="x")
        learner_two = User(username="learner_two", email="two@afrigen.com", password="x")
        db.session.add_all([admin, learner_one, learner_two])
        db.session.commit()

        legacy = UserContent(
            user_id=learner_one.id, content_type="video", title="Legacy lesson",
            source="script_studio", status="ready", body="Legacy prompt",
            content_metadata=json.dumps({"outputs": {"en": "https://cdn.test/legacy.mp4"}}),
        )
        project = EduProject(
            user_id=learner_two.id, title="Normalized lesson",
            prompt="Explain photosynthesis", target_duration_minutes=2,
        )
        db.session.add_all([legacy, project])
        db.session.commit()

        production = EduProductionJob(
            project_id=project.id, user_id=learner_two.id,
            idempotency_key="admin-monitor-production-test",
            approved_snapshot_json=json.dumps({"prompt": "Explain photosynthesis"}),
            status="ready", outputs_json=json.dumps({"en": "https://cdn.test/final.mp4"}),
            error_message="stale FFmpeg failure from earlier attempt",
            credit_cost=20, credit_charged=True,
        )
        media = EduMediaGenerationJob(
            project_id=project.id, user_id=learner_two.id,
            scene_number=1, media_category="video", generation_mode="text_to_video",
            idempotency_key="admin-monitor-media-test", content_hash="a" * 64,
            status="completed", prompt="A leaf absorbing sunlight",
            storage_url="https://cdn.test/scene.mp4",
        )
        db.session.add_all([production, media])
        db.session.commit()
        admin_id = admin.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(admin_id)
        sess["_fresh"] = True

    response = client.get("/admin/intelligence/educational-studio")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Legacy lesson" in html
    assert "Normalized lesson" in html
    assert "learner_one" in html
    assert "learner_two" in html
    assert "Final video production" in html
    assert "Scene media" in html
    assert "cdn.test/final.mp4" in html
    assert "cdn.test/scene.mp4" in html
    assert "Total generation records" in html
    assert "stale FFmpeg failure from earlier attempt" not in html
    assert "production-1" in html

    # The primary monitor URL must include the same cross-user normalized records.
    primary_response = client.get("/admin/studio-generation-monitor")
    assert primary_response.status_code == 200
    primary_html = primary_response.get_data(as_text=True)
    assert "Legacy lesson" in primary_html
    assert "Normalized lesson" in primary_html
    assert "learner_one" in primary_html
    assert "learner_two" in primary_html
    assert "Final video production" in primary_html
    assert "Scene media generation" in primary_html
    assert "cdn.test/final.mp4" in primary_html
    assert "cdn.test/scene.mp4" in primary_html
    assert "Production #1" in primary_html
    assert "stale FFmpeg failure from earlier attempt" not in primary_html
