"""Comprehensive tests for Educational Video AI cost reduction, non-Kling FAL generation,
strict 2-category media policy, video validation, worker/scene recovery, and credit protection.
"""
import json
import os
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import imageio_ffmpeg
import pytest

from app import app
from models import (
    CreditLedger,
    EduAIUsageLog,
    EduMediaGenerationJob,
    EduProductionJob,
    EduProject,
    EduScene,
    User,
    UserContent,
    db,
)
from services.edu_editor import (
    calculate_fal_scene_credit_cost,
    estimate_educational_production_cost,
    approve_project_for_production,
    create_edu_project_from_script,
    generate_replacement_asset,
    submit_approved_project_for_production,
)
from services.educational_prompt import (
    EDUCATIONAL_EXPENSIVE_MODEL_DENYLIST,
    EDUCATIONAL_PRIMARY_MODEL,
    _select_educational_groq_models,
    generate_educational_script,
    regenerate_single_educational_scene,
)
from services.educational_video_gen import (
    EDU_FAL_PRIMARY_I2V_MODEL,
    EDU_FAL_PRIMARY_T2V_MODEL,
    EDU_FAL_SECONDARY_I2V_MODEL,
    EDU_FAL_SECONDARY_T2V_MODEL,
    EducationalVideoGenerationError,
    assert_allowed_educational_video_model,
    build_fal_video_arguments,
    classify_educational_scene_media,
    generate_educational_video_persistent,
    recover_pending_educational_media_jobs,
    validate_educational_video_file,
)
from services.instructional_video import run_pending_instructional_video_jobs


def setup_function():
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["TESTING"] = True
    app.config.pop("ENABLE_EDU_FAL_IN_TESTS", None)
    with app.app_context():
        db.drop_all()
        db.create_all()


def _make_moving_mp4(path: str, duration: float = 2.0) -> str:
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    subprocess.run(
        [
            ffmpeg_exe, "-y",
            "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=24:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
            "-movflags", "+faststart",
            path,
        ],
        check=True,
        capture_output=True,
    )
    return path


def _make_static_mp4(path: str, duration: float = 2.0) -> str:
    from PIL import Image
    import random

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    rng = random.Random(42)
    img = Image.new("RGB", (640, 360))
    # Textured static image so H.264 file size is >10KB while motion across frames is zero
    pixels = [(rng.randint(10, 240), rng.randint(10, 240), rng.randint(10, 240)) for _ in range(640 * 360)]
    img.putdata(pixels)
    png_path = path + ".png"
    img.save(png_path)
    try:
        subprocess.run(
            [
                ffmpeg_exe, "-y",
                "-loop", "1", "-framerate", "24", "-i", png_path, "-t", str(duration),
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
                path,
            ],
            check=True,
            capture_output=True,
        )
    finally:
        if os.path.exists(png_path):
            os.remove(png_path)
    return path


# ---------------------------------------------------------------------------
# 1. Language Model Cost Reduction & Isolation
# ---------------------------------------------------------------------------

def test_educational_llm_selects_cheap_model_without_affecting_other_services(monkeypatch):
    from services.provider_manager import GroqAdapter

    monkeypatch.delenv("EDUCATIONAL_SCRIPT_MODEL", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)

    real_adapter = GroqAdapter()
    monkeypatch.setattr(
        real_adapter,
        "_get_model_candidates",
        lambda preferred=(): [
            *(preferred or ()),
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "qwen/qwen3.8-27b",
        ],
    )

    edu_models = _select_educational_groq_models(real_adapter, EDUCATIONAL_PRIMARY_MODEL)
    assert edu_models == ["openai/gpt-oss-20b"]
    for forbidden in EDUCATIONAL_EXPENSIVE_MODEL_DENYLIST:
        assert forbidden not in edu_models

    # Other Afrigen services keep their original GroqAdapter defaults untouched
    other_adapter = GroqAdapter()
    fake_client = Mock()
    fake_client.models.list.return_value = Mock(data=[
        Mock(id="openai/gpt-oss-120b"),
        Mock(id="openai/gpt-oss-20b"),
        Mock(id="qwen/qwen3.8-27b"),
    ])
    other_models = other_adapter._get_model_candidates(client=fake_client)
    assert other_models[0] == "openai/gpt-oss-120b"


def test_educational_llm_logs_usage_and_single_scene_repair():
    with app.app_context():
        user = User(username="edu_llm_user", email="edullm@afrigen.com", password="x", plan="director", credits=50)
        db.session.add(user)
        db.session.commit()
        uid = user.id

        calls = []

        class StubAdapter:
            is_enabled = True

            def generate(self, messages, **kwargs):
                calls.append(kwargs.get("model"))
                return json.dumps({
                    "title": "Corrected Scene 2",
                    "media_type": "video",
                    "visual_direction": "Technician assembling a solar charge controller on a workbench.",
                    "callout": "MPPT Wiring Order",
                    "vo_en": "Connect the battery before connecting the solar panels.",
                    "vo_pcm": "Connect battery first before you connect solar panel.",
                })

        repaired = regenerate_single_educational_scene(
            scene_data={"title": "Scene 2", "visual_direction": "", "vo_en": ""},
            lesson_context={"course": "Solar Energy", "lesson": "Charge Controllers", "scene_number": 2},
            correction_note="Fill missing wiring steps.",
            adapter=StubAdapter(),
            language_mode="both",
            user_id=uid,
        )
        assert repaired["media_type"] == "video"
        assert "Connect the battery" in repaired["vo_en"]
        assert len(calls) == 1
        assert calls[0] == EDUCATIONAL_PRIMARY_MODEL

        log_row = EduAIUsageLog.query.filter_by(user_id=uid, task_type="scene_repair").first()
        assert log_row is not None
        assert log_row.model_id == EDUCATIONAL_PRIMARY_MODEL
        assert log_row.total_tokens > 0


# ---------------------------------------------------------------------------
# 2. Strict 2-Category Classification & Kling Prohibition
# ---------------------------------------------------------------------------

def test_strict_two_category_scene_classification():
    # Static equations, charts, diagrams -> image
    assert classify_educational_scene_media({
        "title": "Ohm's Law Formula",
        "visual_direction": "Clean mathematical equation V = I x R with labeled variables.",
    }) == "image"
    assert classify_educational_scene_media({
        "title": "Energy Comparison",
        "visual_direction": "Bar chart comparing solar vs diesel output across 12 months.",
    }) == "image"
    assert classify_educational_scene_media({
        "title": "Circuit Schematic",
        "visual_direction": "Labeled circuit diagram showing battery, resistor, and switch.",
    }) == "image"

    # Human activities, demonstrations, machinery, recreations -> video
    assert classify_educational_scene_media({
        "title": "Blade Alignment Demonstration",
        "visual_direction": "Master technician tightening clipper housing screws with a screwdriver.",
    }) == "video"
    assert classify_educational_scene_media({
        "title": "Turbine Operation",
        "visual_direction": "Hydroelectric turbine blades spinning rapidly inside water channel machinery.",
    }) == "video"
    assert classify_educational_scene_media({
        "title": "Historic Trade Market",
        "visual_direction": "Historical recreation of merchants trading spices along a busy coastal market.",
    }) == "video"


def test_kling_is_hard_blocked_and_h3_max_turbo_payload_is_valid():
    with pytest.raises(ValueError, match="Blocked video model"):
        assert_allowed_educational_video_model("fal-ai/kling-video/v1/standard/text-to-video")
    with pytest.raises(ValueError, match="Blocked video model"):
        assert_allowed_educational_video_model("fal-ai/kling-video/v3/pro/image-to-video")

    t2v_args = build_fal_video_arguments(
        EDU_FAL_PRIMARY_T2V_MODEL, prompt="Technician soldering circuit board", duration_seconds=5, aspect_ratio="16:9"
    )
    assert t2v_args["prompt_expansion_mode"] == "balanced"
    assert t2v_args["duration"] == 5
    assert t2v_args["resolution"] == "768P"
    assert "image_url" not in t2v_args

    i2v_args = build_fal_video_arguments(
        EDU_FAL_PRIMARY_I2V_MODEL,
        prompt="Animate the workshop scene",
        duration_seconds=5,
        aspect_ratio="16:9",
        image_url="https://example.supabase.co/storage/v1/object/public/generated-media/start.jpg",
    )
    assert i2v_args["image_url"].startswith("https://")


# ---------------------------------------------------------------------------
# 3. Video Validation (Rejects Static Images Disguised as Videos)
# ---------------------------------------------------------------------------

def test_video_validation_accepts_moving_video_and_rejects_static_image():
    with tempfile.TemporaryDirectory() as tmp:
        moving = _make_moving_mp4(os.path.join(tmp, "moving.mp4"), duration=2.0)
        static = _make_static_mp4(os.path.join(tmp, "static.mp4"), duration=2.0)

        res = validate_educational_video_file(moving, require_motion=True)
        assert res["valid"] is True
        assert res["codec"] == "h264"
        assert res["width"] == 640
        assert res["height"] == 360
        assert res["duration_seconds"] >= 1.5
        assert res["fps"] >= 20.0
        assert res["browser_compatible"] is True
        assert res["motion_mad"] > 0.8

        with pytest.raises(EducationalVideoGenerationError, match="no real motion"):
            validate_educational_video_file(static, require_motion=True)


# ---------------------------------------------------------------------------
# 4. FAL Retries, Timeout Preservation, Secondary Recovery & No Kling
# ---------------------------------------------------------------------------

def test_fal_rate_limit_fallback_and_worker_timeout_recovery(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        valid_mp4 = _make_moving_mp4(os.path.join(tmp, "valid_fal.mp4"), duration=2.0)
        with open(valid_mp4, "rb") as f:
            mp4_bytes = f.read()

        with app.app_context():
            user = User(username="fal_rec_user", email="falrec@afrigen.com", password="x", plan="director", credits=100)
            db.session.add(user)
            db.session.commit()
            uid = user.id

            # A. Primary hits 429 rate limits -> retries with backoff and falls back to secondary non-Kling model
            submitted_models = []

            def fake_submit_rate_limit(model, arguments=None, **kwargs):
                assert "kling" not in model.lower()
                submitted_models.append(model)
                if model == EDU_FAL_PRIMARY_T2V_MODEL:
                    raise RuntimeError("HTTP 429 Too Many Requests")
                return {"request_id": "req-wan-fallback-1"}

            monkeypatch.setattr("services.educational_video_gen.fal_client.submit", fake_submit_rate_limit)
            monkeypatch.setattr("services.educational_video_gen.fal_client.status", lambda m, r: {"status": "COMPLETED"})
            monkeypatch.setattr(
                "services.educational_video_gen.fal_client.result",
                lambda m, r: {"video": {"url": "https://fal.media/files/wan-output.mp4"}},
            )
            monkeypatch.setattr(
                "services.educational_video_gen._download_remote_video",
                lambda url, dest: open(dest, "wb").write(mp4_bytes) and dest,
            )

            res = generate_educational_video_persistent(
                user_id=uid,
                prompt="Technician wiring solar inverter",
                idempotency_key="idem-rate-limit-fallback",
                duration_seconds=5,
                max_attempts=3,
                retry_base_seconds=0.0,
                persist_to_supabase=False,
            )
            assert res["success"] is True
            assert res["model_id"] == EDU_FAL_SECONDARY_T2V_MODEL
            assert EDU_FAL_PRIMARY_T2V_MODEL in submitted_models
            assert EDU_FAL_SECONDARY_T2V_MODEL in submitted_models

            # Replaying the same idempotency_key reuses result without calling FAL submit again
            call_count_before = len(submitted_models)
            res_dup = generate_educational_video_persistent(
                user_id=uid,
                prompt="Technician wiring solar inverter",
                idempotency_key="idem-rate-limit-fallback",
                persist_to_supabase=False,
            )
            assert res_dup["reused"] is True
            assert len(submitted_models) == call_count_before

            # B. Timeout preserves provider_job_id, and worker recovery polls WITHOUT resubmitting
            timeout_submits = []

            def fake_submit_timeout(model, arguments=None, **kwargs):
                timeout_submits.append(model)
                return {"request_id": "req-timeout-active-99"}

            monkeypatch.setattr("services.educational_video_gen.fal_client.submit", fake_submit_timeout)
            monkeypatch.setattr("services.educational_video_gen.fal_client.status", lambda m, r: {"status": "IN_PROGRESS"})

            with pytest.raises(EducationalVideoGenerationError) as exc_info:
                generate_educational_video_persistent(
                    user_id=uid,
                    prompt="Mechanic inspecting diesel pump",
                    idempotency_key="idem-timeout-resume",
                    poll_timeout_seconds=0.1,
                    poll_interval_seconds=0.05,
                    retry_base_seconds=0.0,
                    persist_to_supabase=False,
                )
            assert exc_info.value.recoverable is True
            assert len(timeout_submits) == 1

            job = EduMediaGenerationJob.query.filter_by(idempotency_key="idem-timeout-resume").one()
            assert job.provider_job_id == "req-timeout-active-99"
            assert job.status == "pending_recovery"
            job.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            db.session.commit()

            # Worker restarts and FAL now returns COMPLETED -> recovers without calling submit()!
            monkeypatch.setattr("services.educational_video_gen.fal_client.status", lambda m, r: {"status": "COMPLETED"})
            monkeypatch.setattr(
                "services.educational_video_gen.fal_client.result",
                lambda m, r: {"video": {"url": "https://fal.media/files/recovered-99.mp4"}},
            )
            monkeypatch.setattr(
                "services.educational_video_gen.upload_and_verify_educational_video",
                lambda path, **kw: {"storage_url": "https://proj.supabase.co/storage/v1/object/public/generated-media/rec99.mp4", "content_type": "video/mp4", "range_supported": True},
            )
            monkeypatch.setenv("SUPABASE_URL", "https://proj.supabase.co")
            monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test-service-key")

            recovered = recover_pending_educational_media_jobs(limit=5)
            assert recovered == 1
            assert len(timeout_submits) == 1  # ZERO duplicate FAL submissions!
            db.session.expire_all()
            job_after = EduMediaGenerationJob.query.filter_by(idempotency_key="idem-timeout-resume").one()
            assert job_after.status == "completed"
            assert job_after.storage_url.endswith("rec99.mp4")


# ---------------------------------------------------------------------------
# 5. Scene-Level Recovery (Preserve Scenes 1-4, Recover Only Scene 5) & Credits
# ---------------------------------------------------------------------------

def test_scene_level_recovery_preserves_completed_scenes_and_protects_credits(monkeypatch):
    FIVE_SCENE_SCRIPT = """Course: Electrical Engineering
Lesson: Home Solar Installation

SCENE 1 — Solar Irradiance Chart
Visual Direction: Bar chart of daily solar irradiance levels across seasons.
On-Screen Callout: Solar Irradiance Data
[Voiceover - English (EN)]: "Sunlight intensity varies by season."

SCENE 2 — Panel Mounting Demonstration
Visual Direction: Technician mounting aluminum solar panel rails on a roof.
On-Screen Callout: Roof Mounting
[Voiceover - English (EN)]: "Secure the mounting rails firmly to the roof rafters."

SCENE 3 — Voltage Equation
Visual Direction: Clean mathematical equation P = V x I on dark board.
On-Screen Callout: Power Formula
[Voiceover - English (EN)]: "Electrical power equals voltage multiplied by current."

SCENE 4 — Inverter Wiring Demonstration
Visual Direction: Electrician tightening DC breaker terminals with an insulated screwdriver.
On-Screen Callout: DC Safety Breaker
[Voiceover - English (EN)]: "Tighten every DC terminal safely before energizing."

SCENE 5 — System Testing Walkthrough
Visual Direction: Engineer measuring live AC output on a digital multimeter in the workshop.
On-Screen Callout: Output Verification
[Voiceover - English (EN)]: "Verify steady AC output before connecting household loads."
"""
    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        valid_mp4 = _make_moving_mp4(os.path.join(tmp, "scene_clip.mp4"), duration=2.0)
        silent_wav = os.path.join(tmp, "silent.wav")
        subprocess.run(
            [ffmpeg_exe, "-y", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "2.5", silent_wav],
            check=True, capture_output=True,
        )
        from PIL import Image
        still_jpg = os.path.join(tmp, "still.jpg")
        Image.new("RGB", (640, 360), (20, 40, 80)).save(still_jpg)

        app.config["ENABLE_EDU_FAL_IN_TESTS"] = True
        monkeypatch.setenv("FAL_KEY", "test-fal-key")

        fal_calls_by_scene = []
        fail_scene_5 = {"flag": True}

        def fake_generate_fal(**kwargs):
            s_num = kwargs["scene_number"]
            fal_calls_by_scene.append(s_num)
            if s_num == 5 and fail_scene_5["flag"]:
                raise EducationalVideoGenerationError("Simulated Scene 5 FAL failure", recoverable=True)
            return {
                "success": True,
                "job_id": 100 + s_num,
                "provider_job_id": f"fal-req-{s_num}",
                "model_id": EDU_FAL_PRIMARY_T2V_MODEL,
                "video_url": f"https://storage.example.test/scene_{s_num}.mp4",
                "validation": {"valid": True},
                "estimated_cost_usd": 0.125,
                "reused": False,
            }

        monkeypatch.setattr("services.educational_video_gen.generate_educational_video_persistent", fake_generate_fal)
        monkeypatch.setattr("services.instructional_video._generate_16_9_scene_image", lambda *a, **k: still_jpg)
        monkeypatch.setattr("services.instructional_video._persist_scene_asset", lambda p, s, v: f"https://storage.example.test/scene_{s}.{'mp4' if v else 'jpg'}")
        monkeypatch.setattr("services.instructional_video._download_scene_asset", lambda url, dest: (open(dest, "wb").write(open(valid_mp4 if url.endswith(".mp4") else still_jpg, "rb").read()), dest)[1])
        monkeypatch.setattr("services.instructional_video._resolve_editor_media_to_local", lambda url, prefix, td: _download_or_copy(url, prefix, td, valid_mp4, still_jpg))
        monkeypatch.setattr("services.instructional_video._synthesize_tts_to_mp3", lambda text, voice="en-NG-AbeoNeural": silent_wav)

        with app.app_context():
            user = User(username="scene5_dir", email="scene5@afrigen.com", password="x", plan="director", credits=50)
            db.session.add(user)
            db.session.commit()
            uid = user.id

            proj = create_edu_project_from_script(
                user_id=uid,
                raw_script=FIVE_SCENE_SCRIPT,
                language_mode="en",
                visual_mode="hybrid",
                target_duration_minutes=1,
            )
            approve_project_for_production(proj, uid)
            ok, info = submit_approved_project_for_production(
                app, proj, uid, idempotency_key="scene5-recovery-test", sync=False,
                approved_credit_cost=estimate_educational_production_cost(__import__("services.edu_editor", fromlist=["build_project_snapshot"]).build_project_snapshot(proj))["total_credits"],
            )
            assert ok is True
            uc_id = info["job_id"]
            edu_job_id = info["edu_job_id"]
            approved_cost = info["credit_cost"]
            approved_estimate = estimate_educational_production_cost(
                __import__("services.edu_editor", fromlist=["build_project_snapshot"]).build_project_snapshot(proj)
            )
            assert approved_cost == approved_estimate["total_credits"]
            assert db.session.get(User, uid).credits == 50 - approved_estimate["fal_credits"]  # Finishing fee waits for final MP4

            # Pass 1: Scenes 1-4 succeed (1=image, 2=fal, 3=image, 4=fal), Scene 5 fails recoverably!
            assert run_pending_instructional_video_jobs() is False
            db.session.expire_all()
            uc = db.session.get(UserContent, uc_id)
            epj = db.session.get(EduProductionJob, edu_job_id)
            assert uc.status == "pending_recovery"
            assert epj.status == "pending_recovery"
            assert epj.credit_refunded is False
            assert db.session.get(User, uid).credits == 50 - approved_estimate["fal_credits"]  # No refund or second charge during recovery!
            meta = json.loads(uc.content_metadata)
            assert set(meta["scene_assets"].keys()) == {"1", "2", "3", "4"}
            assert fal_calls_by_scene == [2, 4, 5]

            # Pass 2: Scene 5 now succeeds -> Scenes 1-4 MUST NOT be regenerated!
            fail_scene_5["flag"] = False
            fal_calls_by_scene.clear()
            assert run_pending_instructional_video_jobs() is True

            db.session.expire_all()
            uc_done = db.session.get(UserContent, uc_id)
            epj_done = db.session.get(EduProductionJob, edu_job_id)
            assert uc_done.status == "ready"
            assert epj_done.status == "ready"
            assert fal_calls_by_scene == [5]  # ONLY scene 5 generated on recovery!
            assert db.session.get(User, uid).credits == 50 - approved_cost  # FAL scenes plus one finishing fee; recovery does not charge twice.

            # Cleanup local rendered MP4 if written in TESTING mode
            outputs = json.loads(epj_done.outputs_json or "{}")
            for out_url in outputs.values():
                local_p = out_url.lstrip("/").replace("/", os.sep)
                if os.path.isfile(local_p):
                    os.remove(local_p)


def _download_or_copy(url, prefix, td, valid_mp4, still_jpg):
    is_mp4 = url.endswith(".mp4")
    dest = os.path.join(td, f"{prefix}.{'mp4' if is_mp4 else 'jpg'}")
    src = valid_mp4 if is_mp4 else still_jpg
    with open(src, "rb") as s, open(dest, "wb") as d:
        d.write(s.read())
    return dest


# ---------------------------------------------------------------------------
# 6. Editor Replacement Uses Non-Kling FAL + Protects Credits
# ---------------------------------------------------------------------------

def test_editor_replacement_ai_video_uses_non_kling_fal_and_refunds_on_failure(monkeypatch):
    from tests.test_edu_editor_models_and_api import SAMPLE_SCRIPT

    with app.app_context():
        user = User(username="rep_dir", email="repdir@afrigen.com", password="x", plan="director", credits=30)
        db.session.add(user)
        db.session.commit()
        uid = user.id

        proj = create_edu_project_from_script(user_id=uid, raw_script=SAMPLE_SCRIPT, language_mode="en")
        scene = proj.scenes[1]

        # Confirm Kling is NEVER invoked even if shared services.video.generate_video would raise
        monkeypatch.setattr(
            "services.video.generate_video",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("Shared Kling generate_video must NOT be called!")),
        )
        monkeypatch.setattr(
            "services.educational_video_gen.generate_educational_video_persistent",
            lambda **kw: {
                "success": True,
                "job_id": 77,
                "provider_job_id": "h3-turbo-req-1",
                "model_id": EDU_FAL_PRIMARY_T2V_MODEL,
                "video_url": "https://proj.supabase.co/storage/v1/object/public/generated-media/scene.mp4",
                "validation": {"valid": True},
                "estimated_cost_usd": 0.125,
                "reused": False,
            },
        )
        res = generate_replacement_asset(
            proj,
            scene,
            uid,
            kind="ai_video",
            prompt="Technician adjusting solar panel angle",
            duration="5",
            confirm_credit_cost=True,
            idempotency_key="rep-vid-ok-1",
        )
        assert res["asset"]["provider"] == EDU_FAL_PRIMARY_T2V_MODEL
        assert db.session.get(User, uid).credits == 20

        # Failure refunds atomically once
        monkeypatch.setattr(
            "services.educational_video_gen.generate_educational_video_persistent",
            lambda **kw: (_ for _ in ()).throw(EducationalVideoGenerationError("FAL down")),
        )
        with pytest.raises(Exception):
            generate_replacement_asset(
                proj,
                scene,
                uid,
                kind="ai_video",
                prompt="Technician adjusting solar panel angle",
                duration="5",
                confirm_credit_cost=True,
                idempotency_key="rep-vid-fail-1",
            )
        assert db.session.get(User, uid).credits == 20  # Deducted 10, refunded 10!




def test_educational_video_production_price_is_ten_credits_per_selected_minute():
    from services.edu_editor import calculate_educational_credit_cost

    assert calculate_educational_credit_cost(1) == 10
    assert calculate_educational_credit_cost(2) == 20
    assert calculate_educational_credit_cost(3) == 30
    assert calculate_educational_credit_cost(10) == 100

    for minutes, expected in ((1, 10), (2, 20), (3, 30)):
        quote = estimate_educational_production_cost({
            "project": {
                "target_duration_minutes": minutes,
                "visual_mode": "hybrid",
            },
            "scenes": [
                {
                    "duration_seconds": 10,
                    "title": "Technician demonstration",
                    "visual_direction": "Technician demonstrates a repair using tools.",
                    "active_asset": {},
                }
            ],
        })
        assert quote["duration_minutes"] == minutes
        assert quote["rate_per_minute"] == 10
        assert quote["production_credits"] == expected
        assert quote["total_credits"] == expected
        assert quote["fal_credits"] == expected
        assert quote["finishing_fee"] == 0


def test_educational_fal_scene_cost_scales_with_clip_duration():
    assert calculate_fal_scene_credit_cost(5) == 15
    assert calculate_fal_scene_credit_cost(10) == 25
    assert calculate_fal_scene_credit_cost(15) == 35
    assert calculate_fal_scene_credit_cost(20) == 45

def test_no_fal_approved_recovery_wrapper_never_enables_fal(monkeypatch):
    import services.instructional_video as instructional_video

    calls = []
    monkeypatch.setattr(
        instructional_video,
        "produce_approved_edu_project",
        lambda job_id, *, allow_fal_generation=True: calls.append((job_id, allow_fal_generation)) or {"ok": True},
    )

    result = instructional_video.recover_approved_edu_project_without_fal(1)

    assert result == {"ok": True}
    assert calls == [(1, False)]
