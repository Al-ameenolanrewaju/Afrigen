"""Tests for Course & Script-to-Video Studio (1080p Broadcast Mastering)."""
import os
import subprocess
import tempfile
from unittest.mock import patch

from PIL import Image

from app import app
from models import User, UserContent, db
from services.instructional_video import (
    master_broadcast_mp4,
    parse_production_script,
    render_broadcast_scene_segment,
    _storage_video_target_bitrate_kbps,
    _save_output_asset,
)

def test_script_studio_storage_upload_retries_transient_response(monkeypatch, tmp_path):
    from unittest.mock import Mock

    source = tmp_path / "lesson.mp4"
    source.write_bytes(b"valid-test-video-bytes")
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-test")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "generated-media")

    responses = []
    for status_code in (503, 200):
        response = Mock()
        response.status_code = status_code
        response.raise_for_status.return_value = None
        responses.append(response)

    with patch("services.instructional_video.requests.post", side_effect=responses) as upload, \
         patch("services.instructional_video.time.sleep"):
        result = _save_output_asset(str(source), "retry-test.mp4")

    assert result == "https://project.supabase.co/storage/v1/object/public/generated-media/instructional-videos/retry-test.mp4"
    assert upload.call_count == 2


def test_storage_delivery_error_is_recoverable_from_saved_scenes(monkeypatch, tmp_path):
    from services import instructional_video

    source = tmp_path / "oversized-master.mp4"
    source.write_bytes(b"master")
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-test")
    monkeypatch.setenv("SUPABASE_STORAGE_BUCKET", "generated-media")

    real_getsize = os.path.getsize
    monkeypatch.setattr(
        instructional_video.os.path,
        "getsize",
        lambda path: 41 * 1024 * 1024 if str(path) == str(source) else real_getsize(path),
    )
    monkeypatch.setattr(
        instructional_video,
        "_compress_mp4_for_storage",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("simulated compression failure")),
    )

    try:
        instructional_video._save_output_asset(str(source), "failed-upload.mp4")
        assert False, "Storage failure should be raised"
    except instructional_video.StorageDeliveryError as exc:
        assert exc.recoverable is True
        assert "simulated compression failure" in str(exc)


def test_storage_compression_falls_back_when_two_pass_second_pass_fails(monkeypatch, tmp_path):
    import imageio_ffmpeg
    from types import SimpleNamespace
    from services import instructional_video

    source = tmp_path / "large-master.mp4"
    source.write_bytes(b"master-video")
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if "-i" in command and command.index("-i") == 1 and len(command) == 3:
            return SimpleNamespace(returncode=1, stderr="Duration: 00:00:10.00")
        if "-pass" in command and command[command.index("-pass") + 1] == "1":
            return SimpleNamespace(returncode=0, stderr="")
        if "-pass" in command and command[command.index("-pass") + 1] == "2":
            return SimpleNamespace(returncode=1, stderr="x264 pass two failed\nConversion failed!")
        output_path = command[-1]
        with open(output_path, "wb") as output:
            output.write(b"compressed-1080p-video")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(imageio_ffmpeg, "get_ffmpeg_exe", lambda: "ffmpeg-test")
    monkeypatch.setattr(instructional_video.subprocess, "run", fake_run)

    compressed = instructional_video._compress_mp4_for_storage(str(source), 1024 * 1024)

    assert os.path.isfile(compressed)
    assert os.path.getsize(compressed) > 0
    assert source.read_bytes() == b"master-video"
    fallback_commands = [cmd for cmd in calls if "-pass" not in cmd]
    assert fallback_commands
    assert "-b:v" in fallback_commands[-1]
    assert "-movflags" in fallback_commands[-1]
    os.remove(compressed)


def test_storage_compression_fallback_encodes_valid_mp4_with_ffmpeg(monkeypatch, tmp_path):
    import imageio_ffmpeg
    from services import instructional_video

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    source = tmp_path / "source.mp4"
    subprocess.run(
        [
            ffmpeg_exe, "-y", "-f", "lavfi", "-i", "color=c=navy:s=640x360:d=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(source),
        ],
        check=True, capture_output=True,
    )

    real_run = subprocess.run
    def fail_only_second_pass(command, **kwargs):
        if "-pass" in command and command[command.index("-pass") + 1] == "2":
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="simulated pass 2 failure")
        return real_run(command, **kwargs)

    monkeypatch.setattr(instructional_video.subprocess, "run", fail_only_second_pass)
    output = instructional_video._compress_mp4_for_storage(str(source), 8 * 1024 * 1024)

    try:
        assert os.path.isfile(output)
        assert 0 < os.path.getsize(output) <= 8 * 1024 * 1024
        probe = real_run([ffmpeg_exe, "-i", output], capture_output=True, text=True)
        assert "1920x1080" in probe.stderr
        assert "Video: h264" in probe.stderr
        assert source.exists()
    finally:
        if os.path.isfile(output):
            os.remove(output)



def test_storage_compression_uses_720p_when_1080p_fallback_encoder_fails(monkeypatch, tmp_path):
    """A broken 1080p x264 pass must not prevent a deliverable lower-res master."""
    import imageio_ffmpeg
    from services import instructional_video

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    source = tmp_path / "source-720-fallback.mp4"
    subprocess.run(
        [
            ffmpeg_exe, "-y", "-f", "lavfi", "-i", "color=c=navy:s=640x360:d=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            str(source),
        ],
        check=True, capture_output=True,
    )

    real_run = subprocess.run

    def fail_1080p_upload_fallback(command, **kwargs):
        if "-pass" in command and command[command.index("-pass") + 1] == "2":
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="simulated x264 pass-two failure")
        if "-pass" not in command and any("scale=1920:1080" in str(arg) for arg in command):
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="simulated 1080p encoder failure")
        return real_run(command, **kwargs)

    monkeypatch.setattr(instructional_video.subprocess, "run", fail_1080p_upload_fallback)
    output = instructional_video._compress_mp4_for_storage(str(source), 8 * 1024 * 1024)

    try:
        assert os.path.isfile(output)
        assert 0 < os.path.getsize(output) <= 8 * 1024 * 1024
        probe = real_run([ffmpeg_exe, "-i", output], capture_output=True, text=True)
        assert "1280x720" in probe.stderr
        assert "Video: h264" in probe.stderr
        assert source.exists()
    finally:
        if os.path.isfile(output):
            os.remove(output)

def test_storage_video_bitrate_scales_with_duration_and_reserves_overhead():
    short_video_bitrate = _storage_video_target_bitrate_kbps(60)
    long_video_bitrate = _storage_video_target_bitrate_kbps(240)

    assert short_video_bitrate > long_video_bitrate
    assert long_video_bitrate >= 350
    assert _storage_video_target_bitrate_kbps(240) == long_video_bitrate


EDUMINDS_SAMPLE_SCRIPT = """====================================================================
EDUMINDS VOCATIONAL VIDEO PRODUCTION & VOICEOVER SCRIPT (LEADDE.AI)
Course: Barbing & Modern Grooming (Personal Services) — Week 3
Lesson: Week 3: Clipper Anatomy, Electromagnetic Motors & Guard Calibration
Format: 1920x1080 (1080p @ 30fps) | H.264 High Profile 4.1 (+faststart) | AAC Stereo 48kHz (-14 LUFS)
====================================================================

[VEO / AI VIDEO PROMPT]
High-definition 1080p technical barbing workshop video. Extreme macro shot of a master technician calibrating a gold zero-gap clipper blade to 0.4mm setback with a precision screwdriver, oiling the running teeth, and organizing numbered magnetic guards.

--------------------------------------------------------------------
SCENE 1 (00:00 - 04:00) — Macro Side-by-Side Motor Teardown & Comparison Shot
Visual Direction: Open-chassis comparison of an Electromagnetic vibrating armature clipper beside a high-torque Cordless Rotary motor clipper on a technician mat.
On-Screen Callout: MOTOR PHYSICS: Electromagnetic (7,200 SPM Speed) vs. Rotary (High-Torque Bulk)

[Voiceover - English (EN)]:
"Welcome to Week 3: Clipper Anatomy and Guard Calibration. Electromagnetic motors run at 7,200 strokes per minute for crisp dry tapering, while rotary motors deliver high torque that powers through thick 4C bulk without bogging down."

[Voiceover - Nigerian Pidgin (PCM)]:
"Welcome to Week 3: Clipper Engine and Blade Setting. Electromagnetic clipper dey vibrates fast-fast at 7,200 strokes per minute for clean dry shading, while rotary motor get heavy power wey dey clear thick 4C hair without slowing down."

--------------------------------------------------------------------
SCENE 2 (04:00 - 08:45) — Extreme Macro Blade Setback & Parallel Screw Torque Shot
Visual Direction: Macro lens showing the two rear housing screws loosened 1.5 turns, moving teeth set 0.3mm–0.5mm behind the static blade edge, and alternate screw tightening.
On-Screen Callout: SAFETY TOLERANCE: 0.3mm–0.5mm Parallel Setback + Inner-Wrist Glide Test

[Voiceover - English (EN)]:
"Loosen both blade screws 1.5 turns. Position the moving teeth 0.3 to 0.5 millimeters behind the stationary blade—never let the moving teeth overhang. Hold the blade flat, tighten the left and right screws alternately so the gap stays parallel, and test on your inner wrist."

[Voiceover - Nigerian Pidgin (PCM)]:
"Loose the two back screw small. Set the teeth wey dey move make e stay 0.3 to 0.5 millimeter behind the flat blade—make e never pass the flat blade front! Tighten the two screw small-small turn-by-turn make one side no bend, come test am for your wrist skin."

--------------------------------------------------------------------
SCENE 3 (08:45 - 12:45) — Taper Lever Travel & Power Screw Voltage Tuning Shot
Visual Direction: Instructor cycles the thumb taper lever from 0.5mm closed to 2.4mm open and adjusts the side power screw 1/4 turn counter-clockwise after chatter threshold.
On-Screen Callout: LEVER RANGE: 0.5mm (#000 Closed) → 2.4mm (#1/2 Open) + Power Screw Tuning

[Voiceover - English (EN)]:
"Your thumb taper lever shifts the cutting length from 0.5 millimeters closed to 2.4 millimeters open without any guard. When local power fluctuates, turn the side power screw clockwise until it chatters, then back it off a quarter turn for quiet maximum torque."

[Voiceover - Nigerian Pidgin (PCM)]:
"That taper lever for side dey change blade cut from 0.5mm when e close reach 2.4mm when e open without comb guard. If light current change, turn the power screw until e make loud noise, come turn am back quarter-turn make e sound smooth with full power."

--------------------------------------------------------------------
[SAFETY PROTOCOL SOP]
SOP-BARB-03: Disconnect power before loosening blade housing screws. Align moving cutting teeth 0.3mm–0.5mm behind the stationary guard blade edge with strictly parallel tines, and perform an inner-wrist glide test before client contact.
"""


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    with app.app_context():
        db.drop_all()
        db.create_all()


def test_parse_eduminds_vocational_script():
    parsed = parse_production_script(EDUMINDS_SAMPLE_SCRIPT)
    assert "Barbing & Modern Grooming" in parsed["course"]
    assert "Clipper Anatomy" in parsed["lesson"]
    assert "0.4mm setback" in parsed["master_prompt"]
    assert "SOP-BARB-03" in parsed["sop"]
    assert len(parsed["scenes"]) == 3

    s1, s2, s3 = parsed["scenes"]
    assert s1["scene_number"] == 1
    assert "MOTOR PHYSICS" in s1["callout"]
    assert "7,200 strokes per minute" in s1["vo_en"]
    assert "dey vibrates fast-fast" in s1["vo_pcm"]
    assert "0.3mm–0.5mm Parallel Setback" in s2["callout"]
    assert "LEVER RANGE: 0.5mm (#000 Closed)" in s3["callout"]


def test_ffmpeg_1080p_broadcast_mastering_real_binary():
    import imageio_ffmpeg

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        img_path = os.path.join(tmp, "scene.jpg")
        Image.new("RGB", (1280, 720), color=(24, 32, 48)).save(img_path)

        seg_path = os.path.join(tmp, "seg1.mp4")
        master_path = os.path.join(tmp, "master.mp4")

        render_broadcast_scene_segment(
            visual_path=img_path,
            audio_path=None,
            is_video_visual=False,
            callout_text="LEVER RANGE: 0.5mm (#000 Closed) -> 2.4mm (#1/2 Open) + Power Screw Tuning",
            header_badge="SCENE 3: Taper Lever & Tuning",
            duration_seconds=3.0,
            output_segment_path=seg_path,
            ffmpeg_exe=ffmpeg_exe,
            temp_dir=tmp,
            scene_index=1,
        )
        assert os.path.exists(seg_path)

        master_broadcast_mp4([seg_path], master_path, ffmpeg_exe=ffmpeg_exe, temp_dir=tmp)
        assert os.path.exists(master_path)
        assert os.path.getsize(master_path) > 10_000

        # Probe output stream info using ffmpeg -i
        probe = subprocess.run([ffmpeg_exe, "-i", master_path], capture_output=True, text=True)
        info = probe.stderr
        assert "1920x1080" in info
        assert "30 fps" in info
        # FFmpeg builds vary in whether stream probing prints the profile label.
        # The scene encoder explicitly sets High@4.1; verify the actual codec.
        assert "Video: h264" in info
        assert "48000 Hz" in info
        assert "stereo" in info
        assert "aac" in info


def test_script_studio_endpoints_and_dual_language_render(monkeypatch):
    with app.app_context():
        director = User(username="diruser", email="director@afrigen.com", password="x", plan="director")
        free_user = User(username="freeuser", email="free@afrigen.com", password="x", plan="free")
        db.session.add_all([director, free_user])
        db.session.commit()
        dir_id = director.id
        free_id = free_user.id

    client = app.test_client()

    # Non-director user gets locked view on GET and 403 on POST
    with client.session_transaction() as sess:
        sess["_user_id"] = str(free_id)
        sess["_fresh"] = True
    assert client.post("/movie-studio/script-studio/parse", json={"script": EDUMINDS_SAMPLE_SCRIPT}).status_code == 403

    # Director user can access Studio and parse script
    with client.session_transaction() as sess:
        sess["_user_id"] = str(dir_id)
        sess["_fresh"] = True

    page = client.get("/movie-studio/script-studio")
    assert page.status_code == 200
    from bs4 import BeautifulSoup
    heading_soup = BeautifulSoup(page.data, "html.parser")
    page_text = heading_soup.get_text(" ", strip=True)
    assert "Educational Studio" in page_text
    assert heading_soup.select_one("#educationalPrompt") is not None
    assert heading_soup.select_one("#educationalGenerateButton") is not None
    assert b"fetch('/movie-studio/script-studio/jobs/' + id" in page.data
    assert b"fetch('/script-studio/jobs/' + id" not in page.data
    assert heading_soup.select_one("#sceneEditor") is None

    parse_resp = client.post("/movie-studio/script-studio/parse", json={"script": EDUMINDS_SAMPLE_SCRIPT})
    assert parse_resp.status_code == 200
    parsed = parse_resp.get_json()["parsed"]
    assert len(parsed["scenes"]) == 3

    mock_result = {
        "ok": True,
        "outputs": {
            "en": "/static/uploads/instructional_videos/mock_en.mp4",
            "pcm": "/static/uploads/instructional_videos/mock_pcm.mp4",
        },
        "course": parsed["course"],
        "lesson": parsed["lesson"],
    }

    with patch("services.instructional_video.produce_instructional_videos", return_value=mock_result) as mock_prod:
        render_resp = client.post(
            "/movie-studio/script-studio/render",
            data={
                "script": EDUMINDS_SAMPLE_SCRIPT,
                "language_mode": "both",
                "visual_mode": "storyboard",
                "voice_id": "en-NG-AbeoNeural",
            },
            headers={"Accept": "application/json"},
        )
        assert render_resp.status_code == 200
        payload = render_resp.get_json()
        assert payload["ok"] is True
        assert "en" in payload["outputs"]
        assert "pcm" in payload["outputs"]
        assert mock_prod.call_count == 1



def test_script_studio_job_is_persisted_to_database_queue():
    with app.app_context():
        director = User(username="queued_director", email="queued-director@afrigen.com", password="x", plan="director")
        db.session.add(director)
        db.session.commit()
        from services.instructional_video import start_instructional_production_job
        ok, result = start_instructional_production_job(
            app_obj=app, user_id=director.id, raw_script=EDUMINDS_SAMPLE_SCRIPT,
            language_mode="both", visual_mode="storyboard", sync=False,
        )
        assert ok is True
        row = db.session.get(UserContent, result["job_id"])
        assert row.status == "queued"
        assert row.source == "script_studio"
        assert "Barbing & Modern Grooming" in row.body



def test_script_studio_stale_partial_assets_require_manual_recovery(monkeypatch):
    import json
    from datetime import datetime, timezone, timedelta
    from services import instructional_video

    with app.app_context():
        director = User(
            username="stale_queue_director",
            email="stale-queue-director@afrigen.com",
            password="x",
            plan="director",
        )
        db.session.add(director)
        db.session.commit()
        row = UserContent(
            user_id=director.id,
            content_type="video",
            title="Interrupted lesson",
            body=EDUMINDS_SAMPLE_SCRIPT,
            source="script_studio",
            status="processing",
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=30),
            content_metadata=json.dumps({
                "scenes_count": 3,
                "scene_assets": {
                    "1": {
                        "kind": "image",
                        "url": "https://storage.example.test/scene-1.jpg",
                    },
                },
            }),
        )
        db.session.add(row)
        db.session.commit()
        job_id = row.id

        monkeypatch.setattr(
            instructional_video,
            "produce_instructional_videos",
            lambda **_kwargs: (_ for _ in ()).throw(
                AssertionError("Partial-asset recovery must not start production.")
            ),
        )

        assert instructional_video.run_pending_instructional_video_jobs() is False
        db.session.expire_all()
        failed = db.session.get(UserContent, job_id)
        metadata = json.loads(failed.content_metadata or "{}")
        assert failed.status == "failed"
        assert metadata["recovery_required"] is True
        assert metadata["safe_to_retry"] is False
        assert "manual recovery required" in metadata["stage"].lower()


def test_script_studio_queue_worker_processes_queued_job_without_provider_calls(monkeypatch):
    """Exercise the DB queue handoff while isolating all media/provider work."""
    import json
    from models import Notification
    from services import instructional_video

    with app.app_context():
        director = User(
            username="queue_worker_director",
            email="queue-worker-director@afrigen.com",
            password="x",
            plan="director",
        )
        db.session.add(director)
        db.session.commit()
        director_id = director.id

        ok, result = instructional_video.start_instructional_production_job(
            app_obj=app,
            user_id=director_id,
            raw_script=EDUMINDS_SAMPLE_SCRIPT,
            language_mode="both",
            visual_mode="storyboard",
            sync=False,
        )
        assert ok is True
        job_id = result["job_id"]
        row = db.session.get(UserContent, job_id)
        assert row.status == "queued"

        calls = []

        def fake_produce(**kwargs):
            calls.append(kwargs)
            queued_row = db.session.get(UserContent, kwargs["job_content_id"])
            meta = json.loads(queued_row.content_metadata or "{}")
            meta.update({
                "progress": 100,
                "stage": "Broadcast master ready",
                "outputs": {
                    "en": "https://storage.example.test/master-en.mp4",
                    "pcm": "https://storage.example.test/master-pcm.mp4",
                },
            })
            queued_row.status = "ready"
            queued_row.file_url = meta["outputs"]["en"]
            queued_row.content_metadata = json.dumps(meta)
            db.session.add(Notification(
                user_id=kwargs["user_id"],
                title="Instructional Video Mastered (1080p)",
                message="Test lesson is ready (EN, PCM).",
                link="/movie-studio/script-studio",
                type="success",
            ))
            db.session.commit()
            return {
                "ok": True,
                "outputs": meta["outputs"],
                "course": "Barbing & Modern Grooming",
                "lesson": "Clipper Anatomy",
            }

        monkeypatch.setattr(
            instructional_video,
            "produce_instructional_videos",
            fake_produce,
        )

        assert instructional_video.run_pending_instructional_video_jobs() is True
        assert len(calls) == 1
        assert calls[0]["job_content_id"] == job_id
        assert calls[0]["user_id"] == director_id
        assert calls[0]["language_mode"] == "both"
        assert calls[0]["visual_mode"] == "storyboard"

        db.session.expire_all()
        completed = db.session.get(UserContent, job_id)
        metadata = json.loads(completed.content_metadata or "{}")
        assert completed.status == "ready"
        assert completed.file_url == "https://storage.example.test/master-en.mp4"
        assert metadata["progress"] == 100
        assert set(metadata["outputs"]) == {"en", "pcm"}
        notification = Notification.query.filter_by(
            user_id=director_id,
            title="Instructional Video Mastered (1080p)",
        ).one()
        assert notification.type == "success"


def test_script_studio_download_streams_mp4_as_attachment(monkeypatch):
    import json
    from unittest.mock import Mock

    with app.app_context():
        director = User(
            username="download_director",
            email="download-director@afrigen.com",
            password="x",
            plan="director",
        )
        db.session.add(director)
        db.session.commit()
        row = UserContent(
            user_id=director.id,
            content_type="video",
            title="Photosynthesis for Beginners",
            body="Test lesson",
            source="script_studio",
            status="ready",
            content_metadata=json.dumps({
                "outputs": {
                    "en": "https://project.supabase.co/storage/v1/object/public/videos/lesson-en.mp4"
                }
            }),
        )
        db.session.add(row)
        db.session.commit()
        director_id = director.id
        job_id = row.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(director_id)
        sess["_fresh"] = True

    upstream = Mock()
    upstream.headers = {"Content-Type": "video/mp4", "Content-Length": "11"}
    upstream.iter_content.return_value = [b"hello world"]
    upstream.raise_for_status.return_value = None
    upstream.close.return_value = None

    with patch("routes.movie_studio.requests.get", return_value=upstream) as get_media:
        response = client.get(f"/movie-studio/script-studio/jobs/{job_id}/download/en")

    assert response.status_code == 200
    assert response.mimetype == "video/mp4"
    assert response.headers["Content-Disposition"] == 'attachment; filename="Photosynthesis for Beginners-en.mp4"'
    assert response.data == b"hello world"
    get_media.assert_called_once_with(
        "https://project.supabase.co/storage/v1/object/public/videos/lesson-en.mp4",
        stream=True,
        timeout=(15, 180),
    )
    upstream.close.assert_called_once()


def test_script_studio_download_rejects_untrusted_language_path():
    import json

    with app.app_context():
        director = User(username="download_bad_lang", email="download-bad-lang@afrigen.com", password="x", plan="director")
        db.session.add(director)
        db.session.commit()
        director_id = director.id
        row = UserContent(
            user_id=director_id,
            content_type="video",
            title="Test lesson",
            body="Test lesson",
            source="script_studio",
            status="ready",
            content_metadata=json.dumps({"outputs": {"en": "https://project.supabase.co/video.mp4"}}),
        )
        db.session.add(row)
        db.session.commit()
        job_id = row.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(director_id)
        sess["_fresh"] = True

    response = client.get(f"/movie-studio/script-studio/jobs/{job_id}/download/%0d%0aInjected")
    assert response.status_code == 404


def test_hybrid_pipeline_creates_moving_videos_without_fal_or_still_images(monkeypatch):
    """Educational Studio must produce moving video per scene without spending Fal credits."""
    import json
    import shutil
    from services import instructional_video

    with app.app_context():
        director = User(username="hybrid_director", email="hybrid-director@afrigen.com", password="x", plan="director")
        db.session.add(director)
        db.session.commit()
        ok, info = instructional_video.start_instructional_production_job(
            app_obj=app,
            user_id=director.id,
            raw_script=EDUMINDS_SAMPLE_SCRIPT,
            language_mode="en",
            visual_mode="hybrid",
            target_duration_minutes=1,
            sync=False,
        )
        assert ok is True
        job_id = info["job_id"]

    # Ensure paid Fal and still-image Cloudflare generators are NEVER called.
    monkeypatch.setattr(
        instructional_video,
        "_generate_16_9_scene_video",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("FAL must not be called")),
    )
    monkeypatch.setattr(
        instructional_video,
        "_generate_16_9_scene_image",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("Still image fallback must not be called")),
    )

    # Scene 1 gets verified free stock footage; Scenes 2 & 3 use animated demonstration MP4s.
    import imageio_ffmpeg
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        sample_clip = os.path.join(tmp, "stock_clip.mp4")
        subprocess.run(
            [
                ffmpeg_exe, "-y", "-f", "lavfi", "-i", "color=c=navy:s=640x360:d=3",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", sample_clip,
            ],
            check=True, capture_output=True,
        )
        seen_queries = []

        def fake_stock_video(query, destination, ffmpeg_exe):
            seen_queries.append(query)
            if len(seen_queries) == 1:
                shutil.copyfile(sample_clip, destination)
                return {
                    "source": "pexels",
                    "title": "Motor teardown video",
                    "license": "Pexels License",
                    "source_page": "https://www.pexels.com/video/1/",
                }
            return None

        demo_calls = []

        def fake_demo(scene, destination, ffmpeg_exe, course="", lesson="", duration_seconds=10.0):
            demo_calls.append(scene["scene_number"])
            shutil.copyfile(sample_clip, destination)
            return {"mode": "mechanical_cutaway", "provider": "afrigen_motion_demo"}

        monkeypatch.setattr(instructional_video, "_research_free_scene_video", fake_stock_video)
        monkeypatch.setattr(instructional_video, "_generate_demonstration_scene_video", fake_demo)
        monkeypatch.setattr(instructional_video, "_persist_scene_asset", lambda path, s_num, is_vid: f"https://storage.example.test/scene_{s_num}.mp4" if is_vid else None)
        monkeypatch.setattr(instructional_video, "_save_output_asset", lambda local, fn: f"https://storage.example.test/{fn}")
        monkeypatch.setattr(instructional_video, "_synthesize_tts_to_mp3", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("skip")))

        # Replace TTS + probe with deterministic silent 26s clips per scene so 1-min duration passes cleanly.
        silent_wav = os.path.join(tmp, "silent.wav")
        subprocess.run(
            [ffmpeg_exe, "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "26", silent_wav],
            check=True, capture_output=True,
        )
        monkeypatch.setattr(instructional_video, "_synthesize_tts_to_mp3", lambda text, voice="en-NG-AbeoNeural": silent_wav)

        with app.app_context():
            assert instructional_video.run_pending_instructional_video_jobs() is True
            row = db.session.get(UserContent, job_id)
            meta = json.loads(row.content_metadata or "{}")
            assert row.status == "ready"
            assert demo_calls == [2, 3]
            assert meta["scene_assets"]["1"]["kind"] == "video"
            assert meta["scene_assets"]["1"]["source"] == "pexels"
            assert meta["scene_assets"]["2"]["kind"] == "video"
            assert meta["scene_assets"]["2"]["source"] == "afrigen_motion_demo"
            assert meta["scene_assets"]["3"]["kind"] == "video"
            assert meta["scene_assets"]["3"]["source"] == "afrigen_motion_demo"
            assert meta["outputs"]["en"].startswith("https://storage.example.test/")


def test_script_studio_rejects_paid_ai_video_mode():
    with app.app_context():
        director = User(username="no_fal_director", email="no-fal@afrigen.com", password="x", plan="director")
        db.session.add(director)
        db.session.commit()
        dir_id = director.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(dir_id)
        sess["_fresh"] = True

    resp = client.post(
        "/movie-studio/script-studio/render",
        data={
            "script": EDUMINDS_SAMPLE_SCRIPT,
            "language_mode": "en",
            "visual_mode": "ai_video",
            "voice_id": "en-NG-AbeoNeural",
        },
        headers={"Accept": "application/json"},
    )
    assert resp.status_code == 400
    assert resp.get_json()["ok"] is False


def test_trigger_educational_video_worker_dispatches_github_actions(monkeypatch):
    from unittest.mock import Mock
    from services import instructional_video

    monkeypatch.setenv("GITHUB_DISPATCH_TOKEN", "ghp_test_token")
    posted = []

    class ImmediateThread:
        def __init__(self, target=None, daemon=None):
            self._target = target

        def start(self):
            if self._target:
                self._target()

    def fake_post(url, json=None, headers=None, timeout=None):
        posted.append((url, json))
        resp = Mock()
        resp.status_code = 204
        return resp

    monkeypatch.setattr("threading.Thread", ImmediateThread)
    monkeypatch.setattr(instructional_video.requests, "post", fake_post)

    instructional_video._trigger_educational_video_worker(999)
    assert len(posted) == 1
    assert posted[0][0].endswith("/dispatches")
    assert posted[0][1]["event_type"] == "run_educational_video_queue"
    assert posted[0][1]["client_payload"]["job_id"] == 999
