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
    produce_instructional_videos,
)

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


def test_storyboard_image_motion_varies_by_scene_without_provider_calls(tmp_path, monkeypatch):
    """Still-image scenes receive different Ken Burns movement per scene."""
    from types import SimpleNamespace

    image_path = tmp_path / "visual.jpg"
    Image.new("RGB", (1280, 720), (30, 60, 90)).save(image_path)
    captured = []

    def fake_run(command, **_kwargs):
        captured.append(command)
        (tmp_path / command[-1]).write_bytes(b"mock-mp4")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr("services.instructional_video.subprocess.run", fake_run)
    for scene_number in range(1, 5):
        render_broadcast_scene_segment(
            visual_path=str(image_path),
            audio_path=None,
            is_video_visual=False,
            callout_text="",
            header_badge="",
            duration_seconds=3,
            output_segment_path=str(tmp_path / f"scene-{scene_number}.mp4"),
            ffmpeg_exe="ffmpeg",
            temp_dir=str(tmp_path),
            scene_index=scene_number,
        )

    filters = [command[command.index("-vf") + 1] for command in captured]
    assert len(set(filters)) == 4
    assert all("zoompan=" in value for value in filters)


def test_missing_still_fails_safely_without_calling_image_provider(monkeypatch):
    """A missing visual must not trigger paid image generation."""
    from services import instructional_video

    monkeypatch.setattr(instructional_video, "_research_free_scene_image", lambda *_args: None)
    provider_calls = []
    monkeypatch.setattr(
        instructional_video,
        "_generate_16_9_scene_image",
        lambda *_args: provider_calls.append("called"),
    )

    script = {
        "course": "Solar Energy",
        "lesson": "How solar panels work",
        "master_prompt": "Explain photovoltaic electricity generation",
        "scenes": [{
            "scene_number": 1,
            "title": "Solar panels",
            "visual_direction": "Solar panels generating electricity",
            "callout": "Sunlight becomes electrical energy",
            "vo_en": "Solar panels convert sunlight into electricity.",
            "vo_pcm": "",
        }],
    }

    try:
        produce_instructional_videos(
            user_id=1,
            parsed_script=script,
            language_mode="en",
            visual_mode="storyboard",
        )
        assert False, "Expected the job to stop when no still image exists."
    except RuntimeError as exc:
        assert "no usable still image" in str(exc).lower()
    assert provider_calls == []


def test_script_studio_rejects_paid_video_mode_before_credit_charge():
    with app.app_context():
        director = User(
            username="image_motion_only_director",
            email="image-motion-only@afrigen.com",
            password="x",
            plan="director",
        )
        db.session.add(director)
        db.session.commit()
        user_id = director.id
        credits_before = int(director.credits or 0)

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True

    response = client.post(
        "/movie-studio/script-studio/generate",
        json={
            "prompt": "Explain how solar panels generate electricity.",
            "visual_mode": "ai_video",
            "language_mode": "en",
            "target_duration_minutes": 1,
        },
        headers={"Accept": "application/json"},
    )
    assert response.status_code == 400
    with app.app_context():
        director = db.session.get(User, user_id)
        assert int(director.credits or 0) == credits_before
