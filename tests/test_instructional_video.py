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
    _build_practical_scene_prompt,
    _build_practical_scene_image_prompt,
    _script_requires_motion_demos,
    _saved_asset_satisfies_scene,
    produce_instructional_videos,
    reserve_approved_practical_scene_generation,
    persist_practical_scene_provider_submission,
    refund_practical_scene_preaccept_failure,
    trim_practical_scene_clip,
    _recover_approved_practical_scene_asset,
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



def test_practical_script_requires_motion_and_builds_action_prompt():
    parsed = parse_production_script(EDUMINDS_SAMPLE_SCRIPT)
    assert _script_requires_motion_demos(parsed) is True

    prompt = _build_practical_scene_prompt(
        parsed["scenes"][1],
        master_context=parsed["master_prompt"],
        course=parsed["course"],
        lesson=parsed["lesson"],
    )
    assert "Loosen both blade screws" in prompt
    assert "real adult instructor" in prompt
    assert "visibly perform that exact movement" in prompt
    assert "not a slideshow" in prompt


def test_worker_reuses_only_saved_motion_footage_for_practical_scenes():
    practical = {"requires_motion": True}
    diagram = {"requires_motion": False}

    assert _saved_asset_satisfies_scene(
        practical, {"url": "https://cdn.example.com/action.mp4", "kind": "video"}
    )
    assert not _saved_asset_satisfies_scene(
        practical, {"url": "https://cdn.example.com/still.jpg", "kind": "image"}
    )
    assert _saved_asset_satisfies_scene(
        diagram, {"url": "https://cdn.example.com/diagram.jpg", "kind": "image"}
    )
    assert not _saved_asset_satisfies_scene(
        diagram, {"url": "/static/temporary.jpg", "kind": "image"}
    )
    assert not _saved_asset_satisfies_scene(
        practical, {
            "url": "https://cdn.example.com/stock.mp4",
            "kind": "video",
            "source": "approved_stock",
        }
    )
    assert _saved_asset_satisfies_scene(
        practical, {
            "url": "https://cdn.example.com/stock.mp4",
            "kind": "video",
            "source": "approved_stock",
            "license": "Pixabay Content License",
            "source_url": "https://pixabay.com/videos/example/",
        }
    )


def test_practical_scene_image_prompt_describes_real_hands_on_closeup():
    parsed = parse_production_script(EDUMINDS_SAMPLE_SCRIPT)
    scene = parsed["scenes"][1]
    prompt = _build_practical_scene_image_prompt(
        scene,
        master_context=parsed["master_prompt"],
        course=parsed["course"],
        lesson=parsed["lesson"],
    )
    assert "Loosen both blade screws" in prompt
    assert "barber's real hands" in prompt
    assert "exact contact point visible" in prompt
    assert "16:9 landscape composition" in prompt
    assert "no text" in prompt.lower()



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
    assert "Course & Script-to-Video Studio" in heading_soup.get_text(" ", strip=True)

    parse_resp = client.post("/movie-studio/script-studio/parse", json={"script": EDUMINDS_SAMPLE_SCRIPT})
    assert parse_resp.status_code == 200
    parsed = parse_resp.get_json()["parsed"]
    assert len(parsed["scenes"]) == 3
    visual_plan = parse_resp.get_json()["visual_plan"]
    assert len(visual_plan["scenes"]) == 3
    assert visual_plan["requires_practical_visuals"] is True
    assert visual_plan["scenes"][1]["visual_type"] == "practical_demonstration"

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



def test_paid_scene_reservation_consumes_approval_and_credits_once():
    import json
    import time
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    with app.app_context():
        user = User(
            username="approval-owner",
            email="approval-owner@example.test",
            password="not-a-real-password",
            plan="director",
            credits=1000,
        )
        db.session.add(user)
        db.session.commit()

        estimated = estimate_fal_video_cost(KLING_T2V_MODEL, "5")
        approval = {
            "status": "approved",
            "approval_id": "test-approval-once",
            "approved_by": 999,
            "consumed": False,
            "job_id": 9876,
            "user_id": user.id,
            "scene_number": 2,
            "provider_model": KLING_T2V_MODEL,
            "duration_seconds": 5,
            "max_provider_cost_usd": 0.30,
            "expires_at": time.time() + 600,
        }
        job = UserContent(
            user_id=user.id,
            content_type="video",
            source="script_studio",
            status="failed",
            body="test job",
            content_metadata=json.dumps({
                "paid_scene_approvals": {"2": approval},
            }),
        )
        db.session.add(job)
        db.session.commit()
        approval["job_id"] = job.id
        job.content_metadata = json.dumps({
            "paid_scene_approvals": {"2": approval},
        })
        db.session.commit()

        before = user.credits
        reserved = reserve_approved_practical_scene_generation(job.id, 2)
        assert reserved["ok"] is True
        assert reserved["duration_seconds"] == 5
        assert reserved["trim_to_seconds"] == 2
        db.session.refresh(user)
        assert user.credits < before

        charged_balance = user.credits
        duplicate = reserve_approved_practical_scene_generation(job.id, 2)
        assert duplicate["ok"] is False
        db.session.refresh(user)
        assert user.credits == charged_balance

        refreshed_job = db.session.get(UserContent, job.id)
        stored = json.loads(refreshed_job.content_metadata)
        consumed = stored["paid_scene_approvals"]["2"]
        assert consumed["consumed"] is True
        assert consumed["billing_status"] == "charged"
        assert consumed["provider_status"] == "not_submitted"
        db.session.delete(refreshed_job)
        db.session.delete(user)
        db.session.commit()



def test_provider_acceptance_is_persisted_and_blocks_refund():
    import json
    import time
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    with app.app_context():
        user = User(
            username="accepted-owner", email="accepted-owner@example.test",
            password="x", plan="director", credits=1000,
        )
        db.session.add(user)
        db.session.commit()
        approval = {
            "status": "approved", "approval_id": "accepted-approval",
            "approved_by": 999, "consumed": False,
            "job_id": 0, "user_id": user.id, "scene_number": 1,
            "provider_model": KLING_T2V_MODEL, "duration_seconds": 5,
            "max_provider_cost_usd": 0.30, "expires_at": time.time() + 600,
        }
        job = UserContent(
            user_id=user.id, content_type="video", source="script_studio",
            status="processing", body="accepted request",
            content_metadata=json.dumps({"paid_scene_approvals": {"1": approval}}),
        )
        db.session.add(job)
        db.session.commit()
        approval.update({
            "job_id": job.id, "billing_status": "charged", "credit_cost": 8,
            "provider_status": "not_submitted",
        })
        job.content_metadata = json.dumps({"paid_scene_approvals": {"1": approval}})
        db.session.commit()

        saved = persist_practical_scene_provider_submission(
            job.id, 1, KLING_T2V_MODEL, "provider-request-abc"
        )
        assert saved["ok"] is True
        duplicate = persist_practical_scene_provider_submission(
            job.id, 1, KLING_T2V_MODEL, "provider-request-abc"
        )
        assert duplicate["duplicate_callback"] is True
        blocked = refund_practical_scene_preaccept_failure(
            job.id, 1, "submission_timeout"
        )
        assert blocked["ok"] is False
        assert "acceptance" in blocked["error"].lower()

        stored = json.loads(db.session.get(UserContent, job.id).content_metadata)
        record = stored["paid_scene_approvals"]["1"]
        assert record["provider_status"] == "accepted"
        assert record["provider_request_id"] == "provider-request-abc"
        db.session.delete(job)
        db.session.delete(user)
        db.session.commit()


def test_definitive_preaccept_failure_refunds_once():
    import json
    import time
    from services.video import KLING_T2V_MODEL

    with app.app_context():
        user = User(
            username="refund-owner", email="refund-owner@example.test",
            password="x", plan="director", credits=500,
        )
        db.session.add(user)
        db.session.commit()
        approval = {
            "status": "approved", "approval_id": "refund-approval",
            "approved_by": 999, "consumed": True,
            "job_id": 0, "user_id": user.id, "scene_number": 1,
            "provider_model": KLING_T2V_MODEL, "duration_seconds": 5,
            "max_provider_cost_usd": 0.30, "expires_at": time.time() + 600,
            "billing_status": "charged", "credit_cost": 8,
            "provider_status": "not_submitted",
        }
        job = UserContent(
            user_id=user.id, content_type="video", source="script_studio",
            status="processing", body="rejected request",
            content_metadata=json.dumps({"paid_scene_approvals": {"1": approval}}),
        )
        db.session.add(job)
        db.session.commit()
        approval["job_id"] = job.id
        job.content_metadata = json.dumps({"paid_scene_approvals": {"1": approval}})
        db.session.commit()
        before = user.credits

        first = refund_practical_scene_preaccept_failure(job.id, 1, "provider_rejected")
        assert first["ok"] is True
        db.session.refresh(user)
        refunded_balance = user.credits
        assert refunded_balance == before + 8

        second = refund_practical_scene_preaccept_failure(job.id, 1, "provider_rejected")
        assert second["ok"] is True
        assert second["already_refunded"] is True
        db.session.refresh(user)
        assert user.credits == refunded_balance
        db.session.delete(job)
        db.session.delete(user)
        db.session.commit()


def test_practical_scene_clip_is_trimmed_to_two_seconds():
    import imageio_ffmpeg
    from services.instructional_video import trim_practical_scene_clip, probe_media_duration

    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        source = os.path.join(tmp, "source.mp4")
        output = os.path.join(tmp, "trimmed.mp4")
        image = os.path.join(tmp, "source.jpg")
        Image.new("RGB", (640, 360), color=(40, 50, 60)).save(image)
        subprocess.run([
            ffmpeg, "-y", "-loop", "1", "-i", image, "-t", "5",
            "-vf", "fps=30", "-c:v", "libx264", "-pix_fmt", "yuv420p", source,
        ], capture_output=True, check=True, timeout=60)
        trim_practical_scene_clip(source, output, ffmpeg_exe=ffmpeg)
        duration = probe_media_duration(output, ffmpeg_exe=ffmpeg)
        assert 1.9 <= duration <= 2.1


def test_accepted_scene_recovery_waits_without_resubmitting_or_refunding():
    import json
    import time
    import sys
    from types import SimpleNamespace
    from unittest.mock import patch
    from services.video import KLING_T2V_MODEL

    with app.app_context():
        user = User(
            username="recovery-pending", email="recovery-pending@example.test",
            password="x", plan="director", credits=1000,
        )
        db.session.add(user)
        db.session.commit()
        approval = {
            "approval_id": "recovery-pending-approval",
            "billing_status": "charged", "credit_cost": 8,
            "provider_status": "accepted",
            "provider_request_id": "request-pending-123",
            "provider_model": KLING_T2V_MODEL,
            "recovery_required": True,
        }
        job = UserContent(
            user_id=user.id, content_type="video", source="script_studio",
            status="failed", body="recovery test",
            content_metadata=json.dumps({"paid_scene_approvals": {"1": approval}}),
        )
        db.session.add(job)
        db.session.commit()
        fake_fal = SimpleNamespace(
            status=lambda model, request_id: SimpleNamespace(status="IN_PROGRESS"),
            submit=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not submit")),
            result=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not fetch incomplete result")),
        )
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"fal_client": fake_fal}):
            result = _recover_approved_practical_scene_asset(job.id, 1, tmp)
        assert result["ok"] is False
        assert result["pending"] is True
        db.session.refresh(user)
        assert user.credits == 1000
        stored = json.loads(db.session.get(UserContent, job.id).content_metadata)
        assert stored["paid_scene_approvals"]["1"]["provider_request_id"] == "request-pending-123"
        db.session.delete(job)
        db.session.delete(user)
        db.session.commit()


def test_accepted_scene_recovery_downloads_and_persists_completed_result():
    import json
    import sys
    from types import SimpleNamespace
    from unittest.mock import patch
    from services.video import KLING_T2V_MODEL
    import services.instructional_video as instructional

    with app.app_context():
        user = User(
            username="recovery-complete", email="recovery-complete@example.test",
            password="x", plan="director", credits=1000,
        )
        db.session.add(user)
        db.session.commit()
        approval = {
            "approval_id": "recovery-complete-approval",
            "billing_status": "charged", "credit_cost": 8,
            "provider_status": "accepted",
            "provider_request_id": "request-complete-456",
            "provider_model": KLING_T2V_MODEL,
            "recovery_required": True,
        }
        job = UserContent(
            user_id=user.id, content_type="video", source="script_studio",
            status="failed", body="recovery test",
            content_metadata=json.dumps({"paid_scene_approvals": {"1": approval}}),
        )
        db.session.add(job)
        db.session.commit()
        fake_fal = SimpleNamespace(
            status=lambda model, request_id: SimpleNamespace(status="COMPLETED"),
            submit=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not submit")),
            result=lambda model, request_id: {"video": {"url": "https://provider.invalid/clip.mp4"}},
        )
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"fal_client": fake_fal}), \
             patch.object(instructional, "_download_scene_asset", return_value=os.path.join(tmp, "raw.mp4")) as download, \
             patch.object(instructional, "trim_practical_scene_clip") as trim, \
             patch.object(instructional, "_persist_scene_asset", return_value="https://storage.invalid/scene.mp4"):
            result = _recover_approved_practical_scene_asset(job.id, 1, tmp)
        assert result["ok"] is True
        assert result["recovered"] is True
        download.assert_called_once()
        trim.assert_called_once()
        stored = json.loads(db.session.get(UserContent, job.id).content_metadata)
        record = stored["paid_scene_approvals"]["1"]
        assert record["provider_status"] == "completed"
        assert stored["scene_assets"]["1"]["url"] == "https://storage.invalid/scene.mp4"
        db.session.delete(job)
        db.session.delete(user)
        db.session.commit()



def _make_admin_recovery_test_job(user, approval=None, scene_requires_motion=True):
    import json
    metadata = {
        "visual_plan": {
            "scenes": [{"scene_number": 1, "requires_motion": scene_requires_motion}]
        },
        "paid_scene_approvals": {"1": approval or {}},
    }
    job = UserContent(
        user_id=user.id, content_type="video", source="script_studio",
        status="failed", body="admin recovery route test",
        content_metadata=json.dumps(metadata),
    )
    db.session.add(job)
    db.session.commit()
    return job


def test_admin_recovery_endpoint_rejects_non_admin():
    user = User(
        username="regular-recovery-user", email="regular-recovery@example.test",
        password="x", plan="director",
    )
    with app.app_context():
        db.session.add(user)
        db.session.commit()
        user_id = user.id
        job = _make_admin_recovery_test_job(user)
        job_id = job.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True
    response = client.post(
        f"/movie-studio/script-studio/admin/jobs/{job_id}/scenes/1/recover",
        json={},
    )
    assert response.status_code == 403


def test_admin_recovery_endpoint_requires_charged_accepted_approval():
    user = User(
        username="admin-recovery-unapproved", email="oadedamola07@gmail.com",
        password="x", plan="director",
    )
    with app.app_context():
        db.session.add(user)
        db.session.commit()
        user_id = user.id
        job = _make_admin_recovery_test_job(user, {
            "billing_status": "reserved",
            "provider_status": "accepted",
            "provider_request_id": "request-not-charged",
            "provider_model": "model-id",
        })
        job_id = job.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True
    response = client.post(
        f"/movie-studio/script-studio/admin/jobs/{job_id}/scenes/1/recover",
        json={},
    )
    assert response.status_code == 409
    assert "charged" in response.get_json()["error"].lower()


def test_admin_recovery_endpoint_reconciles_existing_request_only():
    import json
    from unittest.mock import patch

    user = User(
        username="admin-recovery-approved", email="oadedamola07@gmail.com",
        password="x", plan="director",
    )
    approval = {
        "billing_status": "charged",
        "provider_status": "accepted",
        "provider_request_id": "request-existing-789",
        "provider_model": "model-existing",
    }
    with app.app_context():
        db.session.add(user)
        db.session.commit()
        user_id = user.id
        job = _make_admin_recovery_test_job(user, approval)
        job_id = job.id

    client = app.test_client()
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True

    with patch(
        "services.instructional_video._recover_approved_practical_scene_asset",
        return_value={
            "ok": True,
            "recovered": True,
            "path": "/tmp/recovered.mp4",
            "asset": {
                "url": "https://storage.example.test/recovered.mp4",
                "kind": "video",
                "source": "approved_generated_fallback",
            },
        },
    ) as recover:
        response = client.post(
            f"/movie-studio/script-studio/admin/jobs/{job_id}/scenes/1/recover",
            json={},
        )

    assert response.status_code == 200
    assert response.get_json()["status"] == "recovered"
    recover.assert_called_once()
    args, kwargs = recover.call_args
    assert args[:2] == (job_id, 1)



def test_completed_recovered_scene_restores_local_path_without_provider_call():
    import json
    from unittest.mock import patch
    from services.video import KLING_T2V_MODEL
    import services.instructional_video as instructional

    with app.app_context():
        user = User(
            username="recovery-already-saved",
            email="recovery-already-saved@example.test",
            password="x", plan="director", credits=1000,
        )
        db.session.add(user)
        db.session.commit()
        saved_asset = {
            "url": "https://storage.example.test/already-recovered.mp4",
            "kind": "video",
            "source": "approved_generated_fallback",
        }
        approval = {
            "billing_status": "charged",
            "provider_status": "completed",
            "provider_request_id": "request-already-completed",
            "provider_model": KLING_T2V_MODEL,
        }
        job = UserContent(
            user_id=user.id, content_type="video", source="script_studio",
            status="failed", body="already recovered",
            content_metadata=json.dumps({
                "paid_scene_approvals": {"1": approval},
                "scene_assets": {"1": saved_asset},
            }),
        )
        db.session.add(job)
        db.session.commit()

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                instructional,
                "_download_scene_asset",
                return_value=os.path.join(tmp, "restored.mp4"),
            ) as download:
                with patch.dict("sys.modules", {"fal_client": None}):
                    result = instructional._recover_approved_practical_scene_asset(
                        job.id, 1, tmp
                    )

        assert result["ok"] is True
        assert result["already_saved"] is True
        assert result["path"] == os.path.join(tmp, "recovered_practical_scene_1_2s.mp4")
        assert result["asset"] == saved_asset
        download.assert_called_once_with(
            saved_asset["url"], result["path"]
        )
        db.session.delete(job)
        db.session.delete(user)
        db.session.commit()



def test_production_worker_uses_recovered_practical_clip_in_final_master(monkeypatch, tmp_path):
    """A recovered moving clip must flow through scene rendering without provider submission."""
    import json
    import services.instructional_video as instructional

    with app.app_context():
        user = User(
            username="recovered-clip-worker",
            email="recovered-clip-worker@example.test",
            password="x",
            plan="director",
            credits=1000,
        )
        db.session.add(user)
        db.session.commit()

        saved_clip_url = "https://storage.example.test/recovered-scene-1.mp4"
        job = UserContent(
            user_id=user.id,
            content_type="video",
            source="script_studio",
            status="processing",
            body="Recovered practical scene worker test",
            content_metadata=json.dumps({
                "scene_assets": {
                    "1": {
                        "url": saved_clip_url,
                        "kind": "video",
                        "source": "approved_generated_fallback",
                    }
                }
            }),
        )
        db.session.add(job)
        db.session.commit()

        parsed_script = {
            "course": "Barbing & Modern Grooming",
            "lesson": "Blade calibration",
            "master_prompt": "Close-up barber training footage.",
            "scenes": [{
                "scene_number": 1,
                "title": "Blade calibration",
                "visual_direction": "Loosen both screws, align the moving blade, then tighten alternately.",
                "callout": "Keep the blades parallel.",
                "vo_en": "Loosen both screws, align the moving blade, and tighten alternately.",
                "planned_duration": 8,
            }],
        }
        downloaded = []
        rendered = []
        provider_calls = []

        def fake_download(url, destination):
            downloaded.append((url, destination))
            with open(destination, "wb") as handle:
                handle.write(b"recovered-video")
            return destination

        def fake_tts(text, voice="en-NG-AbeoNeural"):
            audio = tmp_path / "voice.mp3"
            audio.write_bytes(b"voice")
            return str(audio)

        def fake_render(**kwargs):
            rendered.append(kwargs)
            with open(kwargs["output_segment_path"], "wb") as handle:
                handle.write(b"rendered-segment")

        def fake_master(segment_paths, output_mp4, ffmpeg_exe, temp_dir):
            assert len(segment_paths) == 1
            with open(output_mp4, "wb") as handle:
                handle.write(b"master-video")

        monkeypatch.setattr(instructional, "_download_scene_asset", fake_download)
        monkeypatch.setattr(instructional, "_synthesize_tts_to_mp3", fake_tts)
        monkeypatch.setattr(instructional, "probe_media_duration", lambda *_args, **_kwargs: 4.0)
        monkeypatch.setattr(instructional, "render_broadcast_scene_segment", fake_render)
        monkeypatch.setattr(instructional, "master_broadcast_mp4", fake_master)
        monkeypatch.setattr(
            instructional, "_save_output_asset",
            lambda *_args, **_kwargs: "https://storage.example.test/final-master.mp4",
        )
        monkeypatch.setattr(
            instructional, "_generate_approved_practical_scene_asset",
            lambda **_kwargs: provider_calls.append("paid-generation") or {
                "ok": False, "error": "must not generate"
            },
        )

        result = instructional.produce_instructional_videos(
            user_id=user.id,
            parsed_script=parsed_script,
            language_mode="en",
            visual_mode="storyboard",
            job_content_id=job.id,
        )

        assert result["ok"] is True
        assert result["outputs"]["en"] == "https://storage.example.test/final-master.mp4"
        assert downloaded and downloaded[0][0] == saved_clip_url
        assert len(rendered) == 1
        assert rendered[0]["visual_path"] == downloaded[0][1]
        assert rendered[0]["is_video_visual"] is True
        assert provider_calls == []

        completed = db.session.get(UserContent, job.id)
        metadata = json.loads(completed.content_metadata or "{}")
        assert completed.status == "ready"
        assert metadata["outputs"]["en"] == "https://storage.example.test/final-master.mp4"
        assert metadata["scene_assets"]["1"]["url"] == saved_clip_url

        db.session.delete(job)
        db.session.delete(user)
        db.session.commit()


def test_camera_rotation_does_not_trigger_practical_motion_gate():
    scene = {
        "title": "Clipper Anatomy",
        "visual_direction": "Close-up rotating shot of a hair clipper with labelled callouts.",
        "vo_en": "Identify the body, motor housing, blade assembly and power switch.",
    }
    assert _script_requires_motion_demos({"scenes": [scene]}) is False


def test_physical_rotation_still_triggers_practical_motion_gate():
    scene = {
        "title": "Blade adjustment",
        "visual_direction": "Rotate the blade assembly by hand to align it.",
        "vo_en": "Demonstrate the adjustment.",
    }
    assert _script_requires_motion_demos({"scenes": [scene]}) is True


def test_script_studio_retry_requires_fresh_approval_for_each_missing_motion_scene():
    import json
    from unittest.mock import patch

    with app.app_context():
        admin = User(
            username="retry-approval-admin",
            email="retry-approval-admin@example.test",
            password="x",
            plan="director",
        )
        db.session.add(admin)
        db.session.commit()
        parent = UserContent(
            user_id=admin.id,
            content_type="video",
            source="script_studio",
            status="failed",
            body=EDUMINDS_SAMPLE_SCRIPT,
            content_metadata=json.dumps({
                "language_mode": "en",
                "visual_mode": "storyboard",
                "voice_id": "en-NG-AbeoNeural",
                "outputs": {},
            }),
        )
        db.session.add(parent)
        db.session.commit()
        parent_id = parent.id
        admin_id = admin.id
        before_count = UserContent.query.filter_by(source="script_studio").count()

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True
    with patch("routes.main.is_admin_user", return_value=True):
        response = client.post(f"/movie-studio/script-studio/admin/jobs/{parent_id}/retry")

    assert response.status_code == 409
    payload = response.get_json()
    assert payload["requires_admin_approval"] is True
    assert payload["missing_approval_scenes"]
    assert "No retry job was created" in payload["error"]
    with app.app_context():
        assert UserContent.query.filter_by(source="script_studio").count() == before_count
        db.session.delete(db.session.get(UserContent, parent_id))
        db.session.delete(db.session.get(User, admin.id))
        db.session.commit()


def test_script_studio_retry_rebinds_only_valid_unused_approvals_to_child_job():
    import json
    import time
    from unittest.mock import patch
    from services.visual_intelligence import build_visual_intelligence_plan
    from services.video import KLING_T2V_MODEL, estimate_fal_video_cost

    with app.app_context():
        admin = User(
            username="retry-transfer-admin",
            email="retry-transfer-admin@example.test",
            password="x",
            plan="director",
        )
        db.session.add(admin)
        db.session.commit()
        parsed = parse_production_script(EDUMINDS_SAMPLE_SCRIPT, user=admin, language_mode="en")
        plan = build_visual_intelligence_plan(parsed)
        motion_scenes = [
            item for item in plan["scenes"] if item.get("requires_motion")
        ]
        approvals = {}
        for scene in motion_scenes:
            number = int(scene["scene_number"])
            approvals[str(number)] = {
                "status": "approved",
                "approval_id": f"parent-approval-{number}",
                "approved_by": admin.id,
                "job_id": 9001,
                "user_id": admin.id,
                "scene_number": number,
                "provider_model": KLING_T2V_MODEL,
                "duration_seconds": 5,
                "max_provider_cost_usd": 0.30,
                "expires_at": time.time() + 1800,
                "consumed": False,
                "billing_status": "not_reserved",
            }
        parent = UserContent(
            user_id=admin.id,
            content_type="video",
            source="script_studio",
            status="failed",
            body=EDUMINDS_SAMPLE_SCRIPT,
            content_metadata=json.dumps({
                "language_mode": "en",
                "visual_mode": "storyboard",
                "voice_id": "en-NG-AbeoNeural",
                "outputs": {},
                "paid_scene_approvals": approvals,
            }),
        )
        db.session.add(parent)
        db.session.commit()
        parent_id = parent.id
        admin_id = admin.id
        parent_meta = json.loads(parent.content_metadata)
        for approval in parent_meta["paid_scene_approvals"].values():
            approval["job_id"] = parent_id
        parent.content_metadata = json.dumps(parent_meta)
        db.session.commit()

    client = app.test_client()
    with client.session_transaction() as session:
        session["_user_id"] = str(admin_id)
        session["_fresh"] = True
    with patch("routes.main.is_admin_user", return_value=True):
        response = client.post(f"/movie-studio/script-studio/admin/jobs/{parent_id}/retry")

    assert response.status_code == 202
    payload = response.get_json()
    child_id = payload["job_id"]
    assert child_id != parent_id
    with app.app_context():
        child = db.session.get(UserContent, child_id)
        child_meta = json.loads(child.content_metadata)
        transferred = child_meta["paid_scene_approvals"]
        assert set(transferred) == {str(item["scene_number"]) for item in motion_scenes}
        for scene_key, approval in transferred.items():
            assert approval["job_id"] == child_id
            assert approval["user_id"] == admin.id
            assert approval["consumed"] is False
            assert approval["billing_status"] == "not_reserved"
            assert approval["approval_id"] != f"parent-approval-{scene_key}"
            assert "provider_request_id" not in approval
        assert child_meta["retry_parent_id"] == parent_id
        parent = db.session.get(UserContent, parent_id)
        parent_meta = json.loads(parent.content_metadata)
        assert parent_meta["retry_child_id"] == child_id
        db.session.delete(child)
        db.session.delete(parent)
        db.session.delete(db.session.get(User, admin.id))
        db.session.commit()
