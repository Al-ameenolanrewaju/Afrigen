"""Tests for Admin YouTube Automation & Awareness Engine."""
import pytest
from unittest.mock import patch, MagicMock
from app import app
from models import db, User, ConnectedAccount, SocialPost, Notification
from services.youtube_automation import get_available_topics, VIRAL_AFRIGEN_STORIES


@pytest.fixture(autouse=True)
def setup_db():
    app.config["WTF_CSRF_ENABLED"] = False
    with app.app_context():
        db.create_all()
        yield
        db.session.rollback()


def _get_or_create_user(email, username, plan="free"):
    user = User.query.filter_by(email=email).first()
    if not user:
        user = User(
            email=email,
            username=username,
            password="testpassword",
            plan=plan,
        )
        db.session.add(user)
        db.session.commit()
    return user


def test_available_topics():
    """Verify built-in viral African story topics are defined."""
    topics = get_available_topics()
    assert len(topics) >= 4
    topic_ids = [t["id"] for t in topics]
    assert "mansa_musa" in topic_ids
    assert "queen_amina" in topic_ids
    assert "lagos_2050" in topic_ids


def test_non_admin_cannot_access_youtube_automation():
    """Verify regular non-admin user is blocked from YouTube automation dashboard."""
    with app.test_client() as client:
        with app.app_context():
            regular_user = _get_or_create_user("creator_yt@afrigen.com", "creator_yt", plan="creator")

            with client.session_transaction() as sess:
                sess['_user_id'] = str(regular_user.id)
                sess['_fresh'] = True

            with patch("routes.main.is_admin_user", return_value=False):
                # Try GET dashboard
                resp = client.get("/admin/youtube-automation", follow_redirects=False)
                assert resp.status_code in (302, 403)

                # Try POST trigger
                resp_run = client.post("/admin/youtube-automation/run", data={"action": "preview"}, follow_redirects=False)
                assert resp_run.status_code in (302, 403)


def test_admin_can_view_youtube_dashboard():
    """Verify admin can view the YouTube automation dashboard."""
    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("oadedamola07@gmail.com", "superadmin", plan="director")

            with client.session_transaction() as sess:
                sess['_user_id'] = str(admin_user.id)
                sess['_fresh'] = True

            with patch("routes.main.is_admin_user", return_value=True):
                resp = client.get("/admin/youtube-automation")
                assert resp.status_code == 200
                html = resp.get_data(as_text=True)
                assert "Autonomous YouTube Marketing Engine" in html
                assert "Afrigen Awareness" in html or "Awareness" in html


def test_admin_run_youtube_automation_pipeline_success():
    """Verify admin can trigger a zero-cost Short generation and record in SocialPost."""
    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("oadedamola07@gmail.com", "superadmin", plan="director")

            with client.session_transaction() as sess:
                sess['_user_id'] = str(admin_user.id)
                sess['_fresh'] = True

            mock_pipeline_result = {
                "ok": True,
                "topic": "mansa_musa",
                "title": "Mansa Musa's Golden Pilgrimage #Shorts",
                "description": "How Mansa Musa put Africa on the map. Created with Afrigen AI https://www.afrigen.com.ng",
                "video_url": "/static/uploads/youtube_shorts/mansa_musa_test.mp4",
                "video_id": "yt_mock_12345",
                "shorts_url": "https://youtube.com/shorts/yt_mock_12345",
                "uploaded": True,
            }

            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("services.youtube_automation.execute_youtube_automation_pipeline", return_value=mock_pipeline_result):

                resp = client.post(
                    "/admin/youtube-automation/run",
                    data={
                        "story_id": "mansa_musa",
                        "privacy_status": "public",
                        "action": "upload",
                    },
                    headers={"Accept": "application/json"}
                )

                assert resp.status_code == 200
                data = resp.get_json()
                assert data["ok"] is True
                assert data["video_id"] == "yt_mock_12345"
                assert "shorts/yt_mock_12345" in data["shorts_url"]

                # Check SocialPost entry was created
                latest_post = SocialPost.query.filter_by(user_id=admin_user.id, platform="youtube").order_by(SocialPost.created_at.desc()).first()
                assert latest_post is not None
                assert latest_post.status == "published"
                assert latest_post.remote_post_id == "yt_mock_12345"
                assert latest_post.idempotency_key.startswith("youtube:")
                assert "mansa_musa" in latest_post.creative_instructions

                # Check In-App Notification was created
                notif = Notification.query.filter_by(user_id=admin_user.id, type="success").filter(
                    Notification.title.ilike("%YouTube Short Published%")
                ).order_by(Notification.created_at.desc()).first()
                assert notif is not None
                assert "YouTube Short Published" in notif.title


def test_admin_run_youtube_automation_pipeline_failure():
    """Verify admin receives failure notifications when generation or upload fails."""
    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("oadedamola07@gmail.com", "superadmin", plan="director")

            with client.session_transaction() as sess:
                sess['_user_id'] = str(admin_user.id)
                sess['_fresh'] = True

            mock_failure_result = {
                "ok": False,
                "error": "Cloudflare rate limit exceeded on all clusters",
            }

            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("services.youtube_automation.execute_youtube_automation_pipeline", return_value=mock_failure_result):

                resp = client.post(
                    "/admin/youtube-automation/run",
                    data={
                        "story_id": "queen_amina",
                        "privacy_status": "public",
                        "action": "upload",
                    },
                    headers={"Accept": "application/json"}
                )

                assert resp.status_code == 400
                data = resp.get_json()
                assert data["ok"] is False

                # Check In-App Notification was created for failure
                notif = Notification.query.filter_by(user_id=admin_user.id, type="warning").filter(
                    Notification.title.ilike("%YouTube Autopilot%")
                ).order_by(Notification.created_at.desc()).first()
                assert notif is not None
                assert ("Failed" in notif.title or "Failure" in notif.title)
                assert "Cloudflare rate limit" in notif.message

def test_generate_short_scenes_calls_cloudflare_with_supported_arguments():
    """Cloudflare scenes fit within 720x1280 and are not upscaled beyond source resolution."""
    import os
    from io import BytesIO
    from PIL import Image
    from services.youtube_automation import generate_short_scenes

    import numpy as np
    calls_made = {"count": 0}

    def fake_generate_image(prompt, aspect_ratio="1:1"):
        calls_made["count"] += 1
        pixels = np.zeros((1024, 576, 3), dtype=np.uint8)
        pixels[:, :, 0] = np.arange(576, dtype=np.uint8)[None, :]
        pixels[:, :, 1] = (np.arange(1024, dtype=np.uint16) % 200)[:, None]
        pixels[:, :, 2] = (calls_made["count"] * 35) % 256
        image_buffer = BytesIO()
        Image.fromarray(pixels).save(image_buffer, format="PNG")
        return {"success": True, "image_bytes": image_buffer.getvalue()}

    with patch("services.cloudflare_ai.generate_cloudflare_image", side_effect=fake_generate_image) as generate:
        scenes = [f"scene-{index}" for index in range(1, 9)]
        paths = generate_short_scenes(scenes)

    try:
        assert len(paths) == 8
        calls = [call.kwargs for call in generate.call_args_list]
        assert len(calls) == 8
        for call, scene in zip(calls, scenes):
            assert call["prompt"].startswith(scene + ".")
            assert "text, letters, numbers" in call["prompt"]
            assert "computer interface" in call["prompt"]
            assert call["aspect_ratio"] == "9:16"
        for path in paths:
            with Image.open(path) as image:
                assert image.size == (576, 1024)
                assert image.format == "JPEG"
    finally:
        for path in paths:
            if os.path.exists(path):
                os.remove(path)

def test_render_short_video_uses_low_memory_ffmpeg_settings(tmp_path):
    """Render each scene once at 720x1280/15fps and stream-copy the final concat."""
    import os
    from services.youtube_automation import render_short_video

    scene = tmp_path / "scene.jpg"
    audio = tmp_path / "voice.mp3"
    from PIL import Image
    Image.new("RGB", (720, 1280), "navy").save(scene)
    audio.write_bytes(b"audio")
    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        output_path = cmd[-1]
        with open(output_path, "wb") as output:
            output.write(b"x" * 12000)
        return MagicMock(returncode=0, stderr="")

    with patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="ffmpeg"), \
         patch("services.youtube_automation.get_audio_duration", return_value=12.0), \
         patch("services.youtube_automation.subprocess.run", side_effect=fake_run):
        rendered = render_short_video([str(scene)], str(audio), narration="Readable captions should follow the spoken narration clearly.")

    try:
        assert os.path.getsize(rendered) > 10000
        assert len(commands) == 2  # one scene encode + final audio mux
        scene_command, mux_command = commands
        assert "-threads" in scene_command
        assert scene_command[scene_command.index("-threads") + 1] == "1"
        assert scene_command[scene_command.index("-preset") + 1] == "ultrafast"
        assert "s=720x1280:fps=15" in " ".join(scene_command)
        assert "drawtext" not in " ".join(scene_command)
        assert "drawtext" not in " ".join(scene_command)
        assert "-filter_complex_threads" in scene_command
        assert "-c:v" in mux_command
        assert mux_command[mux_command.index("-c:v") + 1] == "libx264"
        assert "-vf" in mux_command
        assert "crop=720:1280" in " ".join(mux_command)
        assert "subtitles=" not in " ".join(mux_command)
        assert "-c:a" in mux_command
    finally:
        if os.path.exists(rendered):
            os.remove(rendered)



def test_youtube_upload_survives_social_post_database_failure():
    """A DB disconnect after upload must not be reported as a failed video generation."""
    from sqlalchemy.exc import OperationalError

    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("oadedamola07@gmail.com", "superadmin", plan="director")
            with client.session_transaction() as sess:
                sess['_user_id'] = str(admin_user.id)
                sess['_fresh'] = True

            uploaded_result = {
                "ok": True,
                "topic": "lagos_2050",
                "title": "What Will Lagos Look Like in 2050?",
                "video_id": "yt_lagos_2050",
                "video_url": "https://youtu.be/yt_lagos_2050",
                "shorts_url": "https://www.youtube.com/shorts/yt_lagos_2050",
            }

            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("services.youtube_automation.execute_youtube_automation_pipeline", return_value=uploaded_result), \
                 patch("routes.main.db.session.commit", side_effect=OperationalError("INSERT", {}, Exception("SSL SYSCALL error: EOF detected"))), \
                 patch("services.youtube_automation.dispatch_youtube_automation_alert") as alert:
                response = client.post(
                    "/admin/youtube-automation/run",
                    data={"story_id": "lagos_2050", "action": "upload"},
                    headers={"Accept": "application/json"},
                )

            assert response.status_code == 202
            data = response.get_json()
            assert data["ok"] is True
            assert data["uploaded"] is True
            assert data["record_saved"] is False
            assert "Do not generate it again" in data["warning"]
            alert.assert_not_called()


def test_preview_is_saved_for_review_and_can_be_published_without_regeneration(tmp_path):
    """A rendered preview stays pending until the admin explicitly uploads it."""
    preview_file = tmp_path / "review-short.mp4"
    preview_file.write_bytes(b"test-video-bytes")

    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("youtube_review@afrigen.com", "youtube_review", plan="director")
            with client.session_transaction() as sess:
                sess["_user_id"] = str(admin_user.id)
                sess["_fresh"] = True

            preview_result = {
                "ok": True,
                "topic": "benin_city",
                "title": "The African City Built on Fractal Mathematics",
                "local_video_path": str(preview_file),
            }
            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("services.youtube_automation.execute_youtube_automation_pipeline", return_value=preview_result), \
                 patch("services.media_storage.upload_media_bytes_to_supabase", side_effect=lambda stream, **kwargs: (stream.read(), "https://project.supabase.co/storage/v1/object/public/generated-media/youtube/review-short.mp4")[1]) as store_preview:
                response = client.post(
                    "/admin/youtube-automation/run",
                    data={"story_id": "benin_city", "action": "preview"},
                    headers={"Accept": "application/json"},
                )

            assert response.status_code == 200
            post = SocialPost.query.filter_by(
                user_id=admin_user.id, platform="youtube", status="ready"
            ).order_by(SocialPost.created_at.desc()).first()
            assert post is not None
            assert post.media_url == "https://project.supabase.co/storage/v1/object/public/generated-media/youtube/review-short.mp4"
            store_preview.assert_called_once()
            assert store_preview.call_args.kwargs == {"content_type": "video/mp4", "extension": "mp4"}
            assert post.published_url is None
            assert post.published_at is None

            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("routes.main.requests.get") as fetch_preview:
                fetch_preview.return_value.iter_content.return_value = [b"test-video-bytes"]
                fetch_preview.return_value.raise_for_status.return_value = None
                fetch_preview.return_value.close.return_value = None
                preview_response = client.get(f"/admin/youtube-automation/preview/{post.id}")
            assert preview_response.status_code == 200
            assert preview_response.mimetype == "video/mp4"

            upload_result = {
                "ok": True,
                "video_id": "yt_reviewed_123",
                "url": "https://youtu.be/yt_reviewed_123",
                "shorts_url": "https://www.youtube.com/shorts/yt_reviewed_123",
            }
            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("routes.main.requests.get") as fetch_preview, \
                 patch("services.youtube_automation.upload_short_to_youtube", return_value=upload_result) as upload_preview, \
                 patch("services.youtube_automation.dispatch_youtube_automation_alert"):
                fetch_preview.return_value.iter_content.return_value = [b"test-video-bytes"]
                fetch_preview.return_value.raise_for_status.return_value = None
                fetch_preview.return_value.close.return_value = None
                publish_response = client.post(
                    f"/admin/youtube-automation/publish/{post.id}",
                    data={"privacy_status": "public"},
                    follow_redirects=False,
                )

            assert publish_response.status_code == 302
            assert upload_preview.call_count == 1
            db.session.refresh(post)
            assert post.status == "published"
            assert post.remote_post_id == "yt_reviewed_123"
            assert post.published_url == "https://www.youtube.com/shorts/yt_reviewed_123"
            assert post.published_at is not None
            # Keep the source MP4 available for the Facebook Reels and TikTok cross-post actions.
            assert post.media_url == "https://project.supabase.co/storage/v1/object/public/generated-media/youtube/review-short.mp4"


def test_preview_publish_lock_prevents_duplicate_youtube_upload():
    """An ambiguous prior upload is never retried automatically."""
    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("youtube_locked@afrigen.com", "youtube_locked", plan="director")
            with client.session_transaction() as sess:
                sess["_user_id"] = str(admin_user.id)
                sess["_fresh"] = True

            post = SocialPost(
                user_id=admin_user.id,
                platform="youtube",
                title="Upload outcome unknown",
                caption="Upload outcome unknown",
                status="publishing",
                media_url="https://project.supabase.co/storage/v1/object/public/generated-media/short.mp4",
                media_type="video",
            )
            db.session.add(post)
            db.session.commit()

            with patch("routes.main.is_admin_user", return_value=True), \
                 patch("services.youtube_automation.upload_short_to_youtube") as upload:
                response = client.post(
                    f"/admin/youtube-automation/publish/{post.id}",
                    data={"privacy_status": "public"},
                    follow_redirects=False,
                )

            assert response.status_code == 302
            upload.assert_not_called()
            db.session.refresh(post)
            assert post.status == "publishing"


def test_preview_publish_reconciliation_records_confirmed_video_without_upload():
    """An admin can reconcile a confirmed YouTube upload without uploading again."""
    with app.test_client() as client:
        with app.app_context():
            admin_user = _get_or_create_user("youtube_reconcile@afrigen.com", "youtube_reconcile", plan="director")
            with client.session_transaction() as sess:
                sess["_user_id"] = str(admin_user.id)
                sess["_fresh"] = True

            post = SocialPost(
                user_id=admin_user.id,
                platform="youtube",
                title="Already uploaded",
                caption="Already uploaded",
                status="publishing",
                media_url="https://project.supabase.co/storage/v1/object/public/generated-media/short.mp4",
                media_type="video",
            )
            db.session.add(post)
            db.session.commit()

            with patch("routes.main.is_admin_user", return_value=True):
                response = client.post(
                    f"/admin/youtube-automation/reconcile/{post.id}",
                    data={"video_id": "AbC123_xYz"},
                    follow_redirects=False,
                )

            assert response.status_code == 302
            db.session.refresh(post)
            assert post.status == "published"
            assert post.remote_post_id == "AbC123_xYz"
            assert post.published_url == "https://www.youtube.com/shorts/AbC123_xYz"
            assert post.published_at is not None
            # Reconciliation must also retain the source MP4 for remaining cross-post destinations.
            assert post.media_url == "https://project.supabase.co/storage/v1/object/public/generated-media/short.mp4"
